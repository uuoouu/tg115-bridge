"""Download Telegram media into the local staging directory.

Downloads run in background asyncio tasks, independent of the upload queue, so a
slow download never blocks commands or other uploads.  Each job can be
cancelled (pause) from the web admin; partial files are removed and the task
keeps the ``paused`` status set by the caller.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..db import Store
from ..paths import unique_path


@dataclass
class DownloadJob:
    task_id: int
    message: Any  # telethon.tl.custom.message.Message
    dest: Path


ProgressCallback = Callable[[int, int], Awaitable[None]]
DownloadedCallback = Callable[[int], Awaitable[None]]
FailureCallback = Callable[[dict, BaseException], Awaitable[None]]


class MediaDownloader:
    def __init__(
        self,
        store: Store,
        *,
        workers: int,
        logger: logging.Logger,
        on_progress: ProgressCallback,
        on_downloaded: DownloadedCallback,
        on_failure: FailureCallback,
        tz: Any = timezone.utc,
    ) -> None:
        self.store = store
        self.tz = tz
        self.workers = max(1, workers)
        self.logger = logger
        self.on_progress = on_progress
        self.on_downloaded = on_downloaded
        self.on_failure = on_failure
        self._queue: asyncio.Queue[DownloadJob | None] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._active: dict[int, asyncio.Task] = {}
        self._queued: set[int] = set()

    def start(self) -> None:
        for index in range(self.workers):
            self._tasks.append(
                asyncio.create_task(self._worker(index), name=f"download-worker-{index}")
            )

    async def submit(self, job: DownloadJob) -> None:
        if job.task_id in self._queued or job.task_id in self._active:
            return
        self._queued.add(job.task_id)
        await self._queue.put(job)

    def cancel(self, task_id: int) -> bool:
        """Cancel a running download; the caller owns the resulting status."""

        run = self._active.get(task_id)
        if run is None or run.done():
            return False
        run.cancel()
        return True

    def is_active(self, task_id: int) -> bool:
        run = self._active.get(task_id)
        return run is not None and not run.done()

    def active_ids(self) -> list[int]:
        return [tid for tid, run in self._active.items() if not run.done()]

    def pending(self) -> int:
        return self._queue.qsize()

    async def stop(self) -> None:
        for run in list(self._active.values()):
            run.cancel()
        for _ in self._tasks:
            await self._queue.put(None)
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._active.clear()
        self._queued.clear()

    async def _worker(self, index: int) -> None:
        while True:
            job = await self._queue.get()
            if job is None:
                self._queue.task_done()
                return
            self._queued.discard(job.task_id)
            task = self.store.get_task(job.task_id)
            if not task or task["status"] in {"done", "failed", "paused"}:
                self._queue.task_done()
                continue
            run = asyncio.create_task(self._run_job(job), name=f"download-{job.task_id}")
            self._active[job.task_id] = run
            try:
                await asyncio.wait({run})
            except asyncio.CancelledError:
                run.cancel()
                raise
            finally:
                self._active.pop(job.task_id, None)
                self._queue.task_done()

    async def _run_job(self, job: DownloadJob) -> None:
        task = self.store.get_task(job.task_id)
        if not task:
            return
        dest = job.dest
        completed = False
        try:
            dest = unique_path(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            self.store.update_task(
                job.task_id, local_path=str(dest), status="downloading"
            )
            self.logger.info("downloading message %s -> %s", task["message_id"], dest)

            loop = asyncio.get_running_loop()
            last_update = 0.0

            def progress(current: int, total: int) -> None:
                nonlocal last_update
                now = time.monotonic()
                if total and now - last_update >= 2.5:
                    last_update = now
                    loop.create_task(
                        self.on_progress(job.task_id, int(current), int(total))
                    )

            result = await job.message.download_media(
                file=str(dest), progress_callback=progress
            )
            if not result:
                raise RuntimeError("Telegram 没有返回下载结果（可能是文件已过期）")
            path = Path(result)
            if not path.is_file():
                raise RuntimeError(f"下载完成后找不到文件: {path}")
            size = path.stat().st_size
            if size <= 0:
                raise RuntimeError("下载得到的文件为空")
            completed = True
            self.store.update_task(
                job.task_id,
                local_path=str(path),
                size=size,
                status="queued",
                error=None,
            )
            try:
                day = datetime.now(self.tz).strftime("%Y-%m-%d")
                self.store.record_download(job.task_id, size, day)
            except Exception:  # noqa: BLE001 - stats must never break a download
                self.logger.exception("could not record download stats")
            await self.on_downloaded(job.task_id)
        except asyncio.CancelledError:
            current = self.store.get_task(job.task_id)
            if current and current["status"] == "paused":
                for candidate in {dest, Path(current["local_path"] or "")}:
                    try:
                        if candidate and candidate.is_file():
                            candidate.unlink()
                    except OSError:
                        self.logger.warning("could not remove partial file %s", candidate)
                self.store.update_task(job.task_id, local_path="", size=0)
            return
        except Exception as exc:
            self.logger.exception("download of task %s failed", job.task_id)
            if not completed and dest.exists():
                try:
                    dest.unlink()
                except OSError:
                    self.logger.warning("could not remove partial file %s", dest)
            task = self.store.get_task(job.task_id) or task
            try:
                self.store.update_task(
                    job.task_id, status="failed", error=f"下载失败: {exc}"
                )
            except Exception:
                self.logger.exception("could not mark task %s failed", job.task_id)
            try:
                await self.on_failure(task, exc)
            except Exception:
                self.logger.exception("failure notification for %s failed", job.task_id)
