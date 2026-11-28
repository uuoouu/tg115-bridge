"""Tests for the SQLite store."""

from __future__ import annotations

import unittest
from pathlib import Path

from app.db import Store

from .support import TempDir


class StoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.store = Store(Path(self._tmp.name) / "tasks.sqlite3")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _task(self, **kwargs):
        params = dict(kind="upload", chat_id=1, user_id=2, filename="a.mp4")
        params.update(kwargs)
        task_id = self.store.create_task(**params)
        return self.store.get_task(task_id)

    def test_create_and_update(self):
        task = self._task(remote_dir="/Telegram")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["bot"], "ingest")
        self.assertIsNotNone(task["created_at"])
        self.store.update_task(task["id"], status="done", size=10)
        updated = self.store.get_task(task["id"])
        self.assertEqual(updated["status"], "done")
        self.assertEqual(updated["size"], 10)
        self.assertIsNotNone(updated["finished_at"])

    def test_update_rejects_unknown_fields(self):
        task = self._task()
        with self.assertRaises(ValueError):
            self.store.update_task(task["id"], nope=1)
        with self.assertRaises(ValueError):
            self.store.update_task(task["id"], created_at="x")

    def test_list_and_counts(self):
        self._task(chat_id=1)
        self._task(chat_id=2)
        done = self._task(chat_id=1)
        self.store.update_task(done["id"], status="done")

        listed = self.store.list_tasks(chat_id=1)
        self.assertEqual(len(listed), 2)
        self.assertEqual(self.store.list_tasks(chat_id=1, statuses=("done",))[0]["id"], done["id"])
        counts = self.store.counts_by_status()
        self.assertEqual(counts["queued"], 2)
        self.assertEqual(counts["done"], 1)

    def test_fail_unfinished(self):
        task = self._task()
        self._task(status="done")
        self.assertEqual(self.store.fail_unfinished("restart"), 1)
        self.assertEqual(self.store.get_task(task["id"])["status"], "failed")
        self.assertEqual(self.store.get_task(task["id"])["error"], "restart")

    def test_settings(self):
        self.assertEqual(self.store.get_dir(5, "ingest", "/default"), "/default")
        self.store.set_setting(5, "ingest", "remote_dir", "/a")
        self.assertEqual(self.store.get_dir(5, "ingest", "/default"), "/a")
        self.assertEqual(self.store.get_dir(5, "offline", "/default"), "/default")
        self.store.set_setting(5, "ingest", "remote_dir", "/b")
        self.assertEqual(self.store.get_setting(5, "ingest", "remote_dir"), "/b")

    def test_unfinished_tasks(self):
        queued = self._task()
        self._task(status="failed")
        unfinished = self.store.unfinished_tasks()
        self.assertEqual([item["id"] for item in unfinished], [queued["id"]])


if __name__ == "__main__":
    unittest.main()
