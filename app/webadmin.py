"""A small self-contained web admin panel for the bridge.

The panel is served by :class:`app.health.HealthServer` on the same port as the
health endpoint so no extra service is needed.  Access is protected by a single
password (``ADMIN_PASSWORD``); an empty password disables the panel entirely.

It can:

* list recent Telegram tasks and their download/upload state;
* delete the local staged copy of a finished task;
* browse a 115 directory and delete files/folders from it.

Only the Python standard library is used.  Every mutating request needs the
``X-Requested-With: tg115-admin`` header, which the bundled page sends itself.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .config import Settings
from .core.p115 import P115APIError, P115Service
from .db import FINISHED_STATUSES, Store
from .paths import format_bytes, normalize_remote_dir
from .version import build_info

COOKIE_NAME = "tg115_admin"
COOKIE_MAX_AGE = 7 * 24 * 3600
BODY_LIMIT = 64 * 1024
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "tg115-admin"
JSON_TYPE = "application/json; charset=utf-8"
HTML_TYPE = "text/html; charset=utf-8"

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


class AdminPanel:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        p115: P115Service,
        logger: logging.Logger,
        *,
        downloader=None,
        queue=None,
        resume_media=None,
        pause_all=None,
        resume_all=None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.p115 = p115
        self.logger = logger
        self.downloader = downloader
        self.queue = queue
        self.resume_media = resume_media
        self.pause_all = pause_all
        self.resume_all = resume_all
        password = settings.admin_password or ""
        self.enabled = bool(password)
        self._secret = hashlib.sha256(f"tg115-admin:{password}".encode()).digest()

    # ------------------------------------------------------------- helpers
    def _sign(self, stamp: str) -> str:
        return hmac.new(self._secret, stamp.encode(), hashlib.sha256).hexdigest()

    def _token(self) -> str:
        stamp = str(int(time.time()))
        return f"{stamp}.{self._sign(stamp)}"

    def _cookie_value(self, headers: dict[str, str]) -> str:
        raw = headers.get("cookie") or ""
        for chunk in raw.split(";"):
            name, _, value = chunk.strip().partition("=")
            if name == COOKIE_NAME:
                return value
        return ""

    def _authenticated(self, headers: dict[str, str]) -> bool:
        raw = self._cookie_value(headers)
        stamp, _, signature = raw.partition(".")
        if not stamp.isdigit() or not signature:
            return False
        if abs(time.time() - int(stamp)) > COOKIE_MAX_AGE:
            return False
        return hmac.compare_digest(signature, self._sign(stamp))

    @staticmethod
    def _json(status: int, payload: dict) -> tuple[int, dict[str, str], bytes]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": JSON_TYPE,
            "Cache-Control": "no-store",
            "Content-Length": str(len(body)),
            **SECURITY_HEADERS,
        }
        return status, headers, body

    @staticmethod
    def _html(status: int, body: str) -> tuple[int, dict[str, str], bytes]:
        data = body.encode("utf-8")
        headers = {
            "Content-Type": HTML_TYPE,
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; connect-src 'self'; "
                "img-src 'self'; form-action 'self'; base-uri 'none'; "
                "frame-ancestors 'none'"
            ),
            **SECURITY_HEADERS,
        }
        return status, headers, data

    @staticmethod
    def _redirect(location: str, cookie: str | None = None) -> tuple[int, dict[str, str], bytes]:
        headers = {
            "Location": location,
            "Content-Length": "0",
            "Cache-Control": "no-store",
            **SECURITY_HEADERS,
        }
        if cookie is not None:
            headers["Set-Cookie"] = cookie
        return HTTPStatus.SEE_OTHER, headers, b""

    # -------------------------------------------------------------- routing
    async def handle(
        self,
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if not self.enabled:
            return self._html(
                HTTPStatus.SERVICE_UNAVAILABLE,
                _message_page(
                    "网页后台未启用",
                    "在 .env 中设置 ADMIN_PASSWORD 后重新部署，"
                    "然后访问 /admin 登录。",
                ),
            )

        parsed = urlsplit(target)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        headers = {name.lower(): value for name, value in headers.items()}

        if path == "/admin/login":
            if method == "POST":
                return await self._login(headers, body)
            if self._authenticated(headers):
                return self._redirect("/admin")
            return self._html(HTTPStatus.OK, _login_page(""))

        if path == "/admin/logout" and method == "POST":
            cookie = f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            return self._redirect("/admin/login", cookie)

        if not self._authenticated(headers):
            if path.startswith("/admin/api/"):
                return self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "请先登录"})
            return self._redirect("/admin/login")

        if method == "POST" and headers.get(CSRF_HEADER, "").lower() != CSRF_VALUE:
            return self._json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "缺少请求校验头，请通过网页操作"},
            )

        if path in ("/admin", "/admin/"):
            return self._html(HTTPStatus.OK, _panel_page())
        if path == "/admin/api/tasks" and method == "GET":
            return self._tasks()
        if path == "/admin/api/stats" and method == "GET":
            return self._stats()
        if path == "/admin/api/version" and method == "GET":
            return self._json(HTTPStatus.OK, {"ok": True, **build_info()})
        if path == "/admin/api/fs" and method == "GET":
            return await self._fs_list(query)
        if path == "/admin/api/fs/delete" and method == "POST":
            return await self._fs_delete(body)
        if path == "/admin/api/sync-remote" and method == "POST":
            return await self._sync_all_remote(body)
        if path == "/admin/api/pause-all" and method == "POST":
            return await self._pause_all()
        if path == "/admin/api/resume-all" and method == "POST":
            return await self._resume_all()
        if path == "/admin/api/tasks/clear-failed" and method == "POST":
            return await self._clear_tasks(("failed",), "失败")
        if path == "/admin/api/tasks/clear-done" and method == "POST":
            return await self._clear_tasks(("done",), "已完成")
        if path == "/admin/api/tasks/clear-all" and method == "POST":
            return await self._clear_tasks(None, "全部")
        if path.startswith("/admin/api/tasks/") and method == "POST":
            return await self._task_action(path, body)
        return self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})

    # ------------------------------------------------------------- handlers
    async def _login(
        self, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        form = parse_qs(body.decode("utf-8", "replace"))
        given = (form.get("password") or [""])[0]
        if not hmac.compare_digest(
            hashlib.sha256(given.encode()).digest(),
            hashlib.sha256((self.settings.admin_password or "").encode()).digest(),
        ):
            await asyncio.sleep(0.4)
            self.logger.warning("admin login failed from %s", headers.get("x-forwarded-for", "?"))
            return self._html(HTTPStatus.UNAUTHORIZED, _login_page("密码不正确"))
        cookie = (
            f"{COOKIE_NAME}={self._token()}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={COOKIE_MAX_AGE}"
        )
        return self._redirect("/admin", cookie)

    def _tasks(self) -> tuple[int, dict[str, str], bytes]:
        rows = self.store.list_tasks(limit=200)
        counts = self.store.counts_by_status()
        items = [self._task_view(row) for row in rows]
        return self._json(HTTPStatus.OK, {"ok": True, "tasks": items, "counts": counts})

    def _stats(self) -> tuple[int, dict[str, str], bytes]:
        today = datetime.now(self.settings.tz).strftime("%Y-%m-%d")
        data = self.store.stats(today)
        return self._json(HTTPStatus.OK, {"ok": True, **data})

    def _task_view(self, row: dict) -> dict:
        local = Path(row.get("local_path") or "")
        exists = bool(row.get("local_path")) and local.is_file()
        local_size = 0
        if exists:
            try:
                local_size = local.stat().st_size
            except OSError:
                exists = False
        return {
            "id": row["id"],
            "kind": row.get("kind"),
            "bot": row.get("bot"),
            "status": row.get("status"),
            "filename": row.get("filename") or "",
            "size": int(row.get("size") or 0),
            "local_path": row.get("local_path") or "",
            "local_exists": exists,
            "local_size": local_size,
            "remote_dir": row.get("remote_dir") or "",
            "remote_path": row.get("remote_path") or "",
            "remote_id": row.get("remote_id") or "",
            "remote_state": row.get("remote_state") or "",
            "error": row.get("error") or "",
            "created_at": row.get("created_at") or "",
            "updated_at": row.get("updated_at") or "",
        }

    def _local_ready(self, task: dict) -> bool:
        raw = task.get("local_path") or ""
        if not raw:
            return False
        path = Path(raw)
        if not self._inside_download_dir(path):
            return False
        try:
            return path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    async def _sync_remote(self, task: dict) -> str:
        remote_id = (task.get("remote_id") or "").strip()
        if not remote_id:
            state = "deleted" if task.get("remote_state") == "deleted" else ""
            self.store.update_task(task["id"], remote_state=state)
            return state
        remote_dir = task.get("remote_dir") or self.settings.p115_upload_base
        exists = await self.p115.file_exists(remote_id, remote_dir)
        state = "present" if exists else "missing"
        self.store.update_task(task["id"], remote_state=state)
        return state

    async def _sync_all_remote(self, body: bytes) -> tuple[int, dict[str, str], bytes]:
        tasks = [
            task
            for task in self.store.list_tasks(limit=200)
            if (task.get("remote_id") or "").strip()
        ]
        by_dir: dict[str, list[dict]] = {}
        for task in tasks:
            remote_dir = task.get("remote_dir") or self.settings.p115_upload_base
            by_dir.setdefault(remote_dir, []).append(task)

        present = missing = errors = 0
        for remote_dir, group in by_dir.items():
            try:
                listing = await self.p115.list_dir(remote_dir)
                ids = {str(item.get("id")) for item in listing["items"]}
            except Exception as exc:
                errors += len(group)
                self.logger.warning("remote sync failed for %s: %s", remote_dir, exc)
                continue
            for task in group:
                state = "present" if str(task["remote_id"]) in ids else "missing"
                self.store.update_task(task["id"], remote_state=state)
                if state == "present":
                    present += 1
                else:
                    missing += 1
        return self._json(
            HTTPStatus.OK,
            {"ok": True, "present": present, "missing": missing, "errors": errors},
        )

    async def _pause_all(self) -> tuple[int, dict[str, str], bytes]:
        if self.pause_all is None:
            return self._json(
                HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "运行时未就绪"}
            )
        result = await self.pause_all()
        return self._json(HTTPStatus.OK, {"ok": True, **result})

    async def _resume_all(self) -> tuple[int, dict[str, str], bytes]:
        if self.resume_all is None:
            return self._json(
                HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "运行时未就绪"}
            )
        result = await self.resume_all()
        return self._json(HTTPStatus.OK, {"ok": True, **result})

    async def _clear_tasks(
        self, statuses: tuple[str, ...] | None, label: str
    ) -> tuple[int, dict[str, str], bytes]:
        if statuses is None and self.downloader is not None:
            for task_id in self.downloader.active_ids():
                task = self.store.get_task(task_id)
                if task and task.get("local_path"):
                    local = Path(task["local_path"])
                    if self._inside_download_dir(local):
                        try:
                            local.unlink()
                        except OSError:
                            pass
                self.downloader.cancel(task_id)
            await asyncio.sleep(0)
        deleted = self.store.delete_tasks(statuses)
        self.logger.info("admin cleared %s tasks: %s", label, deleted)
        return self._json(HTTPStatus.OK, {"ok": True, "deleted": deleted})

    async def _task_action(
        self, path: str, body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        parts = [part for part in path.split("/") if part]
        # admin/api/tasks/<id>/<action>
        if len(parts) != 5:
            return self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
        try:
            task_id = int(parts[3])
        except ValueError:
            return self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "任务 id 无效"})
        action = parts[4]
        task = self.store.get_task(task_id)
        if task is None:
            return self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "任务不存在"})

        if action == "delete-local":
            if task.get("status") not in FINISHED_STATUSES:
                return self._json(
                    HTTPStatus.CONFLICT, {"ok": False, "error": "任务仍在进行中，不能删除"}
                )
            removed = False
            local = Path(task.get("local_path") or "")
            if task.get("local_path") and self._inside_download_dir(local):
                try:
                    local.unlink()
                    removed = True
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    return self._json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"ok": False, "error": f"删除本地文件失败: {exc}"},
                    )
            self.store.delete_task(task_id)
            self.logger.info("admin deleted local task %s (file removed=%s)", task_id, removed)
            return self._json(HTTPStatus.OK, {"ok": True, "removed": removed})

        if action == "sync-remote":
            try:
                state = await self._sync_remote(task)
            except P115APIError as exc:
                return self._json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            return self._json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "remote_state": state,
                    "message": {
                        "present": "115 文件还在",
                        "missing": "115 文件已被删除",
                        "deleted": "已记录为删除",
                        "": "该任务没有 115 文件 id",
                    }.get(state, state),
                },
            )

        if action == "delete-remote":
            remote_id = (task.get("remote_id") or "").strip()
            if not remote_id:
                return self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "该任务没有记录 115 文件 id（旧任务），请到文件浏览里删除"},
                )
            try:
                await self.p115.delete_fids([remote_id])
            except P115APIError as exc:
                return self._json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            self.store.update_task(task_id, remote_id="", remote_state="deleted")
            self.logger.info("admin deleted 115 file %s from task %s", remote_id, task_id)
            return self._json(HTTPStatus.OK, {"ok": True})

        if action == "upload":
            if task.get("kind") != "upload":
                return self._json(
                    HTTPStatus.BAD_REQUEST, {"ok": False, "error": "只有文件任务可以上传"}
                )
            if task.get("status") in {
                "queued",
                "downloading",
                "uploading",
                "offline_submitting",
            }:
                return self._json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "error": "任务正在运行，请等待结束"},
                )
            if not self._local_ready(task):
                return self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "本地暂存文件不存在或已被删除"},
                )
            if self.queue is None:
                return self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "上传队列未就绪"}
                )
            self.store.update_task(task_id, status="queued", error=None)
            await self.queue.put(task_id)
            self.logger.info("admin queued manual upload for task %s", task_id)
            return self._json(HTTPStatus.OK, {"ok": True})

        if action == "pause":
            if task.get("status") not in {"queued", "downloading"}:
                return self._json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "error": "只有排队中或下载中的任务可以暂停"},
                )
            if task.get("status") == "downloading" and self.downloader is not None:
                self.downloader.cancel(task_id)
            self.store.update_task(task_id, status="paused")
            self.logger.info("admin paused task %s", task_id)
            return self._json(HTTPStatus.OK, {"ok": True})

        if action == "resume":
            if task.get("status") != "paused":
                return self._json(
                    HTTPStatus.CONFLICT, {"ok": False, "error": "只有已暂停的任务可以继续"}
                )
            if self.downloader is not None and self.downloader.is_active(task_id):
                return self._json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "error": "下载正在停止，请 1-2 秒后再点继续"},
                )
            if task.get("kind") == "offline" or self._local_ready(task):
                if self.queue is None:
                    return self._json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"ok": False, "error": "队列未就绪"},
                    )
                self.store.update_task(task_id, status="queued", error=None)
                await self.queue.put(task_id)
            else:
                if self.resume_media is None:
                    return self._json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "无法重新下载：缺少 Telegram 消息上下文"},
                    )
                try:
                    await self.resume_media(task)
                except Exception as exc:
                    self.logger.warning("resume of task %s failed: %s", task_id, exc)
                    return self._json(
                        HTTPStatus.BAD_GATEWAY,
                        {"ok": False, "error": f"重新下载失败: {exc}"},
                    )
            self.logger.info("admin resumed task %s", task_id)
            return self._json(HTTPStatus.OK, {"ok": True})

        if action == "delete-task":
            if self.downloader is not None:
                self.downloader.cancel(task_id)
            local = Path(task.get("local_path") or "")
            if task.get("local_path") and self._inside_download_dir(local):
                try:
                    local.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    return self._json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"ok": False, "error": f"删除本地文件失败: {exc}"},
                    )
            self.store.delete_task(task_id)
            self.logger.info("admin deleted task %s", task_id)
            return self._json(HTTPStatus.OK, {"ok": True})

        return self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "未知操作"})

    async def _fs_list(self, query: dict) -> tuple[int, dict[str, str], bytes]:
        raw = (query.get("path") or ["/"])[0]
        try:
            path = normalize_remote_dir(raw)
        except ValueError as exc:
            return self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        try:
            result = await self.p115.list_dir(path)
        except P115APIError as exc:
            return self._json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})

        parent = "/"
        if path != "/":
            parent = path.rsplit("/", 1)[0] or "/"
        items = [
            {
                **item,
                "size_text": format_bytes(item["size"]) if not item["is_dir"] else "",
                "url": quote(path.rstrip("/") + "/" + item["name"]),
            }
            for item in result["items"]
        ]
        items.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
        return self._json(
            HTTPStatus.OK,
            {"ok": True, "path": path, "parent": parent, "items": items},
        )

    async def _fs_delete(self, body: bytes) -> tuple[int, dict[str, str], bytes]:
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "请求格式错误"})
        ids = data.get("ids") if isinstance(data, dict) else None
        if not isinstance(ids, list) or not ids:
            return self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "没有选择文件"})
        try:
            await self.p115.delete_fids(ids)
        except (P115APIError, ValueError) as exc:
            return self._json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
        self.logger.info("admin deleted %s 115 items", len(ids))
        return self._json(HTTPStatus.OK, {"ok": True})

    def _inside_download_dir(self, path: Path) -> bool:
        try:
            return path.resolve().is_relative_to(self.settings.download_dir.resolve())
        except (OSError, ValueError):
            return False


# --------------------------------------------------------------------- pages
def _login_page(error: str) -> str:
    notice = f'<p class="err">{_escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录 · TG115 后台</title>
<style>
:root{{color-scheme:dark}}
body{{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;background:#12151c;color:#e6e9ef;
margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center}}
form{{background:#1b2029;padding:28px;border-radius:14px;width:320px;border:1px solid #2a3140}}
h1{{font-size:30px;margin:0 0 6px}}
p{{color:#93a0b5;font-size:14px;margin:0 0 18px}}
input{{width:100%;box-sizing:border-box;padding:11px 12px;border-radius:8px;border:1px solid #333c4d;
background:#11151d;color:#fff;font-size:15px;margin-bottom:14px}}
button{{width:100%;padding:11px;border:0;border-radius:8px;background:#3b82f6;color:#fff;font-size:15px;cursor:pointer}}
button:hover{{background:#2f6fd8}}
.err{{color:#f87171;margin:0 0 12px;font-size:14px}}
</style></head><body>
<form method="post" action="/admin/login">
<h1>TG115 后台</h1>
<p>请输入 ADMIN_PASSWORD</p>
{notice}
<input type="password" name="password" autofocus autocomplete="current-password" placeholder="密码">
<button type="submit">登录</button>
</form></body></html>"""


def _message_page(title: str, text: str) -> str:
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{_escape(title)}</title>
<style>body{{font-family:system-ui,sans-serif;background:#12151c;color:#e6e9ef;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
div{{max-width:520px;padding:28px;background:#1b2029;border:1px solid #2a3140;border-radius:14px}}
h1{{font-size:22px;margin:0 0 10px}}p{{color:#93a0b5;line-height:1.7;margin:0}}</style></head>
<body><div><h1>{_escape(title)}</h1><p>{_escape(text)}</p></div></body></html>"""


def _escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _panel_page() -> str:
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TG115 后台</title>
<style>
:root{color-scheme:dark;--bg:#0b0f16;--panel:#121824;--line:#243044;--text:#e8edf6;--muted:#8b9bb4;--accent:#4f8cff}
*{box-sizing:border-box}
body{margin:0;color:var(--text);font:14px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif;
background:radial-gradient(1100px 560px at 15% -10%,#1b2a4a 0%,transparent 62%),
radial-gradient(900px 500px at 110% 8%,#15352c 0%,transparent 55%),var(--bg)}
header{display:flex;align-items:center;justify-content:space-between;padding:13px 24px;
background:rgba(13,18,27,.82);backdrop-filter:blur(10px);border-bottom:1px solid var(--line);
position:sticky;top:0;z-index:5}
.brand{display:flex;align-items:center;gap:11px}
.logo{width:32px;height:32px;border-radius:10px;display:grid;place-items:center;font-weight:800;color:#06101f;
background:linear-gradient(135deg,#4f8cff,#22d3ee);box-shadow:0 4px 18px rgba(79,140,255,.35)}
h1{font-size:17px;margin:0;font-weight:650;letter-spacing:.01em}
h2{font-size:15px;margin:0 0 12px;color:#d6deec;font-weight:600}
button{background:#232d3e;color:#dfe6f2;border:1px solid #36435a;border-radius:9px;
padding:7px 12px;font-size:13px;cursor:pointer;transition:background .15s,border-color .15s,transform .05s}
button:hover{background:#2d3a4f;border-color:#486083}
button:active{transform:translateY(1px)}
button.primary{background:linear-gradient(135deg,#2f6fed,#4f8cff);border-color:#4f8cff;color:#fff}
button.primary:hover{background:linear-gradient(135deg,#3a7bff,#6aa0ff)}
button.danger{background:#3a191d;border-color:#6b2530;color:#fecaca}
button.danger:hover{background:#4d2027;border-color:#8b2d3a}
main{max-width:1240px;margin:22px auto;padding:0 18px;display:grid;gap:20px}
section{background:linear-gradient(180deg,rgba(24,31,45,.92),rgba(16,22,33,.92));
border:1px solid var(--line);border-radius:16px;padding:18px;box-shadow:0 12px 34px rgba(0,0,0,.28)}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:8px;border-bottom:1px solid #202a3a;vertical-align:top}
th{color:#8697af;font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.05em}
tbody tr:hover{background:rgba(79,140,255,.045)}
.tablewrap{max-height:58vh;overflow:auto;border:1px solid #263041;border-radius:10px}
.tablewrap thead th{position:sticky;top:0;background:#141b27;z-index:1}
td.mono,.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#a9b7cc;word-break:break-all}
.status{display:inline-block;padding:2px 9px;border-radius:99px;font-size:12px;background:#22314a;color:#bcd0ee}
.status.done{background:#103426;color:#6ee7b7}.status.failed{background:#3d1717;color:#fca5a5}
.status.queued,.status.downloading,.status.uploading,.status.offline_submitting{background:#3a2f10;color:#fcd34d}
.status.paused{background:#2b2f3a;color:#cbd5e1}
.err{color:#f87171;font-size:12px}
.muted{color:#7f8ca1;font-size:12px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
input[type=text]{background:#0f1621;border:1px solid #333c4d;color:#e6e9ef;border-radius:9px;
padding:8px 11px;min-width:280px}
#toast{position:fixed;right:18px;bottom:18px;background:#1b2433;border:1px solid #3a4a63;
border-radius:10px;padding:11px 15px;opacity:0;transition:.2s;max-width:420px;box-shadow:0 10px 30px rgba(0,0,0,.35)}
#toast.show{opacity:1}
.counts{display:flex;gap:14px;flex-wrap:wrap;color:#93a0b5;font-size:12px;margin-bottom:10px}
.counts b{color:#e6e9ef}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(330px,1fr));gap:14px}
.kpi{background:linear-gradient(180deg,#111a28,#0d1420);border:1px solid #223149;border-radius:14px;padding:15px}
.kpi-head{display:flex;align-items:center;gap:11px;margin-bottom:12px}
.kpi-ico{width:38px;height:38px;border-radius:11px;display:grid;place-items:center;font-size:19px;
background:linear-gradient(135deg,rgba(79,140,255,.22),rgba(34,211,238,.12));border:1px solid #27456e}
.kpi-title{font-size:15px;font-weight:650}
.metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:9px}
.metric{background:#0c131e;border:1px solid #1e2a3d;border-radius:11px;padding:11px 12px}
.metric .num{font-size:21px;font-weight:750;line-height:1.2;margin-bottom:3px}
.metric .lbl{color:var(--muted);font-size:11px;letter-spacing:.03em}
.trend{display:grid;grid-template-columns:repeat(7,1fr);gap:9px;height:96px;margin-top:14px;padding-top:8px;border-top:1px dashed #1f2a3b}
.trend .bar{display:flex;flex-direction:column;justify-content:flex-end;align-items:center;gap:5px;height:100%;min-width:0}
.trend .bar i{display:block;width:68%;max-width:38px;min-height:4px;border-radius:5px 5px 2px 2px;
background:linear-gradient(180deg,#4f8cff,#2453b0);transition:height .25s ease}
.trend .bar i.zero{height:4px;background:#26344a}
.trend .bar span{font-size:10px;color:#6f809a;white-space:nowrap;overflow:hidden;text-overflow:clip}
.trend-empty{grid-column:1/-1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;height:100%;color:#6f809a;font-size:12px}
.trend-empty b{color:#93a4bd;font-size:13px;font-weight:600}
.build{font-size:11px;color:#8ea0bb;background:#141d2b;border:1px solid #26344a;border-radius:99px;padding:3px 9px;white-space:nowrap}
</style></head><body>
<header><div class="brand"><div class="logo">T</div><h1>TG115 控制台</h1></div>
<div class="row"><span class="build" id="build" title="构建版本">构建 …</span><span id="clock" class="muted"></span>
<form method="post" action="/admin/logout"><button>退出登录</button></form></div></header>
<main>
<section>
<h2>数据统计</h2>
<div class="kpis" id="stats"><div class="muted">加载中…</div></div>
</section>
<section>
<h2>最近任务</h2>
<div class="row" style="align-items:center;gap:10px;margin-bottom:8px">
<button onclick="syncRemote()">同步 115 状态</button>
<button onclick="pauseAll()">⏸ 暂停全部</button>
<button onclick="resumeAll()">▶ 恢复全部</button>
<button class="danger" onclick="clearFailed()">清空失败</button>
<button class="danger" onclick="clearDone()">清空已完成</button>
<button class="danger" onclick="clearAll()">清空全部</button>
<span class="muted" id="syncInfo"></span>
</div>
<div class="counts" id="counts"></div>
<div class="tablewrap"><table><thead><tr><th>ID</th><th>文件</th><th>状态</th><th>大小</th><th>115 路径</th><th>本地文件</th><th>操作</th></tr></thead>
<tbody id="tasks"><tr><td colspan="7" class="muted">加载中…</td></tr></tbody></table></div>
</section>
<section>
<h2>115 文件管理</h2>
<div class="row">
<input id="dirPath" type="text" value="/Telegram" placeholder="/Telegram">
<button class="primary" onclick="browse()">浏览</button>
<button class="danger" onclick="deleteSelected()">删除选中</button>
<span class="muted" id="fsInfo"></span>
</div>
<table style="margin-top:12px"><thead><tr><th style="width:34px"></th><th>名称</th><th>大小</th><th>类型</th><th>ID</th></tr></thead>
<tbody id="files"><tr><td colspan="5" class="muted">输入路径后点“浏览”</td></tr></tbody></table>
</section>
</main>
<div id="toast"></div>
<script>
const $ = (id) => document.getElementById(id);
function esc(v){return String(v??'').replace(/[&<>"']/g,(c)=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function fmtBytes(n){n=Number(n)||0;if(n<=0)return '0 B';const u=['B','KB','MB','GB','TB'];
 let i=0;while(n>=1024&&i<u.length-1){n/=1024;i++;}return (i===0?n.toFixed(0):n.toFixed(1))+' '+u[i];}
function fmtInt(n){return (Number(n)||0).toLocaleString('zh-CN');}
function statCard(title,icon,note,d){
 return `<div class="kpi"><div class="kpi-head"><div class="kpi-ico">${icon}</div>
 <div><div class="kpi-title">${title}</div><div class="muted">${note}</div></div></div>
 <div class="metrics">
  <div class="metric"><div class="num">${fmtInt(d.files)}</div><div class="lbl">直接下载文件</div></div>
  <div class="metric"><div class="num">${fmtBytes(d.bytes)}</div><div class="lbl">代理流量</div></div>
  <div class="metric"><div class="num">${fmtInt(d.offline)}</div><div class="lbl">离线下载</div></div>
 </div></div>`;
}
async function loadStats(){
 try{
  const s=await api('/admin/api/stats');
  const days=(s.recent&&s.recent.length)?s.recent:[{day:'',files:0,offline:0,bytes:0}];
  const max=Math.max(1,...days.map(x=>(x.files||0)+(x.offline||0)));
  const active=days.some(x=>(x.files||0)+(x.offline||0)>0);
  const bars=days.map(r=>{
   const total=(r.files||0)+(r.offline||0);
   const h=total?Math.max(7,Math.round(total/max*100)):0;
   const tip=`${r.day}：下载 ${r.files} · 离线 ${r.offline} · ${fmtBytes(r.bytes)}`;
   return `<div class="bar" title="${tip}">${total?`<i style="height:${h}%"></i>`:'<i class="zero"></i>'}<span>${esc((r.day||'').slice(5))}</span></div>`;
  }).join('');
  const trend=active
   ?`<div class="trend">${bars}</div>`
   :`<div class="trend"><div class="trend-empty"><b>近 7 天暂无记录</b><span>完成一次下载或提交一条离线链接后，这里会出现柱状图</span></div></div>`;
  $('stats').innerHTML=statCard('今日','📅','按北京时间自然日',s.today)+statCard('历史总计','📈','自建库以来累计',s.total)
    +`<div class="kpi"><div class="kpi-head"><div class="kpi-ico">📊</div>
      <div><div class="kpi-title">近 7 天趋势</div><div class="muted">柱高 = 直接下载 + 离线下载</div></div></div>
      ${trend}</div>`;
 }catch(e){/* keep old stats on transient errors */}
}
function fmtBuild(v){
 if(!v) return '构建 …';
 const commit=v.short||'dev';
 const run=v.build?` · #${v.build}`:'';
 return `构建 ${commit}${run}`;
}
async function loadVersion(){
 try{const v=await api('/admin/api/version');$('build').textContent=fmtBuild(v);
  $('build').title=`提交 ${v.commit||'dev'}${v.build?' · 构建号 #'+v.build:''}`;
 }catch(e){/* keep placeholder */}
}
function toast(msg, isErr){const t=$('toast');t.textContent=msg;t.style.borderColor=isErr?'#7f1d1d':'#374151';t.classList.add('show');
 clearTimeout(t._timer);t._timer=setTimeout(()=>t.classList.remove('show'),3200);}
async function api(url, opts={}){
 opts.headers=Object.assign({'X-Requested-With':'tg115-admin'},opts.headers||{});
 const r=await fetch(url,opts);
 if(r.status===401){location.href='/admin/login';throw new Error('未登录');}
 let data={};try{data=await r.json();}catch(e){}
 if(!r.ok||data.ok===false){throw new Error(data.error||('HTTP '+r.status));}
 return data;
}
const STATUS={queued:'排队中',downloading:'下载中',uploading:'上传中',offline_submitting:'提交中',done:'已完成',failed:'失败',paused:'已暂停'};
async function loadTasks(){
 try{
  const data=await api('/admin/api/tasks');
  $('counts').innerHTML=Object.entries(data.counts||{}).map(([k,v])=>`<span>${esc(STATUS[k]||k)} <b>${v}</b></span>`).join('')||'<span>暂无任务</span>';
  if(!data.tasks.length){$('tasks').innerHTML='<tr><td colspan="7" class="muted">还没有任务</td></tr>';return;}
  $('tasks').innerHTML=data.tasks.map(t=>{
   const cls=(t.status||'').replace(/[^a-z_]/g,'');
   const local=t.local_exists?`${fmtBytes(t.local_size)}`:'<span class="muted">已删除/不存在</span>';
   const err=t.error?`<div class="err">${esc(t.error)}</div>`:'';
   const remote=t.remote_path||t.remote_dir||'';
   const stateText={present:'在 115',missing:'115 已删除',deleted:'已从 115 删除'}[t.remote_state]||'';
   const stateCls=t.remote_state==='missing'?'err':'muted';
   const delLocal=t.status==='done'||t.status==='failed'?`<button class="danger" onclick="delLocal(${t.id})">删本地</button>`:'';
   const delRemote=t.remote_id?`<button class="danger" onclick="delRemote(${t.id})">删115</button>`:'';
   const syncBtn=t.remote_id?`<button onclick="syncTask(${t.id})">同步</button>`:'';
   const uploadBtn=(t.kind==='upload'&&t.local_exists&&(t.status==='failed'||t.remote_state==='missing'))?`<button class="primary" onclick="uploadTask(${t.id})">上传115</button>`:'';
   const pauseBtn=(t.status==='queued'||t.status==='downloading')?`<button onclick="pauseTask(${t.id})">暂停</button>`:'';
   const resumeBtn=t.status==='paused'?`<button class="primary" onclick="resumeTask(${t.id})">继续</button>`:'';
   const deleteBtn=(t.status==='queued'||t.status==='downloading'||t.status==='paused')?`<button class="danger" onclick="deleteTask(${t.id})">删除</button>`:'';
   return `<tr><td>${t.id}</td><td><div>${esc(t.filename)}</div><div class="muted">${esc(t.kind)}</div>${err}</td>
   <td><span class="status ${cls}">${esc(STATUS[t.status]||t.status)}</span></td><td>${fmtBytes(t.size||t.local_size)}</td>
   <td class="mono">${esc(remote)}${stateText?`<div class="${stateCls}">${esc(stateText)}</div>`:''}</td><td>${local}</td><td class="row">${uploadBtn}${syncBtn}${pauseBtn}${resumeBtn}${delLocal}${delRemote}${deleteBtn}</td></tr>`;
  }).join('');
 }catch(e){toast(e.message,true);}
}
async function delLocal(id){
 if(!confirm('删除任务 #'+id+' 的记录和本地暂存文件？')) return;
 try{await api('/admin/api/tasks/'+id+'/delete-local',{method:'POST'});toast('已删除本地文件');loadTasks();}
 catch(e){toast(e.message,true);}
}
async function delRemote(id){
 if(!confirm('从 115 网盘删除任务 #'+id+' 对应的文件？此操作不可恢复。')) return;
 try{await api('/admin/api/tasks/'+id+'/delete-remote',{method:'POST'});toast('已删除 115 文件');loadTasks();}
 catch(e){toast(e.message,true);}
}
async function uploadTask(id){
 if(!confirm('把任务 #'+id+' 的本地文件重新上传到 115？')) return;
 try{await api('/admin/api/tasks/'+id+'/upload',{method:'POST'});toast('已加入上传队列');loadTasks();}
 catch(e){toast(e.message,true);}
}
async function pauseTask(id){
 try{await api('/admin/api/tasks/'+id+'/pause',{method:'POST'});toast('已暂停');loadTasks();}
 catch(e){toast(e.message,true);}
}
async function resumeTask(id){
 try{await api('/admin/api/tasks/'+id+'/resume',{method:'POST'});toast('已继续');loadTasks();}
 catch(e){toast(e.message,true);}
}
async function syncTask(id){
 try{const d=await api('/admin/api/tasks/'+id+'/sync-remote',{method:'POST'});toast(d.message||'已同步');loadTasks();}
 catch(e){toast(e.message,true);}
}
async function syncRemote(){
 const info=$('syncInfo');info.textContent='同步中…';
 try{const d=await api('/admin/api/sync-remote',{method:'POST'});
  info.textContent=`在 115：${d.present} · 已删除：${d.missing} · 失败：${d.errors}`;
  toast('115 状态已同步');loadTasks();
 }catch(e){info.textContent='';toast(e.message,true);}
}
async function pauseAll(){
 if(!confirm('暂停所有下载和排队任务？正在上传 115 的文件会完成当前传输。'))return;
 try{const d=await api('/admin/api/pause-all',{method:'POST'});
  toast(`已暂停 ${d.paused} 个任务，取消 ${d.cancelled} 个下载`);loadTasks();
 }catch(e){toast(e.message,true);}
}
async function resumeAll(){
 try{const d=await api('/admin/api/resume-all',{method:'POST'});
  toast(`恢复 ${d.requeued} 个任务，重新下载 ${d.restarted} 个，失败 ${d.failed} 个`);loadTasks();
 }catch(e){toast(e.message,true);}
}
async function clearFailed(){
 if(!confirm('清空所有失败任务记录？本地暂存文件不会被删除。'))return;
 try{const d=await api('/admin/api/tasks/clear-failed',{method:'POST'});
  toast(`已清空 ${d.deleted} 条失败记录`);loadTasks();
 }catch(e){toast(e.message,true);}
}
async function clearDone(){
 if(!confirm('清空所有已完成任务记录？本地文件不会被删除。'))return;
 try{const d=await api('/admin/api/tasks/clear-done',{method:'POST'});
  toast(`已清空 ${d.deleted} 条已完成记录`);loadTasks();
 }catch(e){toast(e.message,true);}
}
async function clearAll(){
 if(!confirm('清空全部任务记录？正在下载的任务会被取消，本地暂存文件不会被删除。'))return;
 try{const d=await api('/admin/api/tasks/clear-all',{method:'POST'});
  toast(`已清空 ${d.deleted} 条记录`);loadTasks();
 }catch(e){toast(e.message,true);}
}
async function deleteTask(id){
 if(!confirm('删除任务 #'+id+'？正在下载的任务会停止，本地暂存文件会一并删除。')) return;
 try{await api('/admin/api/tasks/'+id+'/delete-task',{method:'POST'});toast('已删除任务');loadTasks();}
 catch(e){toast(e.message,true);}
}
function setPath(p){$('dirPath').value=p;browse();}
async function browse(){
 const path=$('dirPath').value.trim()||'/';
 try{
  const data=await api('/admin/api/fs?path='+encodeURIComponent(path));
  $('dirPath').value=data.path;
  $('fsInfo').textContent=data.items.length+' 项';
  const rows=[];
  if(data.path!=='/') rows.push(`<tr><td></td><td><a href="#" data-path="${esc(data.parent)}" onclick="setPath(this.dataset.path);return false">⬆ 上一级</a></td><td></td><td></td><td></td></tr>`);
  rows.push(...data.items.map(it=>{
   const full=(data.path==='/'?'':data.path)+'/'+it.name;
   const name=it.is_dir?`<a href="#" data-path="${esc(full)}" onclick="setPath(this.dataset.path);return false">📁 ${esc(it.name)}</a>`:`📄 ${esc(it.name)}`;
   return `<tr><td><input type="checkbox" class="fsck" value="${it.id}"></td><td>${name}</td>
   <td>${esc(it.size_text)}</td><td>${it.is_dir?'目录':'文件'}</td><td class="mono">${it.id}</td></tr>`;
  }));
  $('files').innerHTML=rows.join('')||'<tr><td colspan="5" class="muted">空目录</td></tr>';
 }catch(e){toast(e.message,true);}
}
async function deleteSelected(){
 const ids=[...document.querySelectorAll('.fsck:checked')].map(x=>Number(x.value)).filter(Boolean);
 if(!ids.length){toast('先勾选要删除的文件/文件夹',true);return;}
 if(!confirm('从 115 删除选中的 '+ids.length+' 项？文件夹会连同内容一起删除，不可恢复。')) return;
 try{await api('/admin/api/fs/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ids})});
  toast('已删除 '+ids.length+' 项');browse();}catch(e){toast(e.message,true);}
}
loadTasks();loadStats();loadVersion();setInterval(loadTasks,5000);setInterval(loadStats,15000);
setInterval(()=>{$('clock').textContent=new Date().toLocaleTimeString('zh-CN',{hour12:false});},1000);
</script></body></html>"""
