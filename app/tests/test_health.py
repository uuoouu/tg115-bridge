"""Tests for the HTTP health endpoint."""

from __future__ import annotations

import asyncio
import json
import logging
import unittest

from app.health import HealthServer


class HealthTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pending = {"downloads": 1, "uploads": 0}
        self.server = HealthServer(
            0, lambda: dict(self.pending), logging.getLogger("test")
        )
        await self.server.start()

    async def asyncTearDown(self):
        await self.server.stop()

    async def _get(self, path="/health"):
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", self.server.bound_port
        )
        writer.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=3)
        writer.close()
        await writer.wait_closed()
        head, _, body = raw.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].decode()
        return status, json.loads(body.decode())

    async def test_reports_pending(self):
        status, payload = await self._get()
        self.assertIn("200", status)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["pending"], {"downloads": 1, "uploads": 0})

    async def test_reports_idle(self):
        self.pending = {"downloads": 0, "uploads": 0}
        status, payload = await self._get("/healthz")
        self.assertIn("200", status)
        self.assertTrue(payload["ok"])

    async def test_unknown_path(self):
        status, payload = await self._get("/nope")
        self.assertIn("404", status)
        self.assertIn("error", payload)


class AdminDelegationTest(unittest.IsolatedAsyncioTestCase):
    class FakeAdmin:
        enabled = True

        async def handle(self, method, target, headers, body):
            self.last = (method, target, bool(body))
            return 200, {"Content-Type": "text/html; charset=utf-8"}, b"<h1>panel</h1>"

    async def asyncSetUp(self):
        self.admin = self.FakeAdmin()
        self.server = HealthServer(
            0,
            lambda: {"downloads": 0, "uploads": 0},
            logging.getLogger("test"),
            admin=self.admin,
        )
        await self.server.start()

    async def asyncTearDown(self):
        await self.server.stop()

    async def _raw(self, request: bytes) -> tuple[str, bytes]:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", self.server.bound_port
        )
        writer.write(request)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=3)
        writer.close()
        await writer.wait_closed()
        head, _, body = raw.partition(b"\r\n\r\n")
        return head.split(b"\r\n", 1)[0].decode(), body

    async def test_admin_page_is_delegated(self):
        status, body = await self._raw(
            b"GET /admin HTTP/1.1\r\nHost: localhost\r\n\r\n"
        )
        self.assertIn("200", status)
        self.assertEqual(body, b"<h1>panel</h1>")
        self.assertEqual(self.admin.last, ("GET", "/admin", False))

    async def test_login_body_is_forwarded(self):
        status, _ = await self._raw(
            b"POST /admin/login HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Type: application/x-www-form-urlencoded\r\n"
            b"Content-Length: 8\r\n\r\npassword=1"
        )
        self.assertIn("200", status)
        self.assertEqual(self.admin.last, ("POST", "/admin/login", True))

    async def test_health_still_wins(self):
        status, payload = await self._raw(
            b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n"
        )
        self.assertIn("200", status)
        self.assertTrue(json.loads(payload.decode())["ok"])
        self.assertFalse(hasattr(self.admin, "last"))


if __name__ == "__main__":
    unittest.main()
