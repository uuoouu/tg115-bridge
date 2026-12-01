"""Tests for the SQLite store."""

from __future__ import annotations

import sqlite3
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

    def test_record_download_counts_once_and_survives_clearing(self):
        task = self._task()
        self.assertTrue(self.store.record_download(task["id"], 1000, "2026-12-01"))
        self.assertFalse(self.store.record_download(task["id"], 1000, "2026-12-01"))
        stats = self.store.stats("2026-12-01")
        self.assertEqual(stats["today"], {"files": 1, "bytes": 1000, "offline": 0})
        self.assertEqual(stats["total"], {"files": 1, "bytes": 1000, "offline": 0})
        self.store.delete_tasks(None)
        self.assertEqual(
            self.store.stats("2026-12-01")["total"],
            {"files": 1, "bytes": 1000, "offline": 0},
        )

    def test_record_offline_counts_links_once(self):
        task = self._task(kind="offline")
        self.assertTrue(self.store.record_offline(task["id"], 3, "2026-12-01"))
        self.assertFalse(self.store.record_offline(task["id"], 3, "2026-12-01"))
        stats = self.store.stats("2026-12-02")
        self.assertEqual(stats["today"], {"files": 0, "bytes": 0, "offline": 0})
        self.assertEqual(stats["total"]["offline"], 3)
        self.assertEqual(len(stats["recent"]), 7)
        self.assertEqual(stats["recent"][0]["day"], "2026-11-26")
        self.assertEqual(stats["recent"][-1]["day"], "2026-12-02")
        by_day = {row["day"]: row for row in stats["recent"]}
        self.assertEqual(by_day["2026-12-01"]["offline"], 3)
        self.assertEqual(by_day["2026-12-02"]["offline"], 0)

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

    def test_delete_task(self):
        task = self._task()
        self.assertTrue(self.store.delete_task(task["id"]))
        self.assertIsNone(self.store.get_task(task["id"]))
        self.assertFalse(self.store.delete_task(task["id"]))

    def test_pause_unfinished_only_touches_queued_and_downloading(self):
        queued = self._task(status="queued")
        downloading = self._task(status="downloading")
        uploading = self._task(status="uploading")
        done = self._task(status="done")
        self.assertEqual(self.store.pause_unfinished(), 2)
        self.assertEqual(self.store.get_task(queued["id"])["status"], "paused")
        self.assertEqual(self.store.get_task(downloading["id"])["status"], "paused")
        self.assertEqual(self.store.get_task(uploading["id"])["status"], "uploading")
        self.assertEqual(self.store.get_task(done["id"])["status"], "done")

    def test_delete_tasks_by_status_and_all(self):
        self._task(status="failed")
        self._task(status="failed")
        self._task(status="done")
        self.assertEqual(self.store.delete_tasks(("failed",)), 2)
        self.assertEqual(self.store.counts_by_status().get("failed", 0), 0)
        self.assertEqual(self.store.delete_tasks(), 1)
        self.assertEqual(self.store.list_tasks(limit=10), [])

    def test_remote_id_defaults_and_updates(self):
        task = self._task()
        self.assertEqual(task["remote_id"], "")
        self.store.update_task(task["id"], remote_id="12345")
        self.assertEqual(self.store.get_task(task["id"])["remote_id"], "12345")


class MigrationTest(unittest.TestCase):
    """Databases created before the remote_id column keep working."""

    def test_adds_remote_id_column(self):
        tmp = TempDir()
        try:
            path = Path(tmp.name) / "old.sqlite3"
            conn = sqlite3.connect(path)
            conn.execute(
                """
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    bot TEXT NOT NULL DEFAULT 'ingest',
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER,
                    message_id INTEGER,
                    status_message_id INTEGER,
                    status TEXT NOT NULL,
                    filename TEXT NOT NULL DEFAULT '',
                    local_path TEXT NOT NULL DEFAULT '',
                    remote_dir TEXT NOT NULL DEFAULT '',
                    remote_path TEXT NOT NULL DEFAULT '',
                    size INTEGER NOT NULL DEFAULT 0,
                    expected_size INTEGER,
                    payload TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO tasks (kind, chat_id, status, created_at, updated_at) "
                "VALUES ('upload', 1, 'done', 'now', 'now')"
            )
            conn.commit()
            conn.close()

            store = Store(path)
            try:
                task = store.list_tasks(limit=1)[0]
                self.assertEqual(task["remote_id"], "")
                store.update_task(task["id"], remote_id="99")
                self.assertEqual(store.get_task(task["id"])["remote_id"], "99")
            finally:
                store.close()
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
