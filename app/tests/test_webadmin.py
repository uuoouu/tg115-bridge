"""Tests for the web admin panel."""

from __future__ import annotations

import json
import logging
import os
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from .support import TempDir
from app.config import load_settings
from app.db import Store
from app.webadmin import AdminPanel

BASE_ENV = {
    "TG_API_ID": "123456",
    "TG_API_HASH": "0123456789abcdef0123456789abcdef",
    "TG_BOT_INGEST_TOKEN": "111:ingest-token",
    "TG_BOT_OFFLINE_TOKEN": "222:offline-token",
}


class FakeP115:
    def __init__(self):
        self.listed: list[str] = []
        self.deleted: list[list[int]] = []
        self.exists_result = True
        self.checked: list[tuple[str, str]] = []
        self.items_override = None

    async def list_dir(self, path: str):
        self.listed.append(path)
        items = self.items_override
        if items is None:
            items = [
                {"id": 2, "name": "子目录", "is_dir": True, "size": 0},
                {"id": 1, "name": "a.mkv", "is_dir": False, "size": 1024},
            ]
        return {"path": path, "items": items}

    async def delete_fids(self, ids):
        self.deleted.append([int(value) for value in ids])
        return {"state": True}

    async def file_exists(self, remote_id, remote_dir):
        self.checked.append((str(remote_id), remote_dir))
        return self.exists_result


class AdminTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = TempDir()
        self.base = Path(self._tmp.name)
        self.settings = load_settings(
            {
                **BASE_ENV,
                "ADMIN_PASSWORD": "s3cret",
                "STATE_DIR": str(self.base / "state"),
                "DOWNLOAD_DIR": str(self.base / "downloads"),
            }
        )
        (self.base / "downloads").mkdir(parents=True, exist_ok=True)
        self.store = Store(self.base / "tasks.sqlite3")
        self.p115 = FakeP115()
        self.panel = AdminPanel(
            self.settings, self.store, self.p115, logging.getLogger("test")
        )
        self.cookie = ""

    async def asyncTearDown(self):
        self.store.close()
        self._tmp.cleanup()

    async def call(self, method, target, headers=None, body=b""):
        status, response_headers, payload = await self.panel.handle(
            method, target, headers or {}, body
        )
        return int(status), response_headers, payload

    async def login(self):
        status, headers, _ = await self.call(
            "POST",
            "/admin/login",
            {"content-type": "application/x-www-form-urlencoded"},
            b"password=s3cret",
        )
        self.assertEqual(status, 303)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]

    def auth_headers(self):
        return {"cookie": self.cookie, "x-requested-with": "tg115-admin"}

    async def test_disabled_without_password(self):
        panel = AdminPanel(
            replace(self.settings, admin_password=""),
            self.store,
            self.p115,
            logging.getLogger("test"),
        )
        status, _, body = await panel.handle("GET", "/admin", {}, b"")
        self.assertEqual(status, 503)
        self.assertIn("未启用", body.decode("utf-8"))

    async def test_login_rejects_wrong_password(self):
        status, headers, _ = await self.call(
            "POST",
            "/admin/login",
            {"content-type": "application/x-www-form-urlencoded"},
            b"password=nope",
        )
        self.assertEqual(status, 401)
        self.assertNotIn("Set-Cookie", headers)

    async def test_login_and_session(self):
        await self.login()
        status, _, body = await self.call("GET", "/admin", {"cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIn("最近任务", body.decode("utf-8"))
        self.assertIn("数据统计", body.decode("utf-8"))
        status, _, body = await self.call(
            "GET", "/admin/api/tasks", {"cookie": self.cookie}
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

    async def test_stats_endpoint(self):
        await self.login()
        from datetime import datetime

        today = datetime.now(self.settings.tz).strftime("%Y-%m-%d")
        task = self.store.create_task(kind="upload", chat_id=1, filename="a.mp4")
        self.store.record_download(task, 2048, today)
        status, _, body = await self.call(
            "GET", "/admin/api/stats", {"cookie": self.cookie}
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertIn("today", data)
        self.assertIn("total", data)
        self.assertGreaterEqual(data["total"]["files"], 1)
        self.assertEqual(len(data["recent"]), 7)
        days = {row["day"]: row for row in data["recent"]}
        self.assertIn(today, days)
        self.assertEqual(days[today]["files"], 1)

    async def test_version_endpoint(self):
        await self.login()
        with patch.dict(
            os.environ, {"APP_VERSION": "c92f3f5deadbeef", "APP_BUILD": "42"}
        ):
            status, _, body = await self.call(
                "GET", "/admin/api/version", {"cookie": self.cookie}
            )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["short"], "c92f3f5")
        self.assertEqual(data["build"], "42")

    async def test_api_requires_login(self):
        status, _, body = await self.call("GET", "/admin/api/tasks", {})
        self.assertEqual(status, 401)
        self.assertFalse(json.loads(body)["ok"])

    async def test_tasks_include_local_state(self):
        local = self.base / "downloads" / "a.mkv"
        local.write_bytes(b"hello")
        task_id = self.store.create_task(
            kind="upload",
            chat_id=1,
            status="done",
            filename="a.mkv",
            local_path=str(local),
            size=5,
        )
        await self.login()
        status, _, body = await self.call(
            "GET", "/admin/api/tasks", {"cookie": self.cookie}
        )
        self.assertEqual(status, 200)
        task = json.loads(body)["tasks"][0]
        self.assertEqual(task["id"], task_id)
        self.assertTrue(task["local_exists"])
        self.assertEqual(task["local_size"], 5)

    async def test_delete_local_task(self):
        local = self.base / "downloads" / "a.mkv"
        local.write_bytes(b"hello")
        task_id = self.store.create_task(
            kind="upload", chat_id=1, status="done", local_path=str(local)
        )
        await self.login()
        status, _, body = await self.call(
            "POST", f"/admin/api/tasks/{task_id}/delete-local", self.auth_headers()
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["removed"])
        self.assertFalse(local.exists())
        self.assertIsNone(self.store.get_task(task_id))

    async def test_delete_local_refuses_outside_download_dir(self):
        outside = self.base / "outside.bin"
        outside.write_bytes(b"keep")
        task_id = self.store.create_task(
            kind="upload", chat_id=1, status="done", local_path=str(outside)
        )
        await self.login()
        status, _, body = await self.call(
            "POST", f"/admin/api/tasks/{task_id}/delete-local", self.auth_headers()
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["removed"])
        self.assertTrue(outside.exists())
        self.assertIsNone(self.store.get_task(task_id))

    async def test_delete_remote_uses_recorded_id(self):
        task_id = self.store.create_task(
            kind="upload", chat_id=1, status="done", remote_id="77"
        )
        await self.login()
        status, _, body = await self.call(
            "POST", f"/admin/api/tasks/{task_id}/delete-remote", self.auth_headers()
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.p115.deleted, [[77]])
        self.assertEqual(self.store.get_task(task_id)["remote_id"], "")

    async def test_delete_remote_without_id(self):
        task_id = self.store.create_task(kind="upload", chat_id=1, status="done")
        await self.login()
        status, _, body = await self.call(
            "POST", f"/admin/api/tasks/{task_id}/delete-remote", self.auth_headers()
        )
        self.assertEqual(status, 400)
        self.assertIn("没有记录", json.loads(body)["error"])

    async def test_browse_and_delete_fs(self):
        await self.login()
        status, _, body = await self.call(
            "GET", "/admin/api/fs?path=/Telegram", {"cookie": self.cookie}
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["path"], "/Telegram")
        self.assertEqual([item["name"] for item in payload["items"]], ["子目录", "a.mkv"])

        status, _, body = await self.call(
            "POST",
            "/admin/api/fs/delete",
            {**self.auth_headers(), "content-type": "application/json"},
            json.dumps({"ids": [1, 2]}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.p115.deleted, [[1, 2]])

    async def test_mutation_requires_csrf_header(self):
        task_id = self.store.create_task(kind="upload", chat_id=1, status="done")
        await self.login()
        status, _, body = await self.call(
            "POST", f"/admin/api/tasks/{task_id}/delete-local", {"cookie": self.cookie}
        )
        self.assertEqual(status, 403)
        self.assertIsNotNone(self.store.get_task(task_id))


class FakeQueue:
    def __init__(self):
        self.ids: list[int] = []

    async def put(self, task_id: int) -> None:
        self.ids.append(task_id)


class FakeDownloader:
    def __init__(self):
        self.cancelled: list[int] = []
        self.active = [7]

    def cancel(self, task_id: int) -> bool:
        self.cancelled.append(task_id)
        return True

    def is_active(self, task_id: int) -> bool:
        return False

    def active_ids(self) -> list[int]:
        return list(self.active)


class AdminTaskActionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = TempDir()
        self.base = Path(self._tmp.name)
        self.settings = load_settings(
            {
                **BASE_ENV,
                "ADMIN_PASSWORD": "s3cret",
                "STATE_DIR": str(self.base / "state"),
                "DOWNLOAD_DIR": str(self.base / "downloads"),
            }
        )
        self.downloads = self.base / "downloads"
        self.downloads.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.base / "tasks.sqlite3")
        self.queue = FakeQueue()
        self.downloader = FakeDownloader()
        self.resumed: list[dict] = []

        async def resume_media(task):
            self.resumed.append(task)
            self.store.update_task(task["id"], status="queued")

        self.pause_calls = 0
        self.resume_calls = 0

        async def pause_all():
            self.pause_calls += 1
            return {"paused": 2, "cancelled": 1}

        async def resume_all():
            self.resume_calls += 1
            return {"requeued": 1, "restarted": 0, "failed": 0}

        self.panel = AdminPanel(
            self.settings,
            self.store,
            FakeP115(),
            logging.getLogger("test"),
            downloader=self.downloader,
            queue=self.queue,
            resume_media=resume_media,
            pause_all=pause_all,
            resume_all=resume_all,
        )
        self.cookie = ""

    async def asyncTearDown(self):
        self.store.close()
        self._tmp.cleanup()

    async def login(self):
        status, headers, _ = await self.panel.handle(
            "POST",
            "/admin/login",
            {"content-type": "application/x-www-form-urlencoded"},
            b"password=s3cret",
        )
        self.assertEqual(status, 303)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]

    async def post(self, target):
        status, _, body = await self.panel.handle(
            "POST",
            target,
            {"cookie": self.cookie, "x-requested-with": "tg115-admin"},
            b"",
        )
        return int(status), json.loads(body) if body else {}

    def make_local(self, name: str) -> Path:
        path = self.downloads / name
        path.write_bytes(b"payload")
        return path

    async def test_manual_upload_queues_local_file(self):
        path = self.make_local("movie.mkv")
        task_id = self.store.create_task(
            kind="upload",
            chat_id=1,
            status="failed",
            local_path=str(path),
            filename="movie.mkv",
        )
        await self.login()
        status, payload = await self.post(f"/admin/api/tasks/{task_id}/upload")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(self.store.get_task(task_id)["status"], "queued")
        self.assertEqual(self.queue.ids, [task_id])

    async def test_manual_upload_requires_local_file(self):
        task_id = self.store.create_task(
            kind="upload", chat_id=1, status="failed", local_path="", filename="gone.mkv"
        )
        await self.login()
        status, _ = await self.post(f"/admin/api/tasks/{task_id}/upload")
        self.assertEqual(status, 400)

    async def test_pause_queued_task(self):
        task_id = self.store.create_task(kind="upload", chat_id=1, status="queued")
        await self.login()
        status, _ = await self.post(f"/admin/api/tasks/{task_id}/pause")
        self.assertEqual(status, 200)
        self.assertEqual(self.store.get_task(task_id)["status"], "paused")

    async def test_pause_downloading_cancels_download(self):
        task_id = self.store.create_task(kind="upload", chat_id=1, status="downloading")
        await self.login()
        status, _ = await self.post(f"/admin/api/tasks/{task_id}/pause")
        self.assertEqual(status, 200)
        self.assertEqual(self.downloader.cancelled, [task_id])

    async def test_resume_with_local_file_requeues_upload(self):
        path = self.make_local("movie.mkv")
        task_id = self.store.create_task(
            kind="upload",
            chat_id=1,
            status="paused",
            local_path=str(path),
            filename="movie.mkv",
        )
        await self.login()
        status, _ = await self.post(f"/admin/api/tasks/{task_id}/resume")
        self.assertEqual(status, 200)
        self.assertEqual(self.store.get_task(task_id)["status"], "queued")
        self.assertEqual(self.queue.ids, [task_id])
        self.assertEqual(self.resumed, [])

    async def test_resume_without_local_file_calls_resume_media(self):
        task_id = self.store.create_task(
            kind="upload", chat_id=1, status="paused", local_path="", filename="movie.mkv"
        )
        await self.login()
        status, _ = await self.post(f"/admin/api/tasks/{task_id}/resume")
        self.assertEqual(status, 200)
        self.assertEqual([task["id"] for task in self.resumed], [task_id])

    async def test_delete_task_removes_file_and_row(self):
        path = self.make_local("movie.mkv")
        task_id = self.store.create_task(
            kind="upload",
            chat_id=1,
            status="downloading",
            local_path=str(path),
            filename="movie.mkv",
        )
        await self.login()
        status, _ = await self.post(f"/admin/api/tasks/{task_id}/delete-task")
        self.assertEqual(status, 200)
        self.assertIsNone(self.store.get_task(task_id))
        self.assertFalse(path.exists())
        self.assertIn(task_id, self.downloader.cancelled)

    async def test_sync_remote_marks_missing_file(self):
        task_id = self.store.create_task(
            kind="upload",
            chat_id=1,
            status="done",
            remote_id="99",
            remote_dir="/Telegram/2026/11",
            filename="movie.mkv",
        )
        self.panel.p115.exists_result = False
        await self.login()
        status, data = await self.post(f"/admin/api/tasks/{task_id}/sync-remote")
        self.assertEqual(status, 200)
        self.assertEqual(data["remote_state"], "missing")
        self.assertIn("已被删除", data["message"])
        self.assertEqual(self.store.get_task(task_id)["remote_state"], "missing")
        self.assertEqual(self.panel.p115.checked, [("99", "/Telegram/2026/11")])

    async def test_sync_all_remote_counts_states(self):
        self.store.create_task(
            kind="upload", chat_id=1, status="done", remote_id="1", filename="a"
        )
        self.store.create_task(
            kind="upload", chat_id=1, status="done", remote_id="2", filename="b"
        )
        await self.login()
        status, data = await self.post("/admin/api/sync-remote")
        self.assertEqual(status, 200)
        self.assertEqual((data["present"], data["missing"], data["errors"]), (2, 0, 0))
        self.panel.p115.items_override = []
        status, data = await self.post("/admin/api/sync-remote")
        self.assertEqual((data["present"], data["missing"]), (0, 2))

    async def test_pause_all_and_resume_all(self):
        await self.login()
        status, data = await self.post("/admin/api/pause-all")
        self.assertEqual(status, 200)
        self.assertEqual((data["paused"], data["cancelled"]), (2, 1))
        self.assertEqual(self.pause_calls, 1)
        status, data = await self.post("/admin/api/resume-all")
        self.assertEqual(status, 200)
        self.assertEqual(data["requeued"], 1)
        self.assertEqual(self.resume_calls, 1)

    async def test_clear_failed_keeps_other_tasks(self):
        self.store.create_task(kind="upload", chat_id=1, status="failed")
        done_id = self.store.create_task(kind="upload", chat_id=1, status="done")
        await self.login()
        status, data = await self.post("/admin/api/tasks/clear-failed")
        self.assertEqual(status, 200)
        self.assertEqual(data["deleted"], 1)
        self.assertIsNotNone(self.store.get_task(done_id))

    async def test_clear_done_keeps_failed_tasks(self):
        failed_id = self.store.create_task(kind="upload", chat_id=1, status="failed")
        self.store.create_task(kind="upload", chat_id=1, status="done")
        self.store.create_task(kind="upload", chat_id=1, status="done")
        await self.login()
        status, data = await self.post("/admin/api/tasks/clear-done")
        self.assertEqual(status, 200)
        self.assertEqual(data["deleted"], 2)
        self.assertIsNotNone(self.store.get_task(failed_id))

    async def test_clear_all_cancels_downloads_and_removes_rows(self):
        self.store.create_task(kind="upload", chat_id=1, status="done")
        self.store.create_task(kind="offline", chat_id=1, status="paused")
        await self.login()
        status, data = await self.post("/admin/api/tasks/clear-all")
        self.assertEqual(status, 200)
        self.assertEqual(data["deleted"], 2)
        self.assertEqual(self.store.list_tasks(limit=10), [])
        self.assertIn(7, self.downloader.cancelled)

    async def test_panel_has_scroll_container_and_global_buttons(self):
        await self.login()
        status, _, body = await self.panel.handle(
            "GET", "/admin", {"cookie": self.cookie}, b""
        )
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertIn("tablewrap", text)
        self.assertIn("暂停全部", text)
        self.assertIn("清空全部", text)


if __name__ == "__main__":
    unittest.main()
