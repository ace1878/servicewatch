"""Explicit bounded ticks on a single monitoring loop. No API startup side effects."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.checks.adapters import TLSAdmission, tls_admission
from backend.app.repositories._validation import as_utc
from backend.app.repositories.monitors import MonitorRepository
from backend.app.security.resolver import SystemResolver

from .approvals import approved_url
from .monitoring import Approval, Disposition, MonitoringService


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Dispatcher:
    """One owner for the lifetime of the monitoring loop. Callers await returned tasks."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], approval: Approval, *,
        active: int = 5, waiting: int = 25, clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if type(active) is not int or not 1 <= active <= 5:
            raise ValueError("Expected 1 to 5 active checks.")
        if type(waiting) is not int or not 0 <= waiting <= 25:
            raise ValueError("Expected 0 to 25 waiting checks.")
        if not callable(approval):
            raise TypeError("A trusted approval provider is required.")
        self._loop = asyncio.get_running_loop()
        self._limit = active + waiting
        self._slots = asyncio.Semaphore(active)
        self._tls = TLSAdmission(active)
        self._service = MonitoringService(sessions, approval, SystemResolver(), clock)
        self._tasks: dict[int, asyncio.Task[Disposition]] = {}
        self._active: set[int] = set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._closed = False
        self._shutdown: asyncio.Task[None] | None = None

    @classmethod
    def from_database(
        cls, sessions: async_sessionmaker[AsyncSession], *, active: int = 5, waiting: int = 25,
        clock: Callable[[], datetime] = _utc_now,
    ) -> "Dispatcher":
        return cls(sessions, approved_url, active=active, waiting=waiting, clock=clock)

    def _check_loop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Wrong dispatcher loop.")

    async def dispatch_due(self) -> dict[int, asyncio.Task[Disposition]]:
        """One bounded discovery pass. Defer excess work without moving its due time."""
        self._check_loop()
        if self._closed:
            raise RuntimeError("Dispatcher closed.")
        available = self._limit - len(self._tasks)
        if not available or not self._idle.is_set():
            return {}
        self._idle.clear()
        try:
            async with self._service.sessions() as session:
                ids = await MonitorRepository(session).due_ids(
                    as_utc(self._service.clock()), set(self._tasks), available,
                )
            if self._closed:
                return {}
            admitted = {}
            for monitor_id in ids:
                task = self._loop.create_task(self._run(monitor_id), eager_start=False)
                self._tasks[monitor_id] = admitted[monitor_id] = task
                task.add_done_callback(lambda done, key=monitor_id: self._finished(key, done))
            return admitted
        finally:
            self._idle.set()

    def _finished(self, monitor_id: int, task: asyncio.Task[Disposition]) -> None:
        del self._tasks[monitor_id]
        if not task.cancelled():
            task.exception()  # Also observe errors if the tick caller has gone away.

    async def _run(self, monitor_id: int) -> Disposition:
        async with self._slots:
            if self._closed:
                raise asyncio.CancelledError
            self._active.add(monitor_id)
            try:
                with tls_admission.set(self._tls):
                    return await self._service._execute(monitor_id)
            finally:
                self._active.remove(monitor_id)

    async def aclose(self) -> None:
        """Stop admission, cancel unclaimed work, drain active checks and retire DNS."""
        self._check_loop()
        if asyncio.current_task() in self._tasks.values():
            raise RuntimeError("The dispatcher owner must initiate shutdown.")
        if self._shutdown is None:
            self._closed = True
            self._shutdown = self._loop.create_task(self._drain())
        await asyncio.shield(self._shutdown)

    async def retire(self) -> None:
        """Final worker teardown also waits for detached native operations."""
        await self.aclose()
        await self._service.resolver.retire()
        await self._tls.drain()

    async def _drain(self) -> None:
        await self._idle.wait()
        for monitor_id, task in self._tasks.items():
            if monitor_id not in self._active:
                task.cancel()
        if self._tasks:
            await asyncio.wait(tuple(self._tasks.values()))
        self._service.resolver.close()
