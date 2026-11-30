"""Edit status messages in the chat that owns a task."""

from __future__ import annotations

import logging
import time

from ..db import Store
from . import ui

try:  # pragma: no cover - only used to special-case harmless Telegram errors
    from telethon.errors import FloodWaitError, MessageNotModifiedError
except Exception:  # pragma: no cover
    FloodWaitError = None  # type: ignore[assignment,misc]
    MessageNotModifiedError = None  # type: ignore[assignment,misc]


class Notifier:
    def __init__(self, clients: dict, store: Store, logger: logging.Logger) -> None:
        self.clients = clients
        self.store = store
        self.logger = logger
        self._samples: dict[int, tuple[float, int]] = {}
        self._speeds: dict[int, float] = {}

    def _client(self, task: dict):
        return self.clients.get(task.get("bot") or "ingest")

    async def edit(self, task: dict, text: str) -> None:
        client = self._client(task)
        if client is None:
            return
        chat_id = int(task["chat_id"])
        message_id = task.get("status_message_id")
        try:
            if message_id:
                await client.edit_message(
                    chat_id, int(message_id), text, parse_mode="html"
                )
            else:
                await client.send_message(
                    chat_id, text, parse_mode="html", link_preview=False
                )
        except Exception as exc:  # Telegram deletes, flood waits, ...
            if MessageNotModifiedError is not None and isinstance(
                exc, MessageNotModifiedError
            ):
                return
            if FloodWaitError is not None and isinstance(exc, FloodWaitError):
                # Telegram asks us to slow down; the next progress update (or a
                # terminal edit) will refresh the message anyway.
                self.logger.debug(
                    "status edit for task %s hit FloodWait(%ss)",
                    task.get("id"),
                    getattr(exc, "seconds", "?"),
                )
                return
            self.logger.warning("could not update status message for task %s: %s", task.get("id"), exc)

    async def progress(self, task_id: int, current: int, total: int) -> None:
        task = self.store.get_task(task_id)
        if not task or task["status"] not in {"downloading", "queued"}:
            # The download is over (or the task vanished): drop the samples.
            self._samples.pop(task_id, None)
            self._speeds.pop(task_id, None)
            return
        now = time.monotonic()
        previous = self._samples.get(task_id)
        self._samples[task_id] = (now, int(current))
        speed = self._speeds.get(task_id, 0.0)
        if previous is not None:
            elapsed = now - previous[0]
            delta = int(current) - previous[1]
            if elapsed >= 0.5 and delta >= 0:
                instant = delta / elapsed
                speed = instant if speed <= 0 else speed * 0.6 + instant * 0.4
                self._speeds[task_id] = speed
        eta = (total - current) / speed if total > 0 and speed > 0 else 0.0
        name = task.get("filename") or "文件"
        await self.edit(task, ui.progress_text(name, int(current), int(total), speed, eta))

    async def failure(self, task: dict, exc: BaseException) -> None:
        await self.edit(
            task,
            "❌ 任务失败\n"
            f"📄 <code>{ui.esc(task.get('filename') or '-')}</code>\n"
            f"原因：<code>{ui.esc(exc)}</code>",
        )
