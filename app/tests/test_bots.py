"""Regression tests for the bot command/task wiring.

These use fake Telethon messages, so they only run where Telethon is
importable (the runtime image and the compat test environment).
"""

from __future__ import annotations

import logging
import unittest
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from types import SimpleNamespace

from app.config import load_settings
from app.core.downloader import DownloadJob
from app.db import Store
from app.tests.support import TempDir

try:
    from app.tg.ingest_bot import IngestBot
    from app.tg.offline_bot import OfflineBot

    HAVE_TELETHON = True
except ModuleNotFoundError:  # pragma: no cover - depends on environment
    HAVE_TELETHON = False

BASE_ENV = {
    "TG_API_ID": "123456",
    "TG_API_HASH": "0123456789abcdef0123456789abcdef",
    "TG_BOT_INGEST_TOKEN": "111:ingest-token",
    "TG_BOT_OFFLINE_TOKEN": "222:offline-token",
    "ALLOW_ANY_USER": "true",
}

LOG = logging.getLogger("test.bots")


class FakeFile:
    def __init__(self, name: str, size: int) -> None:
        self.name = name
        self.size = size
        self.ext = "." + name.rsplit(".", 1)[-1] if "." in name else ".bin"


class FakeReply:
    def __init__(self, message_id: int) -> None:
        self.id = message_id


class FakeMessage:
    def __init__(self, text: str = "", message_id: int = 10) -> None:
        self.id = message_id
        self.chat_id = 1001
        self.sender_id = 2002
        self.is_private = True
        self.out = False
        self.grouped_id = None
        self.date = datetime(2026, 11, 30, 1, 2, 3, tzinfo=timezone.utc)
        self.text = text
        self.raw_text = text
        self.document = object()
        self.video = self.audio = self.photo = self.voice = None
        self.file = FakeFile("movie.mkv", 1024 * 1024)
        self.replies: list[str] = []
        self.reply_ids: list[int] = []

    async def reply(self, text: str, **kwargs) -> FakeReply:
        self.replies.append(text)
        self.reply_ids.append(9000 + len(self.replies))
        return FakeReply(self.reply_ids[-1])


@dataclass
class FakeEvent:
    raw_text: str
    chat_id: int = 1001
    sender_id: int = 2002
    is_private: bool = True

    def __post_init__(self) -> None:
        self.message = SimpleNamespace(id=33)
        self.replies: list[str] = []

    async def reply(self, text: str, **kwargs) -> FakeReply:
        self.replies.append(text)
        return FakeReply(8000 + len(self.replies))


class FakeDownloader:
    def __init__(self) -> None:
        self.jobs: list[DownloadJob] = []

    async def submit(self, job: DownloadJob) -> None:
        self.jobs.append(job)


class FakeQueue:
    def __init__(self) -> None:
        self.ids: list[int] = []

    async def put(self, task_id: int) -> None:
        self.ids.append(task_id)


@unittest.skipUnless(HAVE_TELETHON, "telethon is not installed")
class BotTaskWiringTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TempDir()
        env = dict(
            BASE_ENV,
            STATE_DIR=str(self.tmp.path / "state"),
            DOWNLOAD_DIR=str(self.tmp.path / "downloads"),
        )
        self.settings = load_settings(env)
        self.store = Store(self.tmp.path / "state" / "tasks.sqlite3")

    async def asyncTearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    async def test_ingest_accept_uses_integer_task_id(self) -> None:
        downloader = FakeDownloader()
        bot = IngestBot(
            None, self.settings, self.store, FakeQueue(), downloader, LOG
        )
        message = FakeMessage()

        await bot.accept(message)

        self.assertEqual(len(downloader.jobs), 1)
        job = downloader.jobs[0]
        self.assertIsInstance(job.task_id, int)
        stored = self.store.get_task(job.task_id)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["status"], "queued")
        self.assertEqual(stored["status_message_id"], message.reply_ids[0])
        self.assertEqual(stored["filename"], "movie.mkv")

    async def test_photos_are_skipped_by_default(self) -> None:
        bot = IngestBot(
            None, self.settings, self.store, FakeQueue(), FakeDownloader(), LOG
        )
        message = FakeMessage()
        message.document = None
        message.photo = object()
        event = SimpleNamespace(message=message)

        self.assertFalse(bot._is_single_media(event))

        bot.settings = replace(self.settings, skip_photos=False)
        self.assertTrue(bot._is_single_media(event))

    async def test_offline_bot_queues_integer_task_id(self) -> None:
        queue = FakeQueue()
        bot = OfflineBot(None, self.settings, self.store, queue, LOG)
        event = FakeEvent(
            "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        )

        await bot.on_links(event)

        self.assertEqual(len(queue.ids), 1)
        self.assertIsInstance(queue.ids[0], int)
        stored = self.store.get_task(queue.ids[0])
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["kind"], "offline")
        self.assertEqual(stored["status"], "queued")

    async def test_paused_control_holds_new_uploads(self) -> None:
        from app.core.control import ServiceControl

        control = ServiceControl()
        control.paused = True
        downloader = FakeDownloader()
        bot = IngestBot(
            None, self.settings, self.store, FakeQueue(), downloader, LOG, control
        )
        message = FakeMessage()

        await bot.accept(message)

        self.assertEqual(downloader.jobs, [])
        task = self.store.list_tasks(limit=1)[0]
        self.assertEqual(task["status"], "paused")
        self.assertTrue(any("已暂停" in reply for reply in message.replies))

    async def test_paused_control_holds_new_offline_links(self) -> None:
        from app.core.control import ServiceControl

        control = ServiceControl()
        control.paused = True
        queue = FakeQueue()
        bot = OfflineBot(None, self.settings, self.store, queue, LOG, control)
        event = FakeEvent(
            "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        )

        await bot.on_links(event)

        self.assertEqual(queue.ids, [])
        task = self.store.list_tasks(limit=1)[0]
        self.assertEqual(task["status"], "paused")
        self.assertTrue(any("已暂停" in reply for reply in event.replies))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
