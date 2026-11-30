"""Submit magnet / ed2k / http links to the 115 offline downloader."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from ..config import Settings
from ..db import Store
from ..paths import month_parts, remote_join
from ..tg.notifier import Notifier
from .p115 import P115APIError, P115Service


class OfflineService:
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
        error: str | None = None
        urls: list[str] = []
        try:
            payload = json.loads(task["payload"] or "{}")
            urls = [str(url) for url in payload.get("urls") or [] if url]
            if not urls:
                raise OfflineError("任务里没有链接")
            base = task["remote_dir"] or self.settings.p115_offline_dir
            moment = self._moment(task, payload)
            year, month = month_parts(moment, self.settings.tz)
            target = remote_join(base, year, month)

            self.store.update_task(
                task_id, status="offline_submitting", remote_path=target, error=None
            )
            await self.notifier.edit(
                task, f"📥 正在提交 {len(urls)} 个链接到 115 离线下载\n<code>{target}</code>"
            )
            await self.p115.add_offline(urls, target)
            self.store.update_task(
                task_id, status="done", remote_path=target, error=None
            )
            try:
                day = datetime.now(self.settings.tz).strftime("%Y-%m-%d")
                self.store.record_offline(task_id, len(urls), day)
            except Exception:  # noqa: BLE001 - stats must never break a submission
                self.logger.exception("could not record offline stats")
            await self.notifier.edit(
                task,
                f"✅ 已提交 {len(urls)} 个链接到 115 离线下载\n"
                f"📂 <code>{target}</code>\n"
                "115 会自行下载，完成后可在 115 的「离线下载」中查看。",
            )
        except (OfflineError, P115APIError) as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user below
            self.logger.exception("offline task %s failed", task_id)
            error = f"离线下载提交失败: {exc}"

        if error is not None:
            self.store.update_task(task_id, status="failed", error=error)
            await self.notifier.edit(task, f"❌ 提交失败\n<code>{error}</code>")

    @staticmethod
    def _moment(task: dict, payload: dict) -> datetime:
        raw = payload.get("date") or task.get("created_at") or ""
        try:
            moment = datetime.fromisoformat(str(raw))
        except ValueError:
            moment = datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment

    @staticmethod
    def describe(urls: list[str]) -> str:
        if not urls:
            return "无"
        return f"{len(urls)} 个链接"


class OfflineError(RuntimeError):
    pass
