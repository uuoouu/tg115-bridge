"""Regression tests for Telethon API usage (skipped when telethon is absent)."""

from __future__ import annotations

import importlib.util
import logging
import unittest
from pathlib import Path

HAS_TELETHON = importlib.util.find_spec("telethon") is not None


class _FakeClient:
    def __init__(self) -> None:
        self.handlers = []

    def add_event_handler(self, callback, event) -> None:
        self.handlers.append((callback, event))


class _FakeSettings:
    p115_upload_base = "/Telegram"
    max_file_bytes = 100
    download_dir = Path(".testwork/downloads")
    tz = None
    allowed_user_ids = frozenset()
    allow_any_user = True


class _FakeStore:
    def get_dir(self, *args):
        return "/Telegram"


@unittest.skipUnless(HAS_TELETHON, "telethon not installed")
class TelethonCompatibilityTests(unittest.TestCase):
    def test_event_builders_accept_our_arguments(self):
        from telethon import events

        self.assertIsNotNone(events.Album())
        self.assertIsNotNone(events.NewMessage(incoming=True))
        self.assertIsNotNone(events.NewMessage(incoming=True, func=lambda e: True))

    def test_ingest_bot_registers_album_and_single_message_handlers(self):
        from app.tg.ingest_bot import IngestBot

        client = _FakeClient()
        bot = IngestBot(
            client,
            _FakeSettings(),
            _FakeStore(),
            queue=None,
            downloader=object(),
            logger=logging.getLogger("test"),
        )
        bot.register()
        names = [type(event).__name__ for _, event in client.handlers]
        self.assertIn("Album", names)
        self.assertIn("NewMessage", names)
