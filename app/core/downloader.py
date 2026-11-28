"""Download Telegram media into the local staging directory.

Downloads run in background asyncio tasks, independent of the upload queue, so a
slow download never blocks commands or other uploads.
"""

from __future__ import annotations

import asyncio
import logging
import time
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
    ) -> None:
        self.store = store
        self.workers = max(1, workers)
        self.logger = logger
        self.on_progress = on_progress
        self.on_downloaded = on_downloaded
        self.on_failure = on_failure
        self._queue: asyncio.Queue[DownloadJob | None] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        for index in range(self.workers):
            self._tasks.append(
                asyncio.create_task(self._worker(index), name=f"download-worker-{index}")
            )

    async def submit(self, job: DownloadJob) -> None:
        await self._queue.put(job)

    def pending(self) -> int:
        return self._queue.qsize()

    async def stop(self) -> None:
        for _ in self._tasks:
            await self._queue.put(None)
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _worker(self, index: int) -> None:
        while True:
            job = await self._queue.get()
            if job is None:
                self._queue.task_done()
                return
            task = self.store.get_task(job.task_id)
            if not task or task["status"] in {"done", "failed"}:
                self._queue.task_done()
                continue
            dest = job.dest
            completed = False
            try:
                dest = unique_path(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                self.store.update_task(job.task_id, local_path=str(dest), status="downloading")
                self.logger.info("downloading message %s -> %s", task["message_id"], dest)

                loop = asyncio.get_running_loop()
                last_update = 0.0

                def progress(current: int, total: int) -> None:
                    nonlocal last_update
                    now = time.monotonic()
                    if total and now - last_update >= 2.5:
                        last_update = now
                        loop.create_task(self.on_progress(job.task_id, int(current), int(total)))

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
                    job.task_id, local_path=str(path), size=size, status="queued", error=None
                )
                await self.on_downloaded(job.task_id)
            except asyncio.CancelledError:
                raise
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
            finally:
                self._queue.task_done()
