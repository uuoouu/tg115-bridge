"""Tiny HTTP server: health endpoint plus the optional admin panel.

No third-party web framework is used; :class:`app.webadmin.AdminPanel` handles
everything below ``/admin`` and this module only owns the HTTP plumbing.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from http import HTTPStatus

MAX_BODY = 64 * 1024


class HealthServer:
    def __init__(
        self,
        port: int,
        bounds_provider: Callable[[], dict],
        logger: logging.Logger,
        admin=None,
    ) -> None:
        self.port = port
        self.bounds_provider = bounds_provider
        self.logger = logger
        self.admin = admin
        self._server: asyncio.AbstractServer | None = None
        self.bound_port = port

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle, host="0.0.0.0", port=self.port
        )
        if self._server.sockets:
            self.bound_port = int(self._server.sockets[0].getsockname()[1])
        self.logger.info("health endpoint listening on :%s", self.bound_port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5)
            if not request_line:
                return
            try:
                method, target, _version = request_line.decode("latin-1").split(" ", 2)
            except ValueError:
                await self._send(writer, 400, {}, b"bad request")
                return

            headers: dict[str, str] = {}
            content_length = 0
            for _ in range(100):
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if line in (b"\r\n", b"\n", b""):
                    break
                name, sep, value = line.decode("latin-1").partition(":")
                if not sep:
                    continue
                key = name.strip().lower()
                headers[key] = value.strip()
                if key == "content-length":
                    try:
                        content_length = max(0, int(value.strip()))
                    except ValueError:
                        content_length = 0

            if content_length > MAX_BODY:
                await self._send(writer, 413, {}, b"request too large")
                return
            body = b""
            if content_length:
                body = await asyncio.wait_for(
                    reader.readexactly(content_length), timeout=10
                )

            path = target.split("?", 1)[0]
            if path in ("/", "/health", "/healthz"):
                await self._health(writer)
                return
            if self.admin is None:
                await self._send_json(writer, 404, {"error": "not found"})
                return

            status, response_headers, response_body = await self.admin.handle(
                method, target, headers, body
            )
            await self._send(writer, int(status), response_headers, response_body)
        except asyncio.TimeoutError:
            pass
        except Exception:  # pragma: no cover - client hung up
            self.logger.debug("http request failed", exc_info=True)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _health(self, writer: asyncio.StreamWriter) -> None:
        try:
            pending_counts = self.bounds_provider()
        except Exception as exc:  # pragma: no cover - defensive
            pending_counts = {"error": str(exc)}
        pending = sum(v for v in pending_counts.values() if isinstance(v, int))
        payload = {"ok": pending == 0, "pending": pending_counts}
        await self._send_json(writer, 200, payload)

    async def _send_json(self, writer: asyncio.StreamWriter, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        await self._send(writer, status, headers, body)

    async def _send(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        try:
            phrase = HTTPStatus(int(status)).phrase
        except ValueError:
            phrase = "Unknown"
        merged = {key: value for key, value in headers.items() if key.lower() != "content-length"}
        merged["Content-Length"] = str(len(body))
        merged.setdefault("Cache-Control", "no-store")
        merged.setdefault("Connection", "close")
        head = f"HTTP/1.1 {int(status)} {phrase}\r\n" + "".join(
            f"{key}: {value}\r\n" for key, value in merged.items()
        )
        writer.write(head.encode("latin-1") + b"\r\n" + body)
        await writer.drain()
