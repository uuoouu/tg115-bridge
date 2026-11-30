"""Upload a downloaded Telegram file to 115."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from ..config import Settings
from ..db import Store
from ..paths import format_bytes, month_parts, remote_join
from ..tg.notifier import Notifier
from .p115 import P115APIError, P115Service


class IngestService:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        p115: P115Service,
        notifier: Notifier,
        logger: logging.Logger,
    ) -> None:
        self.settings = settings
        self.store = store
        self.p115 = p115
        self.notifier = notifier
        self.logger = logger

    async def handle(self, task: dict) -> None:
        task_id = int(task["id"])
        local = Path(task["local_path"] or "")
        error: str | None = None
        try:
            if not local.is_file():
                raise IngestError("本地暂存文件不存在，可能已被清理，请重新发送")
            size = local.stat().st_size
            if size > self.settings.max_file_bytes:
                raise IngestError(
                    f"文件超过上限 {format_bytes(self.settings.max_file_bytes)}"
                )

            moment = self._moment(task)
            year, month = month_parts(moment, self.settings.tz)
            base = task["remote_dir"] or self.settings.p115_upload_base
            remote_dir = remote_join(base, year, month)
            filename = task["filename"] or local.name

            self.store.update_task(
                task_id,
                status="uploading",
                remote_path=remote_dir,
                size=size,
                error=None,
            )
            await self.notifier.edit(
                task,
                "⏫ 正在上传到 115（115 接口不返回上传进度）\n"
                f"📂 <code>{remote_dir}</code>\n"
                f"📦 {format_bytes(size)}",
            )

            result = await self.p115.upload(local, remote_dir, filename=filename)
            remote_name = result.get("name") or filename
            remote_path = f"{remote_dir.rstrip('/')}/{remote_name}"
            self.store.update_task(
                task_id,
                status="done",
                remote_path=remote_path,
                remote_id=str(result.get("remote_id") or ""),
                size=size,
                error=None,
            )

            if not self.settings.keep_local:
                try:
                    local.unlink()
                except OSError as exc:
                    self.logger.warning("could not delete %s: %s", local, exc)

            await self.notifier.edit(
                task,
                "✅ 已上传到 115\n"
                f"📄 <code>{remote_path}</code>\n"
                f"📦 {format_bytes(size)}",
            )
        except (IngestError, P115APIError) as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user below
            self.logger.exception("upload task %s failed", task_id)
            error = f"上传失败: {exc}"

        if error is not None:
            self.store.update_task(task_id, status="failed", error=error)
            await self.notifier.edit(task, f"❌ 上传失败\n<code>{error}</code>")

    @staticmethod
    def _moment(task: dict) -> datetime:
        for raw in (_payload_date(task), task.get("created_at") or ""):
            try:
                moment = datetime.fromisoformat(raw)
            except (TypeError, ValueError):
                continue
            if moment.tzinfo is None:
                return moment.replace(tzinfo=timezone.utc)
            return moment
        return datetime.now(timezone.utc)


def _payload_date(task: dict) -> str:
    raw = task.get("payload")
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    return str(data.get("date") or "")


class IngestError(RuntimeError):
    pass
