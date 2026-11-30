"""Shared command handling for both bots."""

from __future__ import annotations

import logging

from telethon import events

from ..config import Settings, is_user_allowed
from ..db import Store
from ..paths import normalize_remote_dir
from . import ui

CMD_START = r"(?i)^/start(?:@\w+)?(?:\s+[\s\S]+)?$"
CMD_HELP = r"(?i)^/help(?:@\w+)?(?:\s+[\s\S]+)?$"
CMD_ID = r"(?i)^/id(?:@\w+)?(?:\s+[\s\S]+)?$"
CMD_DIR = r"(?i)^/dir(?:@\w+)?(?:\s+([\s\S]+))?$"
CMD_STATUS = r"(?i)^/status(?:@\w+)?(?:\s+[\s\S]+)?$"
CMD_FILES = r"(?i)^/files(?:@\w+)?(?:\s+[\s\S]+)?$"


class BaseBot:
    bot_name = "ingest"
    default_dir = "/"

    def __init__(
        self,
        client,
        settings: Settings,
        store: Store,
        queue,
        logger: logging.Logger,
        control=None,
    ) -> None:
        self.client = client
        self.settings = settings
        self.store = store
        self.queue = queue
        self.logger = logger
        self.control = control

    # ------------------------------------------------------------- utilities
    async def reply(self, event, text: str) -> None:
        target = event
        if not hasattr(event, "reply") and getattr(event, "messages", None):
            target = event.messages[0]
        try:
            await target.reply(text, parse_mode="html", link_preview=False)
        except Exception as exc:
            self.logger.warning("could not send reply: %s", exc)

    async def guard(self, event) -> bool:
        user_id = getattr(event, "sender_id", None)
        if not is_user_allowed(self.settings, user_id):
            await self.reply(
                event,
                "⛔ 你没有使用权限。\n"
                f"你的 Telegram ID：<code>{ui.esc(user_id)}</code>\n"
                "请把该 ID 填入 .env 的 <code>TG_ALLOWED_USER_IDS</code> 后重启容器。",
            )
            return False
        if not getattr(event, "is_private", False):
            await self.reply(event, "请在与机器人的私聊中使用此功能。")
            return False
        return True

    def effective_dir(self, chat_id: int) -> str:
        return self.store.get_dir(chat_id, self.bot_name, self.default_dir)

    # -------------------------------------------------------------- commands
    def register_common(self) -> None:
        self.client.add_event_handler(
            self.on_help, events.NewMessage(incoming=True, pattern=CMD_START)
        )
        self.client.add_event_handler(
            self.on_help, events.NewMessage(incoming=True, pattern=CMD_HELP)
        )
        self.client.add_event_handler(
            self.on_id, events.NewMessage(incoming=True, pattern=CMD_ID)
        )
        self.client.add_event_handler(
            self.on_dir, events.NewMessage(incoming=True, pattern=CMD_DIR)
        )
        self.client.add_event_handler(
            self.on_status, events.NewMessage(incoming=True, pattern=CMD_STATUS)
        )
        self.client.add_event_handler(
            self.on_files, events.NewMessage(incoming=True, pattern=CMD_FILES)
        )

    async def on_help(self, event) -> None:
        await self.reply(
            event, ui.help_text(self.settings, self.bot_name, getattr(event, "sender_id", None))
        )

    async def on_id(self, event) -> None:
        await self.reply(
            event,
            "🆔 你的用户 ID："
            f"<code>{ui.esc(getattr(event, 'sender_id', None))}</code>\n"
            f"💬 当前聊天 ID：<code>{ui.esc(getattr(event, 'chat_id', None))}</code>",
        )

    async def on_dir(self, event) -> None:
        if not await self.guard(event):
            return
        text = (event.raw_text or "").strip()
        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            directory = self.effective_dir(event.chat_id)
            await self.reply(
                event,
                f"📂 当前目标目录：<code>{ui.esc(directory)}</code>\n"
                "发送 <code>/dir /路径</code> 可修改；目录不存在时会自动创建。",
            )
            return
        raw = parts[1].strip().strip("`'\"")
        try:
            directory = normalize_remote_dir(raw)
        except ValueError as exc:
            await self.reply(event, f"❌ 路径无效：{ui.esc(exc)}")
            return
        if "<" in directory or ">" in directory:
            await self.reply(event, "❌ 115 目录名不能包含 < 或 >。")
            return
        if len(directory) > 250 or directory.count("/") > 25:
            await self.reply(event, "❌ 115 目录层级或长度超出限制。")
            return
        self.store.set_setting(event.chat_id, self.bot_name, "remote_dir", directory)
        await self.reply(event, f"✅ 目标目录已设置为 <code>{ui.esc(directory)}</code>")

    async def on_status(self, event) -> None:
        if not await self.guard(event):
            return
        await self.reply(
            event, ui.status_text(self.store, self.settings, event.chat_id, self.bot_name)
        )

    async def on_files(self, event) -> None:
        if not await self.guard(event):
            return
        tasks = self.store.list_tasks(chat_id=event.chat_id, limit=10)
        await self.reply(event, ui.files_text(tasks))
