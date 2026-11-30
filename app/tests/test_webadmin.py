"""Tests for the web admin panel."""

from __future__ import annotations

import json
import logging
import unittest
from dataclasses import replace
from pathlib import Path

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

    async def list_dir(self, path: str):
        self.listed.append(path)
        return {
            "path": path,
            "items": [
                {"id": 2, "name": "子目录", "is_dir": True, "size": 0},
                {"id": 1, "name": "a.mkv", "is_dir": False, "size": 1024},
            ],
        }

    async def delete_fids(self, ids):
        self.deleted.append([int(value) for value in ids])
        return {"state": True}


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
        status, _, body = await self.call(
            "GET", "/admin/api/tasks", {"cookie": self.cookie}
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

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


if __name__ == "__main__":
    unittest.main()
