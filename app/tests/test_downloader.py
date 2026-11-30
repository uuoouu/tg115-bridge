"""Tests for Telegram media download workers."""

from __future__ import annotations

import asyncio
import logging
import unittest
from pathlib import Path

from app.core.downloader import DownloadJob, MediaDownloader
from app.db import Store

from .support import TempDir


class FakeMessage:
    def __init__(self, content: bytes, *, fail: bool = False):
        self.content = content
        self.fail = fail

    async def download_media(self, file=None, progress_callback=None):
        if self.fail:
            raise RuntimeError("download interrupted")
        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.content)
        if progress_callback:
            progress_callback(1, len(self.content))
            progress_callback(len(self.content), len(self.content))
        return str(path)


class SlowMessage:
    def __init__(self):
        self.started = asyncio.Event()

    async def download_media(self, file=None, progress_callback=None):
        Path(file).parent.mkdir(parents=True, exist_ok=True)
        Path(file).write_bytes(b"partial")
        self.started.set()
        await asyncio.Event().wait()


class DownloaderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.root = Path(self._tmp.name)
        self.store = Store(self.root / "tasks.sqlite3")
        self.downloaded: list[int] = []
        self.progress: list[tuple[int, int, int]] = []
        self.failures: list[tuple[dict, BaseException]] = []
        self.downloader: MediaDownloader | None = None

    async def asyncTearDown(self):
        if self.downloader is not None:
            await self.downloader.stop()
        self.store.close()
        self._tmp.cleanup()

    def _task(self):
        return self.store.create_task(
            kind="upload", chat_id=1, filename="a.mp4", message_id=9
        )

    def _make(self):
        async def on_progress(task_id, current, total):
            self.progress.append((task_id, current, total))

        async def on_downloaded(task_id):
            self.downloaded.append(task_id)

        async def on_failure(task, exc):
            self.failures.append((task, exc))

        self.downloader = MediaDownloader(
            self.store,
            workers=1,
            logger=logging.getLogger("test"),
            on_progress=on_progress,
            on_downloaded=on_downloaded,
            on_failure=on_failure,
        )
        self.downloader.start()
        return self.downloader

    async def _wait_for(self, condition, timeout=3.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() > deadline:
                self.fail("condition was not met in time")
            await asyncio.sleep(0.02)

    async def test_successful_download(self):
        task_id = self._task()
        downloader = self._make()
        dest = self.root / "dl" / "a.mp4"
        await downloader.submit(DownloadJob(task_id, FakeMessage(b"hello"), dest))
        await self._wait_for(lambda: task_id in self.downloaded)

        task = self.store.get_task(task_id)
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["size"], 5)
        self.assertTrue(Path(task["local_path"]).is_file())
        self.assertTrue(task["downloaded_at"])
        self.assertEqual(task["downloaded_bytes"], 5)
        self.assertEqual(self.store.stats("2000-01-01")["total"]["files"], 1)
        self.assertEqual(self.store.stats("2000-01-01")["total"]["bytes"], 5)
        self.assertEqual(self.failures, [])

    async def test_existing_destination_gets_unique_name(self):
        task_id = self._task()
        dest = self.root / "dl" / "a.mp4"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"old")
        downloader = self._make()
        await downloader.submit(DownloadJob(task_id, FakeMessage(b"new"), dest))
        await self._wait_for(lambda: task_id in self.downloaded)

        task = self.store.get_task(task_id)
        self.assertEqual(Path(task["local_path"]).name, "a (1).mp4")
        self.assertEqual(dest.read_bytes(), b"old")

    async def test_failed_download_marks_task_failed(self):
        task_id = self._task()
        downloader = self._make()
        await downloader.submit(
            DownloadJob(task_id, FakeMessage(b"", fail=True), self.root / "x.mp4")
        )
        await self._wait_for(lambda: bool(self.failures))

        task = self.store.get_task(task_id)
        self.assertEqual(task["status"], "failed")
        self.assertIn("下载失败", task["error"])
        self.assertFalse((self.root / "x.mp4").exists())

    async def test_pause_cancels_download_and_removes_partial(self):
        task_id = self._task()
        downloader = self._make()
        message = SlowMessage()
        dest = self.root / "dl" / "paused.mp4"
        await downloader.submit(DownloadJob(task_id, message, dest))
        await asyncio.wait_for(message.started.wait(), timeout=3)
        self.assertEqual(self.store.get_task(task_id)["status"], "downloading")

        self.store.update_task(task_id, status="paused")
        self.assertTrue(downloader.cancel(task_id))
        await self._wait_for(lambda: not downloader.is_active(task_id))

        task = self.store.get_task(task_id)
        self.assertEqual(task["status"], "paused")
        self.assertEqual(task["local_path"], "")
        self.assertFalse(dest.exists())
        self.assertEqual(self.failures, [])


if __name__ == "__main__":
    unittest.main()
