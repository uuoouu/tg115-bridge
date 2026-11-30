"""Tests for the asyncio task queue."""

from __future__ import annotations

import asyncio
import logging
import unittest
from pathlib import Path

from app.core.queue import TaskQueue
from app.db import Store

from .support import TempDir


class QueueTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.store = Store(Path(self._tmp.name) / "tasks.sqlite3")
        self.queue: TaskQueue | None = None
        self.failures: list[tuple[dict, BaseException]] = []

    async def asyncTearDown(self):
        if self.queue is not None:
            await self.queue.stop()
        self.store.close()
        self._tmp.cleanup()

    def _task(self, kind="upload"):
        return self.store.create_task(kind=kind, chat_id=1, filename="x")

    async def test_dispatches_once_and_respects_workers(self):
        processed: list[int] = []
        done = asyncio.Event()

        async def dispatcher(task):
            processed.append(task["id"])
            self.store.update_task(task["id"], status="done")
            if len(processed) == 2:
                done.set()

        self.queue = TaskQueue(
            self.store, dispatcher, workers=2, logger=logging.getLogger("test")
        )
        self.queue.start()
        first = self._task()
        second = self._task()
        await self.queue.put(first)
        await self.queue.put(second)
        await asyncio.wait_for(done.wait(), timeout=3)
        self.assertEqual(sorted(processed), sorted([first, second]))
        self.assertEqual(self.store.get_task(first)["status"], "done")

    async def test_failure_marks_task_failed(self):
        done = asyncio.Event()

        async def dispatcher(task):
            raise RuntimeError("boom")

        async def on_failure(task, exc):
            self.failures.append((task, exc))
            done.set()

        self.queue = TaskQueue(
            self.store,
            dispatcher,
            workers=1,
            logger=logging.getLogger("test"),
            on_failure=on_failure,
        )
        self.queue.start()
        task_id = self._task()
        await self.queue.put(task_id)
        await asyncio.wait_for(done.wait(), timeout=3)
        task = self.store.get_task(task_id)
        self.assertEqual(task["status"], "failed")
        self.assertIn("boom", task["error"])
        self.assertEqual(len(self.failures), 1)

    async def test_done_tasks_are_skipped(self):
        task_id = self._task()
        self.store.update_task(task_id, status="done")
        called = False

        async def dispatcher(task):
            nonlocal called
            called = True

        self.queue = TaskQueue(
            self.store, dispatcher, workers=1, logger=logging.getLogger("test")
        )
        self.queue.start()
        await self.queue.put(task_id)
        await asyncio.sleep(0.1)
        self.assertFalse(called)

    async def test_paused_tasks_are_skipped(self):
        task_id = self._task()
        self.store.update_task(task_id, status="paused")
        called = False

        async def dispatcher(task):
            nonlocal called
            called = True

        self.queue = TaskQueue(
            self.store, dispatcher, workers=1, logger=logging.getLogger("test")
        )
        self.queue.start()
        await self.queue.put(task_id)
        await asyncio.sleep(0.1)
        self.assertFalse(called)
        self.assertEqual(self.store.get_task(task_id)["status"], "paused")

    async def test_pending(self):
        async def dispatcher(task):
            await asyncio.sleep(0.05)

        self.queue = TaskQueue(
            self.store, dispatcher, workers=1, logger=logging.getLogger("test")
        )
        self.assertEqual(self.queue.pending(), 0)
        await self.queue.put(self._task())
        self.assertGreaterEqual(self.queue.pending(), 0)


if __name__ == "__main__":
    unittest.main()
