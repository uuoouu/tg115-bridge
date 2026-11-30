"""Tests for the upload and offline task handlers with fake services."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path

from .support import TempDir
from app.config import load_settings
from app.core.ingest import IngestService
from app.core.offline import OfflineService
from app.core.p115 import P115APIError
from app.db import Store

BASE_ENV = {
    "TG_API_ID": "123456",
    "TG_API_HASH": "0123456789abcdef0123456789abcdef",
    "TG_BOT_INGEST_TOKEN": "111:ingest-token",
    "TG_BOT_OFFLINE_TOKEN": "222:offline-token",
}


class FakeNotifier:
    def __init__(self):
        self.edits: list[str] = []

    async def edit(self, task, text):
        self.edits.append(text)

    async def progress(self, task_id, current, total):
        pass

    async def failure(self, task, exc):
        self.edits.append(f"failed: {exc}")


class FakeP115:
    def __init__(self, fail: bool = False):
        self.calls: list[tuple] = []
        self.fail = fail

    async def ensure_dir(self, remote_dir):
        return {"id": 1}

    async def upload(self, local: Path, remote_dir: str, *, filename=None):
        if self.fail:
            raise P115APIError("115 空间不足")
        self.calls.append((str(local), remote_dir, filename))
        return {"dir_id": 1, "file_id": 99, "name": filename or local.name, "raw": {}}

    async def add_offline(self, urls, remote_dir):
        if self.fail:
            raise P115APIError("cookie 失效")
        self.calls.append((list(urls), remote_dir))
        return {"raw": {}}


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.root = Path(self._tmp.name)
        self.settings = replace(
            load_settings(dict(BASE_ENV)),
            download_dir=self.root / "downloads",
            state_dir=self.root / "state",
            p115_cookie_file=self.root / "state" / "cookies.txt",
        )
        (self.root / "downloads").mkdir(parents=True)
        self.store = Store(self.root / "state" / "tasks.sqlite3")
        self.notifier = FakeNotifier()

    async def asyncTearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _upload_task(self, payload=None, remote_dir="/Telegram"):
        path = self.root / "downloads" / "clip.mp4"
        path.write_bytes(b"x" * 32)
        task_id = self.store.create_task(
            kind="upload",
            chat_id=5,
            filename="clip.mp4",
            local_path=str(path),
            remote_dir=remote_dir,
            payload=json.dumps(payload or {"date": "2026-01-31T17:30:00+00:00"}),
        )
        return self.store.get_task(task_id), path

    async def test_upload_uses_year_month_from_message_date(self):
        task, path = self._upload_task()
        p115 = FakeP115()
        service = IngestService(self.settings, self.store, p115, self.notifier, None)
        await service.handle(task)

        self.assertEqual(
            p115.calls, [(str(path), "/Telegram/2026/02", "clip.mp4")]
        )
        updated = self.store.get_task(task["id"])
        self.assertEqual(updated["status"], "done")
        self.assertEqual(updated["remote_path"], "/Telegram/2026/02/clip.mp4")
        self.assertFalse(path.exists())  # KEEP_LOCAL defaults to false
        self.assertTrue(any("✅" in text for text in self.notifier.edits))

    async def test_upload_keeps_original_filename_on_115(self):
        path = self.root / "downloads" / "1501_原始 视频.mkv"
        path.write_bytes(b"x" * 16)
        task_id = self.store.create_task(
            kind="upload",
            chat_id=5,
            filename="原始 视频.mkv",
            local_path=str(path),
            remote_dir="/Telegram",
            payload=json.dumps({"date": "2026-01-31T17:30:00+00:00"}),
        )
        p115 = FakeP115()
        service = IngestService(self.settings, self.store, p115, self.notifier, None)
        await service.handle(self.store.get_task(task_id))

        self.assertEqual(p115.calls[0][2], "原始 视频.mkv")
        updated = self.store.get_task(task_id)
        self.assertEqual(updated["remote_path"], "/Telegram/2026/02/原始 视频.mkv")

    async def test_upload_keeps_local_file_when_configured(self):
        self.settings = replace(self.settings, keep_local=True)
        task, path = self._upload_task()
        service = IngestService(
            self.settings, self.store, FakeP115(), self.notifier, None
        )
        await service.handle(task)
        self.assertTrue(path.exists())

    async def test_upload_failure_is_recorded_and_reported(self):
        task, _path = self._upload_task()
        service = IngestService(
            self.settings, self.store, FakeP115(fail=True), self.notifier, None
        )
        await service.handle(task)
        updated = self.store.get_task(task["id"])
        self.assertEqual(updated["status"], "failed")
        self.assertIn("空间不足", updated["error"])
        self.assertTrue(any("失败" in text for text in self.notifier.edits))

    async def test_upload_missing_staging_file(self):
        task, path = self._upload_task()
        path.unlink()
        p115 = FakeP115()
        service = IngestService(self.settings, self.store, p115, self.notifier, None)
        await service.handle(task)
        self.assertEqual(self.store.get_task(task["id"])["status"], "failed")
        self.assertEqual(p115.calls, [])

    async def test_offline_submits_all_urls(self):
        urls = ["magnet:?xt=urn:btih:" + "a" * 40, "https://example.com/a.zip"]
        task_id = self.store.create_task(
            kind="offline",
            chat_id=5,
            filename="2 个链接",
            remote_dir="/Offline",
            payload=json.dumps(
                {"urls": urls, "date": "2026-01-31T17:30:00+00:00"}
            ),
        )
        p115 = FakeP115()
        service = OfflineService(self.settings, self.store, p115, self.notifier, None)
        await service.handle(self.store.get_task(task_id))

        self.assertEqual(p115.calls, [(urls, "/Offline/2026/02")])
        self.assertEqual(self.store.get_task(task_id)["status"], "done")
        self.assertEqual(self.store.stats("2000-01-01")["total"]["offline"], 2)

    async def test_offline_without_urls_fails(self):
        task_id = self.store.create_task(
            kind="offline", chat_id=5, payload=json.dumps({"urls": []})
        )
        service = OfflineService(
            self.settings, self.store, FakeP115(), self.notifier, None
        )
        await service.handle(self.store.get_task(task_id))
        updated = self.store.get_task(task_id)
        self.assertEqual(updated["status"], "failed")
        self.assertIn("没有链接", updated["error"])

    async def test_offline_default_directory(self):
        task_id = self.store.create_task(
            kind="offline",
            chat_id=5,
            payload=json.dumps(
                {
                    "urls": ["https://example.com/f"],
                    "date": "2026-01-31T17:30:00+00:00",
                }
            ),
        )
        p115 = FakeP115()
        service = OfflineService(self.settings, self.store, p115, self.notifier, None)
        await service.handle(self.store.get_task(task_id))
        self.assertEqual(
            p115.calls[0][1], self.settings.p115_offline_dir + "/2026/02"
        )


if __name__ == "__main__":
    unittest.main()
