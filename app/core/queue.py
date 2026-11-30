"""A small asyncio task queue shared by upload and offline jobs."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from ..db import Store

Dispatcher = Callable[[dict], Awaitable[None]]
FailureHandler = Callable[[dict, BaseException], Awaitable[None]]


class TaskQueue:
    def __init__(
        self,
        store: Store,
        dispatcher: Dispatcher,
        *,
        workers: int,
        logger: logging.Logger,
        on_failure: FailureHandler | None = None,
    ) -> None:
        self.store = store
        self.dispatcher = dispatcher
        self.workers = max(1, workers)
        self.logger = logger
        self.on_failure = on_failure
        self._queue: asyncio.Queue[int | None] = asyncio.Queue()
        self._queued: set[int] = set()
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        for index in range(self.workers):
            self._tasks.append(
                asyncio.create_task(self._worker(index), name=f"task-worker-{index}")
            )

    async def put(self, task_id: int) -> None:
        if task_id in self._queued:
            return
        task = self.store.get_task(task_id)
        if not task or task["status"] in {"done", "failed", "paused"}:
            return
        self._queued.add(task_id)
        await self._queue.put(task_id)

    def pending(self) -> int:
        return self._queue.qsize()

    async def stop(self) -> None:
        for _ in self._tasks:
            await self._queue.put(None)
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _worker(self, index: int) -> None:
        while True:
            task_id = await self._queue.get()
            if task_id is None:
                self._queue.task_done()
                return
            task: dict | None = None
            try:
                self._queued.discard(task_id)
                task = self.store.get_task(task_id)
                if not task or task["status"] in {"done", "failed", "paused"}:
                    continue
                self.logger.info(
                    "worker %s picked task %s (%s, %s)",
                    index,
                    task_id,
                    task["kind"],
                    task["filename"] or "-",
                )
                await self.dispatcher(task)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.exception("task %s failed unexpectedly", task_id)
                task = self.store.get_task(task_id) or task
                try:
                    self.store.update_task(task_id, status="failed", error=str(exc))
                except Exception:
                    self.logger.exception("could not mark task %s failed", task_id)
                if self.on_failure and task:
                    try:
                        await self.on_failure(task, exc)
                    except Exception:
                        self.logger.exception("failure notification for %s failed", task_id)
            finally:
                self._queue.task_done()
