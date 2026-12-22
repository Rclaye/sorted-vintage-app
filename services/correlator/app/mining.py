"""One reading of what is new in Loki: deploy events first, then the log lines (T215, T222).

The loop and the webhook both ask for it. The miner takes one thread at a time, and two readings at
once would count lines twice, so there is never more than one.
"""

import asyncio
import contextlib
from datetime import UTC, datetime

from app.correlate import CHANGES, TEMPLATES
from app.metrics import MinerMetrics
from app.miner import Miner, mine_namespace
from app.sources import Loki, Prometheus, ingest_changes


class NotReadError(RuntimeError):
    """The cycle stopped. `evidence` is what it could not read, by its name in app/correlate.py."""

    def __init__(self, evidence: str):
        super().__init__(f"{evidence} not read")
        self.evidence = evidence


class MiningCycle:
    def __init__(
        self,
        loki: Loki,
        prometheus: Prometheus | None,
        miner: Miner,
        namespaces: tuple[str, ...],
        metrics: MinerMetrics,
    ):
        self._loki = loki
        self._prometheus = prometheus
        self._miner = miner
        self._namespaces = namespaces
        self._metrics = metrics
        self._task: asyncio.Task[None] | None = None
        self._started = 0

    async def run(self) -> None:
        """Returns when a cycle that began after this call is complete. Raises NotReadError.

        Several callers share one cycle. It is a task of its own: a caller that gives up does not
        stop it, because its thread would go on writing next to the following cycle's.
        """
        before = self._started
        while True:
            if self._task is None or self._task.done():
                self._started += 1
                self._task = asyncio.create_task(self._cycle())
                self._task.add_done_callback(_retrieve)
            task = self._task
            if self._started > before:
                await asyncio.shield(task)
                return
            await asyncio.wait({task})  # it began before this call, so it may have missed a line

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, NotReadError):
                await self._task

    async def _cycle(self) -> None:
        now = datetime.now(UTC)
        # First, and with the same `now`: a line's release has to be known before it is mined.
        try:
            await ingest_changes(self._loki, self._miner.db, now)
        except Exception as exc:
            raise NotReadError(CHANGES) from exc
        try:
            for env in self._namespaces:
                await mine_namespace(
                    self._loki, self._prometheus, self._miner, env, now, self._metrics.record
                )
        except Exception as exc:
            raise NotReadError(TEMPLATES) from exc
        self._metrics.succeeded()


def _retrieve(task: asyncio.Task[None]) -> None:
    """Whoever waits for the cycle handles its error. Without this, asyncio complains if nobody is
    left who does."""
    if not task.cancelled():
        task.exception()
