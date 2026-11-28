"""Tests for user-facing message rendering."""

from __future__ import annotations

import unittest
from pathlib import Path

from .support import TempDir
from app.config import load_settings
from app.db import Store
from app.tg import ui

ENV = {
    "TG_API_ID": "123456",
    "TG_API_HASH": "0123456789abcdef0123456789abcdef",
    "TG_BOT_INGEST_TOKEN": "111:ingest-token",
    "TG_BOT_OFFLINE_TOKEN": "222:offline-token",
}


class UiTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.store = Store(Path(self._tmp.name) / "tasks.sqlite3")
        self.settings = load_settings(dict(ENV))

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_esc(self):
        self.assertEqual(ui.esc("<b>&\"'"), "&lt;b&gt;&amp;\"'")

    def test_progress_bar(self):
        self.assertEqual(ui.progress_bar(0, 0), "")
        self.assertIn("0.0%", ui.progress_bar(0, 100))
        self.assertIn("50.0%", ui.progress_bar(50, 100))
        self.assertIn("100.0%", ui.progress_bar(100, 50))

    def test_format_eta(self):
        self.assertEqual(ui.format_eta(0), "")
        self.assertEqual(ui.format_eta(-1), "")
        self.assertEqual(ui.format_eta(float("nan")), "")
        self.assertEqual(ui.format_eta(59), "00:59")
        self.assertEqual(ui.format_eta(125), "02:05")
        self.assertEqual(ui.format_eta(3725), "1:02:05")

    def test_progress_text(self):
        text = ui.progress_text("<x>.mkv", 50, 100, speed=1024 * 1024, eta=120)
        self.assertIn("50.0%", text)
        self.assertIn("&lt;x&gt;.mkv", text)
        self.assertIn("1.0 MB/s", text)
        self.assertIn("剩余 02:00", text)
        unknown_total = ui.progress_text("a", 10, 0)
        self.assertIn("10 B", unknown_total)
        self.assertNotIn("剩余", unknown_total)

    def test_task_line(self):
        task = {
            "id": 7,
            "filename": "a<b>.mp4",
            "status": "failed",
            "kind": "upload",
            "created_at": "2026-01-01T00:00:00+00:00",
            "error": "空间不足",
        }
        line = ui.task_line(task)
        self.assertIn("#7", line)
        self.assertIn("a&lt;b&gt;.mp4", line)
        self.assertIn("失败", line)
        self.assertIn("空间不足", line)

    def test_help_mentions_commands_and_limits(self):
        help_text = ui.help_text(self.settings, "ingest", 42)
        for needle in ("/help", "/dir", "/status", "/files", "2.0 GB", "42"):
            self.assertIn(needle, help_text)
        offline_help = ui.help_text(self.settings, "offline", None)
        self.assertIn("磁力", offline_help)
        self.assertIn("115 离线下载", offline_help)

    def test_status_text_and_files(self):
        self.assertIn("暂时没有任务", ui.files_text([]))
        self.store.create_task(kind="upload", chat_id=1, filename="a")
        self.store.create_task(kind="upload", chat_id=1, filename="b", status="done")
        text = ui.status_text(self.store, self.settings, 1, "ingest")
        self.assertIn("进行中：1", text)
        self.assertIn("已完成：1", text)
        self.assertIn("/Telegram", text)
        self.assertIn("cookie", text)

        files = ui.files_text(self.store.list_tasks(chat_id=1))
        self.assertIn("#", files)
        self.assertIn("a", files)


if __name__ == "__main__":
    unittest.main()
