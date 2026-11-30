"""Bot 2: submit magnet / download links to 115 offline download."""

from __future__ import annotations

import json
import logging

from telethon import events

from ..config import Settings
from ..db import Store
from ..links import extract_links, prefer_high_definition
from ..paths import month_parts, remote_join
from . import ui
from .base import BaseBot


class OfflineBot(BaseBot):
    bot_name = "offline"

    def __init__(
        self,
        client,
        settings: Settings,
        store: Store,
        queue,
        logger: logging.Logger,
        control=None,
    ) -> None:
        super().__init__(client, settings, store, queue, logger, control)
        self.default_dir = settings.p115_offline_dir

    def register(self) -> None:
        self.register_common()
        self.client.add_event_handler(
            self.on_links,
            events.NewMessage(incoming=True, func=self._is_candidate),
        )

    @staticmethod
    def _is_candidate(event) -> bool:
        text = (event.raw_text or "").strip()
        return bool(text) and not text.startswith("/")

    async def on_links(self, event) -> None:
        if not await self.guard(event):
            return
        text = event.raw_text or ""
        links = extract_links(text)
        original_count = len(links)
        links = prefer_high_definition(
            text, links, self.settings.offline_quality_preference
        )
        if not links:
            await self.reply(
                event,
                "没有识别到可提交的链接。\n"
                "支持 <b>magnet</b>、<b>ed2k</b>、<b>http(s)</b>、<b>ftp</b> 链接，"
                "一行一个或写在同一条消息里均可。",
            )
            return
        if len(links) > self.settings.max_offline_urls:
            await self.reply(
                event,
                f"❌ 单次最多提交 {self.settings.max_offline_urls} 个链接，"
                f"本次收到 {len(links)} 个，请拆分后重试。",
            )
            return

        urls = [link.url for link in links]
        selected_note = (
            f"🎚 已从 {original_count} 个画质链接中自动选择高清版本\n"
            if original_count > len(links)
            else ""
        )
        directory = self.effective_dir(event.chat_id)
        moment = getattr(event.message, "date", None)
        if moment is not None:
            year, month = month_parts(moment, self.settings.tz)
            target = remote_join(directory, year, month)
        else:
            target = directory
        paused = bool(self.control and self.control.paused)
        task_id = self.store.create_task(
            kind="offline",
            chat_id=int(event.chat_id),
            bot=self.bot_name,
            user_id=event.sender_id,
            message_id=getattr(event.message, "id", None),
            filename=f"{len(urls)} 个链接",
            remote_dir=directory,
            status="paused" if paused else "queued",
            payload=json.dumps(
                {
                    "urls": urls,
                    "date": getattr(event.message, "date", None).isoformat()
                    if getattr(event.message, "date", None)
                    else "",
                }
            ),
        )
        try:
            sent = await event.reply(
                "📥 已收到提交请求\n"
                f"🔗 {len(urls)} 个链接\n"
                f"{selected_note}"
                f"🎯 <code>{ui.esc(target)}</code>\n"
                + (
                    "⏸ 服务已暂停，恢复后自动提交。"
                    if paused
                    else "提交到 115 离线下载中…"
                ),
                parse_mode="html",
            )
            self.store.update_task(task_id, status_message_id=sent.id)
        except Exception as exc:
            self.logger.warning("could not send acknowledgement: %s", exc)

        if not paused:
            await self.queue.put(task_id)
