"""Tiny HTTP health endpoint (no third-party web framework)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable


class HealthServer:
    def __init__(
        self,
        port: int,
        bounds_provider: Callable[[], dict],
        logger: logging.Logger,
    ) -> None:
        self.port = port
        self.bounds_provider = bounds_provider
        self.logger = logger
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
            # Drain headers so the client can receive the response before close.
            for _ in range(50):
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if line in (b"\r\n", b"\n", b""):
                    break
            parts = request_line.decode("latin-1").split()
            path = parts[1] if len(parts) > 1 else "/"
            if path not in ("/", "/health", "/healthz"):
                body = json.dumps({"error": "not found"}).encode()
                status = "404 Not Found"
            else:
                try:
                    pending_counts = self.bounds_provider()
                except Exception as exc:  # pragma: no cover - defensive
                    pending_counts = {"error": str(exc)}
                pending = sum(v for v in pending_counts.values() if isinstance(v, int))
                body = json.dumps(
                    {"ok": pending == 0, "pending": pending_counts},
                    ensure_ascii=False,
                ).encode()
                status = "200 OK"
            writer.write(
                f"HTTP/1.1 {status}\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Cache-Control: no-store\r\n"
                "Connection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except Exception:  # pragma: no cover - client hung up
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
