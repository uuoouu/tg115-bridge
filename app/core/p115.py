"""Thin wrapper around :mod:`p115client` with two authentication modes.

``cookie`` mode (default) uses the web cookies exported from a browser.
``open`` mode uses the official 115 open platform: an ``app_id`` plus an
``access_token`` / ``refresh_token`` pair.  The open token is refreshed
automatically and persisted, so the service survives restarts without asking
the user for anything.

All calls are executed in a worker thread by the async wrappers so the Telegram
event loop never blocks on network I/O.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from ..paths import normalize_remote_dir

# 115 returns this errno when a directory with the same name already exists.
_ERRNO_EXISTS = 20004
_UPLOAD_PART_SIZE = 10 * 1024 * 1024
# Refresh the access token before it expires.  115 issues tokens that live for
# 2 hours; refreshing after 90 minutes keeps a safe margin.
_TOKEN_REFRESH_MARGIN = 10 * 60


class P115APIError(RuntimeError):
    """A 115 operation failed; the message is safe to show to the user."""


@dataclass
class OpenTokens:
    app_id: int
    access_token: str
    refresh_token: str
    expires_at: float = 0.0


class TokenStore:
    """Read and write the persisted open-platform token pair."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> OpenTokens | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        access = str(data.get("access_token") or "")
        refresh = str(data.get("refresh_token") or "")
        if not access:
            return None
        try:
            app_id = int(data.get("app_id") or 0)
            expires_at = float(data.get("expires_at") or 0)
        except (TypeError, ValueError):
            app_id, expires_at = 0, 0.0
        return OpenTokens(
            app_id=app_id,
            access_token=access,
            refresh_token=refresh,
            expires_at=expires_at,
        )

    def save(self, tokens: OpenTokens) -> None:
        payload = {
            "app_id": tokens.app_id,
            "access_token": tokens.access_token,
            "refresh_token": tokens.refresh_token,
            "expires_at": tokens.expires_at,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)


class P115Service:
    def __init__(
        self,
        cookie_file: str | Path,
        *,
        auth: str = "cookie",
        app_id: int | None = None,
        token_file: str | Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.mode = auth
        self.cookie_file = Path(cookie_file)
        self.app_id = app_id
        self.token_store = TokenStore(token_file) if token_file else None
        self.logger = logger or logging.getLogger(__name__)
        self._client = None
        self._tokens: OpenTokens | None = None
        self._client_lock = threading.Lock()
        self._token_lock = threading.Lock()
        self._dir_lock = threading.Lock()
        self._dir_ids: dict[str, int] = {}

    # ------------------------------------------------------------- internals
    def _get_client(self):
        with self._client_lock:
            if self._client is None:
                if self.mode == "open":
                    self._client = self._make_open_client()
                else:
                    from p115client import P115Client

                    if not self.cookie_file.exists():
                        raise P115APIError(
                            f"115 cookie 文件不存在: {self.cookie_file}，"
                            "请按 README 导出 cookies 后重启容器"
                        )
                    self._client = P115Client(self.cookie_file)
            return self._client

    def _make_open_client(self):
        from p115client import P115OpenClient

        if self.token_store is None:
            raise P115APIError("P115_AUTH=open 需要 P115_TOKEN_FILE")
        tokens = self.token_store.load()
        if tokens is None:
            raise P115APIError(
                f"115 开放平台令牌不存在: {self.token_store.path}。\n"
                "方式一：在 https://api.oplist.org/ 获取 access_token/refresh_token，然后执行\n"
                "  python -m app.p115_login --open --access-token ... --refresh-token ...\n"
                "方式二：配置 P115_APP_ID 后执行 python -m app.p115_login --open 扫码授权"
            )
        client = P115OpenClient(
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            app_id=tokens.app_id or self.app_id or 0,
            console_qrcode=False,
        )
        self._tokens = tokens
        self._refresh_token_if_needed(client)
        return client

    def _refresh_token_if_needed(self, client) -> None:
        """Refresh the access token when it is close to expiry.

        The refresh token is single-use and rotated by 115, so the new pair is
        written back to disk immediately.
        """

        from p115client import check_response

        tokens = self._tokens
        if tokens is None:
            return
        now = time.time()
        expired = tokens.expires_at <= 0 or now >= tokens.expires_at - _TOKEN_REFRESH_MARGIN
        if not expired:
            return
        with self._token_lock:
            tokens = self._tokens
            if tokens is None:
                return
            now = time.time()
            expired = tokens.expires_at <= 0 or now >= tokens.expires_at - _TOKEN_REFRESH_MARGIN
            if not expired:
                return
            if not tokens.refresh_token:
                raise P115APIError(
                    "115 授权里没有 refresh_token，无法自动续期。"
                    "请重新运行 python -m app.p115_login 授权"
                )
            try:
                resp = client.refresh_access_token()
                check_response(resp)
            except P115APIError:
                raise
            except Exception as exc:
                raise P115APIError(
                    f"115 access_token 刷新失败: {exc}。"
                    "请重新运行 python -m app.p115_login 授权"
                ) from exc
            data = resp.get("data") or {}
            access = str(data.get("access_token") or getattr(client, "access_token", ""))
            refresh = str(data.get("refresh_token") or getattr(client, "refresh_token", ""))
            if not access:
                raise P115APIError("115 刷新令牌没有返回新的 access_token，请重新授权")
            try:
                expires_in = int(data.get("expires_in") or 7200)
            except (TypeError, ValueError):
                expires_in = 7200
            updated = OpenTokens(
                app_id=tokens.app_id or self.app_id or 0,
                access_token=access,
                refresh_token=refresh,
                expires_at=now + expires_in,
            )
            self._tokens = updated
            if self.token_store is not None:
                self.token_store.save(updated)
            self.logger.info("refreshed 115 open-platform access token")

    def _client_for_call(self):
        client = self._get_client()
        if self.mode == "open":
            self._refresh_token_if_needed(client)
        return client

    # ------------------------------------------------- cookie mode internals
    def _try_getid(self, client, path: str) -> int:
        from p115client import check_response

        try:
            resp = check_response(client.fs_dir_getid(path))
        except OSError:
            return 0
        try:
            return int(resp.get("id") or 0)
        except (TypeError, ValueError):
            return 0

    # --------------------------------------------------- open mode internals
    @staticmethod
    def _data_id(resp: dict) -> int:
        data = resp.get("data")
        candidates = []
        if isinstance(data, dict):
            candidates.extend(
                [data.get("file_id"), data.get("cid"), data.get("fid"), data.get("id")]
            )
        candidates.extend([resp.get("cid"), resp.get("file_id")])
        for value in candidates:
            try:
                number = int(value or 0)
            except (TypeError, ValueError):
                continue
            if number:
                return number
        return 0

    def _open_lookup(self, client, path: str) -> int:
        from p115client import check_response

        try:
            resp = check_response(client.fs_info(path))
        except Exception:
            return 0
        return self._data_id(resp)

    def _open_ensure_one(
        self, client, full_path: str, name: str, parent_id: int
    ) -> int:
        from p115client import check_response

        cached = self._dir_ids.get(full_path)
        if cached is not None:
            return cached

        dir_id = self._open_lookup(client, full_path)
        if dir_id:
            self._dir_ids[full_path] = dir_id
            return dir_id

        resp = client.fs_mkdir(name, pid=parent_id)
        if not resp.get("state", True):
            errno = int(resp.get("errno") or 0)
            if errno == _ERRNO_EXISTS:
                dir_id = self._open_lookup(client, full_path)
                if dir_id:
                    self._dir_ids[full_path] = dir_id
                    return dir_id
            check_response(resp)

        dir_id = self._data_id(resp)
        if not dir_id:
            dir_id = self._open_lookup(client, full_path)
        if not dir_id:
            raise P115APIError(f"无法创建 115 目录: {full_path}")
        self._dir_ids[full_path] = dir_id
        return dir_id

    # ------------------------------------------------------- dir + upload
    def _ensure_dir_sync(self, path: str) -> int:
        from p115client import check_response

        path = normalize_remote_dir(path)
        if path == "/":
            return 0
        with self._dir_lock:
            cached = self._dir_ids.get(path)
            if cached is not None:
                return cached

            client = self._client_for_call()
            parent_id = 0
            current = ""
            for part in path.strip("/").split("/"):
                current = f"{current}/{part}"
                if self.mode == "open":
                    parent_id = self._open_ensure_one(client, current, part, parent_id)
                else:
                    parent_id = self._ensure_one_cookie(
                        client, current, part, parent_id, check_response
                    )
            return parent_id

    def _ensure_one_cookie(
        self, client, full_path: str, name: str, parent_id: int, check_response
    ) -> int:
        cached = self._dir_ids.get(full_path)
        if cached is not None:
            return cached

        dir_id = self._try_getid(client, full_path)
        if dir_id:
            self._dir_ids[full_path] = dir_id
            return dir_id

        resp = client.fs_mkdir(name, pid=parent_id)
        if not resp.get("state", True):
            errno = int(resp.get("errno") or 0)
            if errno != _ERRNO_EXISTS:
                check_response(resp)  # raises a descriptive OSError
        dir_id = int(resp.get("cid") or resp.get("id") or 0)
        if not dir_id:
            dir_id = self._try_getid(client, full_path)
        if not dir_id:
            raise P115APIError(f"无法创建 115 目录: {full_path}")
        self._dir_ids[full_path] = dir_id
        return dir_id

    def _upload_sync(
        self,
        local_path: str | Path,
        remote_dir: str,
        filename: str | None = None,
    ) -> dict[str, Any]:
        from p115client import check_response

        local = Path(local_path)
        if not local.is_file():
            raise P115APIError(f"本地文件不存在: {local}")
        dir_id = self._ensure_dir_sync(remote_dir)
        client = self._client_for_call()
        try:
            resp = check_response(
                client.upload_file(
                    str(local),
                    pid=dir_id,
                    filename=filename or local.name,
                    partsize=_UPLOAD_PART_SIZE,
                )
            )
        except P115APIError:
            raise
        except Exception as exc:
            raise P115APIError(f"115 上传失败: {exc}") from exc
        data = resp.get("data") or {}
        return {
            "dir_id": dir_id,
            "file_id": data.get("file_id") or data.get("id"),
            "remote_id": str(data.get("file_id") or data.get("id") or ""),
            "name": data.get("file_name") or data.get("filename") or local.name,
            "raw": resp,
        }

    # --------------------------------------------------------------- offline
    @staticmethod
    def _offline_payload(urls: list[str], dir_id: int, mode: str) -> dict[str, Any]:
        if mode == "open":
            return {"urls": "\n".join(urls), "wp_path_id": dir_id}
        payload: dict[str, Any] = {
            f"url[{index}]": url for index, url in enumerate(urls)
        }
        payload["wp_path_id"] = dir_id
        return payload

    def _add_offline_sync(self, urls: Iterable[str], remote_dir: str) -> dict[str, Any]:
        from p115client import check_response

        urls = [url for url in urls if url]
        if not urls:
            raise P115APIError("没有可提交的链接")
        dir_id = self._ensure_dir_sync(remote_dir)
        client = self._client_for_call()
        payload = self._offline_payload(urls, dir_id, self.mode)
        try:
            return check_response(client.clouddownload_task_add_urls(payload))
        except P115APIError:
            raise
        except Exception as exc:
            raise P115APIError(f"115 离线下载提交失败: {exc}") from exc

    # ------------------------------------------------------------ async APIs
    async def ensure_dir(self, remote_dir: str) -> int:
        try:
            return await asyncio.to_thread(self._ensure_dir_sync, remote_dir)
        except P115APIError:
            raise
        except Exception as exc:
            raise P115APIError(f"115 目录操作失败: {exc}") from exc

    async def upload(
        self,
        local_path: str | Path,
        remote_dir: str,
        *,
        filename: str | None = None,
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                self._upload_sync, local_path, remote_dir, filename
            )
        except P115APIError:
            raise
        except Exception as exc:
            raise P115APIError(f"115 上传失败: {exc}") from exc

    async def add_offline(self, urls: Iterable[str], remote_dir: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(self._add_offline_sync, urls, remote_dir)
        except P115APIError:
            raise
        except Exception as exc:
            raise P115APIError(f"115 离线下载提交失败: {exc}") from exc

    # ---------------------------------------------------------- admin helpers
    @staticmethod
    def _normalize_item(item: dict[str, Any]) -> dict[str, Any] | None:
        raw_id = (
            item.get("fid")
            or item.get("file_id")
            or item.get("id")
            or item.get("cid")
        )
        try:
            item_id = int(raw_id or 0)
        except (TypeError, ValueError):
            item_id = 0
        name = str(
            item.get("n")
            or item.get("fn")
            or item.get("name")
            or item.get("file_name")
            or ""
        )
        if not item_id or not name:
            return None
        try:
            size = int(item.get("s") or item.get("fs") or item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        is_dir = item.get("fc") in (0, "0") or bool(
            item.get("is_dir") or item.get("is_folder")
        )
        return {"id": item_id, "name": name, "is_dir": is_dir, "size": size}

    @classmethod
    def _items_from_response(cls, resp: Any) -> list[dict[str, Any]]:
        if isinstance(resp, list):
            data = resp
        else:
            data = resp.get("data")
            if isinstance(data, dict):
                data = (
                    data.get("list")
                    or data.get("items")
                    or data.get("files")
                    or data.get("data")
                    or []
                )
        if not isinstance(data, list):
            return []
        items = []
        for raw in data:
            if not isinstance(raw, dict):
                continue
            item = cls._normalize_item(raw)
            if item is not None:
                items.append(item)
        return items

    def _list_dir_sync(self, path: str) -> dict[str, Any]:
        from p115client import check_response

        path = normalize_remote_dir(path)
        client = self._client_for_call()
        if self.mode == "open":
            dir_id = 0 if path == "/" else self._open_lookup(client, path)
            if path != "/" and not dir_id:
                raise P115APIError(f"115 目录不存在: {path}")
            resp = check_response(
                client.fs_files({"cid": dir_id, "limit": 1000, "offset": 0})
            )
        else:
            dir_id = 0 if path == "/" else self._try_getid(client, path)
            if path != "/" and not dir_id:
                raise P115APIError(f"115 目录不存在: {path}")
            resp = check_response(
                client.fs_files(
                    {"cid": dir_id, "limit": 1000, "offset": 0, "show_dir": 1}
                )
            )
        return {"path": path, "items": self._items_from_response(resp)}

    def _delete_fids_sync(self, ids: Iterable[int | str]) -> dict[str, Any]:
        from p115client import check_response

        values = [int(value) for value in ids if str(value).strip()]
        if not values:
            raise P115APIError("没有选择要删除的文件")
        if len(values) > 5000:
            raise P115APIError("一次最多删除 5000 个文件")
        client = self._client_for_call()
        return check_response(client.fs_delete(values))

    @staticmethod
    def _warmup_sync() -> str:
        """Import p115client once, early, to surface broken installs at startup."""

        import p115client
        from p115client.type import DirNode  # noqa: F401

        return str(getattr(p115client, "__version__", "unknown"))

    async def warmup(self) -> str:
        return await asyncio.to_thread(self._warmup_sync)

    async def list_dir(self, path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(self._list_dir_sync, path)
        except P115APIError:
            raise
        except Exception as exc:
            raise P115APIError(f"115 列目录失败: {exc}") from exc

    async def file_exists(self, remote_id: str | int, remote_dir: str) -> bool:
        """Return True when ``remote_id`` still exists in ``remote_dir``.

        Used by the admin panel to notice files removed from 115 by hand.
        """

        target = str(remote_id or "").strip()
        if not target:
            return False
        try:
            listing = await self.list_dir(remote_dir)
        except P115APIError as exc:
            if "目录不存在" in str(exc):
                return False
            raise
        return any(str(item.get("id")) == target for item in listing["items"])

    async def delete_fids(self, ids: Iterable[int | str]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(self._delete_fids_sync, ids)
        except P115APIError:
            raise
        except Exception as exc:
            raise P115APIError(f"115 删除失败: {exc}") from exc

    # ------------------------------------------------------------- readiness
    def ready(self) -> bool:
        if self.mode == "open":
            return self.token_store is not None and self.token_store.load() is not None
        try:
            return self.cookie_file.is_file() and self.cookie_file.stat().st_size > 20
        except OSError:
            return False

    # Backwards-compatible alias used by older code/tests.
    def cookie_ready(self) -> bool:
        return self.ready()

    def describe(self) -> str:
        if self.mode == "open":
            app = self.app_id or (self._tokens.app_id if self._tokens else 0)
            return f"开放平台 access_token (app_id={app})"
        return "网页 cookie"
