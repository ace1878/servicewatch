"""One single-use polling owner on one event loop."""

import asyncio
import logging

from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.config import poll_seconds

from .dispatcher import Dispatcher


log = logging.getLogger("servicewatch.worker")
_TRANSIENT = (OperationalError, InterfaceError, PoolTimeout, OSError)


class MonitoringWorker:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], interval: float) -> None:
        self._loop = asyncio.get_running_loop()
        self._sessions = sessions
        self._interval = poll_seconds(interval)
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._failed = False
        self._dispatcher: Dispatcher | None = None

    @property
    def running(self) -> bool:
        task = self._task
        return (task is not None and not task.done() and not task.cancelling()
                and not self._stop.is_set() and not self._failed)

    @property
    def released(self) -> bool:
        return self._dispatcher is None

    def _check_loop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Wrong monitoring loop.")

    async def start(self) -> None:
        self._check_loop()
        if self._task is not None or self._stop.is_set():
            raise RuntimeError("Monitoring worker is single-use.")
        dispatcher = Dispatcher.from_database(self._sessions)
        self._dispatcher = dispatcher
        runner = self._run(dispatcher)
        try:
            self._task = self._loop.create_task(runner, name="monitoring", eager_start=False)
        except BaseException:
            runner.close()
            self._stop.set()
            await dispatcher.retire()
            self._dispatcher = None
            raise
        self._task.add_done_callback(self._observe)

    def _observe(self, task: asyncio.Task) -> None:
        if task.cancelled() or task.exception() is not None:
            log.error("Monitoring task terminated abnormally.")

    async def _poll_delay(self) -> None:
        try:
            async with asyncio.timeout(self._interval):
                await self._stop.wait()
        except TimeoutError:
            pass

    async def _run(self, dispatcher: Dispatcher) -> None:
        try:
            while not self._stop.is_set():
                try:
                    batch = await dispatcher.dispatch_due()
                except _TRANSIENT:
                    log.warning("Monitoring discovery unavailable.")
                else:
                    if batch:
                        await asyncio.wait(tuple(batch.values()))
                        for check in batch.values():
                            if not check.cancelled() and check.exception() is not None:
                                log.error("Monitoring check failed internally.")
                if not self._stop.is_set():
                    await self._poll_delay()
        except Exception:
            self._failed = True
            log.error("Monitoring loop failed and will not restart.")
        finally:
            self._stop.set()
            await dispatcher.retire()
            self._dispatcher = None

    async def aclose(self) -> None:
        """Drain the bounded batch. Delay caller cancellation until teardown completes."""
        self._check_loop()
        self._stop.set()
        if self._task is None:
            return
        warning = self._loop.call_later(30, log.warning, "Monitoring shutdown still pending.")
        cancelled = False
        try:
            while not self._task.done():
                try:
                    await asyncio.wait((self._task,))
                except asyncio.CancelledError:
                    cancelled = True
        finally:
            warning.cancel()
        if cancelled or self._task.cancelled():
            raise asyncio.CancelledError
        if not self.released or self._task.exception() is not None:
            raise RuntimeError("Monitoring shutdown incomplete.")
        if self._failed:
            raise RuntimeError("Monitoring loop failed.")
