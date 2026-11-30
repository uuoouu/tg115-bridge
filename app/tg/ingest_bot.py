"""Bot 1: receive Telegram media, queue a download + 115 upload."""

from __future__ import annotations

import json
import logging

from telethon import events

from ..config import Settings
from ..core.downloader import DownloadJob, MediaDownloader
from ..db import Store
from ..paths import format_bytes, local_download_path
from . import ui
from .base import BaseBot


def _has_media(message) -> bool:
    try:
        return bool(
            message.document
            or message.video
            or message.audio
            or message.photo
            or message.voice
        )
    except Exception:
        return False


def _is_photo(message) -> bool:
    try:
        return bool(message.photo)
    except Exception:
        return False


def _filename_for(message) -> str | None:
    try:
        media_file = message.file
    except Exception:
        media_file = None
    if media_file is None:
        return None
    return media_file.name or f"{message.id}{media_file.ext or '.bin'}"


def _size_for(message) -> int:
    try:
        return int(message.file.size or 0)
    except Exception:
        return 0


class IngestBot(BaseBot):
    bot_name = "ingest"

    def __init__(
        self,
        client,
        settings: Settings,
        store: Store,
        queue,
        downloader: MediaDownloader,
        logger: logging.Logger,
        control=None,
    ) -> None:
        super().__init__(client, settings, store, queue, logger, control)
        self.default_dir = settings.p115_upload_base
        self.downloader = downloader

    def register(self) -> None:
        self.register_common()
        self.client.add_event_handler(
            self.on_album, events.Album()
        )
        self.client.add_event_handler(
            self.on_single,
            events.NewMessage(incoming=True, func=self._is_single_media),
        )

    def _is_single_media(self, event) -> bool:
        message = event.message
        if self.settings.skip_photos and _is_photo(message):
            return False
        return message.grouped_id is None and _has_media(message)

    async def on_single(self, event) -> None:
        if not await self.guard(event):
            return
        await self.accept(event.message)

    async def on_album(self, event) -> None:
        if not await self.guard(event):
            return
        for message in event.messages:
            if getattr(message, "out", False):
                continue
            if self.settings.skip_photos and _is_photo(message):
                continue
            await self.accept(message)

    async def accept(self, message) -> None:
        """Create one task per media message (albums call this per item)."""

        if not _has_media(message):
            return
        if self.settings.skip_photos and _is_photo(message):
            return
        filename = _filename_for(message)
        if not filename:
            return
        size = _size_for(message)
        if size and size > self.settings.max_file_bytes:
            await message.reply(
                "❌ 文件超过大小上限 "
                f"({format_bytes(self.settings.max_file_bytes)})，未处理。",
                parse_mode="html",
            )
            return

        chat_id = int(message.chat_id)
        moment = message.date
        destination = local_download_path(
            self.settings.download_dir,
            moment,
            self.settings.tz,
            message.id,
            filename,
        )
        api_message_id = message.id
        paused = bool(self.control and self.control.paused)
        task_id = self.store.create_task(
            kind="upload",
            chat_id=chat_id,
            bot=self.bot_name,
            user_id=message.sender_id,
            message_id=api_message_id,
            filename=filename,
            local_path=str(destination),
            expected_size=size,
            remote_dir=self.effective_dir(chat_id),
            payload=json.dumps({"date": moment.isoformat()}),
            status="paused" if paused else "queued",
        )
        try:
            sent = await message.reply(
                ("⏸ 服务已暂停，任务已排队\n" if paused else "📥 已收到文件，开始下载\n")
                + f"📄 <code>{ui.esc(filename)}</code>\n"
                + f"📦 {format_bytes(size)}\n"
                + f"🎯 <code>{ui.esc(self.effective_dir(chat_id))}</code>",
                parse_mode="html",
            )
            self.store.update_task(task_id, status_message_id=sent.id)
        except Exception as exc:
            self.logger.warning("could not send acknowledgement: %s", exc)

        if not paused:
            await self.downloader.submit(DownloadJob(task_id, message, destination))
