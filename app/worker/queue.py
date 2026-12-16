"""Inbound message queue.

The webhook must answer the provider within milliseconds, while an AI turn takes seconds, so
inbound messages are processed asynchronously. ``LocalQueue`` runs workers inside the API
process, which is all a single-restaurant MVP needs. The production design swaps in SQS
FIFO (MessageGroupId = conversation id) behind the same ``InboundQueue`` protocol, with
the worker running as its own ECS service.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Protocol

from app.channels.types import InboundJob
from app.logging_config import get_logger

log = get_logger(__name__)

JobHandler = Callable[[InboundJob], Awaitable[None]]


class InboundQueue(Protocol):
    async def enqueue(self, job: InboundJob) -> None: ...


class LocalQueue:
    def __init__(
        self,
        handler: JobHandler,
        concurrency: int = 4,
        max_attempts: int = 3,
        on_dead_letter: JobHandler | None = None,
    ) -> None:
        self._on_dead_letter = on_dead_letter
        self._queue: asyncio.Queue[tuple[InboundJob, int]] = asyncio.Queue()
        self._handler = handler
        self._concurrency = concurrency
        self._max_attempts = max_attempts
        self._tasks: list[asyncio.Task[None]] = []

    async def enqueue(self, job: InboundJob) -> None:
        await self._queue.put((job, 1))

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._run(i), name=f"inbound-worker-{i}") for i in range(self._concurrency)]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []

    async def join(self) -> None:
        await self._queue.join()

    async def _run(self, worker_id: int) -> None:
        while True:
            job, attempt = await self._queue.get()
            try:
                await self._handler(job)
            except Exception:
                log.exception("worker.job_failed", worker=worker_id, attempt=attempt, message_id=str(job.message_id))
                if attempt < self._max_attempts:
                    await asyncio.sleep(min(2**attempt, 10))
                    await self._queue.put((job, attempt + 1))
                else:
                    log.error("worker.job_dead_lettered", message_id=str(job.message_id))
                    if self._on_dead_letter is not None:
                        try:
                            await self._on_dead_letter(job)
                        except Exception:
                            log.exception("worker.dead_letter_handler_failed")
            finally:
                self._queue.task_done()
