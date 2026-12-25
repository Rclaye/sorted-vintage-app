"""From an Alertmanager notice to one stored verdict for each incident (T222, FR-002).

Nothing here raises for a reason that lies in the evidence: Alertmanager would send the same alert
again for ever. What could not be judged becomes a `degraded` verdict, which the next notice for
the incident tries again.
"""

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from weakref import WeakValueDictionary

from app.bundle import Alert
from app.collect import collect
from app.correlate import (
    CHANGES,
    DEGRADED,
    TEMPLATES,
    Judgement,
    evaluate,
    is_degraded,
    verdict_record,
)
from app.db import Database, summary
from app.emit import Emitter
from app.mining import MiningCycle, NotReadError
from app.onset import Onset
from app.ranker import ranker_config_hash
from app.sources import Prometheus
from app.webhook import Notice

log = logging.getLogger(__name__)

# From the arrival of the notice. With the annotation after it, a verdict takes under 30 s (SC-001).
LIMIT_S = 25.0


class Incidents:
    def __init__(
        self,
        db: Database,
        prometheus: Prometheus | None,
        cycle: MiningCycle | None,
        emitter: Emitter,
        limit_s: float = LIMIT_S,
    ):
        self._db = db
        self._prometheus = prometheus
        self._cycle = cycle
        self._emitter = emitter
        self._limit_s = limit_s
        self._config_hash = ranker_config_hash()
        # One notice at a time for each (env, journey), so that an incident gets one verdict. An
        # entry lives as long as somebody holds or waits for its lock.
        self._locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    async def receive(self, notices: Sequence[Notice]) -> list[dict[str, Any]]:
        """The verdict summaries of the incidents these notices belong to, each once."""
        arrived = time.monotonic()
        found = await asyncio.gather(*(self._receive(notice, arrived) for notice in notices))
        by_id = {verdict["verdict_id"]: summary(verdict) for verdict in found if verdict}
        return list(by_id.values())

    async def _receive(self, notice: Notice, arrived: float) -> dict[str, Any] | None:
        alert = notice.alert
        lock = self._locks.setdefault((alert.env, alert.journey), asyncio.Lock())
        async with lock:
            try:
                stored = await asyncio.to_thread(
                    self._db.incident, alert.env, alert.journey, alert.starts_at
                )
                if notice.resolved:
                    return await self._resolve(stored, alert)
                if stored is not None and stored["verdict"] != DEGRADED:
                    return stored
                return await self._judge(alert, stored, arrived)
            except Exception as exc:
                # The state file itself fails, which /healthz shows too. Nothing can be stored.
                log.error("alert not handled", exc_info=exc)
                return None

    async def _resolve(self, stored: dict[str, Any] | None, alert: Alert) -> dict[str, Any] | None:
        if stored is None:
            return None
        await asyncio.to_thread(
            self._db.resolve, stored["verdict_id"], alert.ends_at or datetime.now(UTC)
        )
        return stored | {"status": "resolved"}

    async def _judge(
        self, alert: Alert, stored: dict[str, Any] | None, arrived: float
    ) -> dict[str, Any]:
        judgement = await self._evaluate(alert, arrived)
        record = verdict_record(
            alert,
            judgement,
            verdict_id=stored["verdict_id"] if stored else _uuid7(),
            config_hash=self._config_hash,
            latency_ms=round((time.monotonic() - arrived) * 1000),
            created_at=datetime.now(UTC),
        )
        if stored:
            record["incident_id"] = stored["incident_id"]
        # Stored first: a crash in between loses an annotation, where the other order repeats it.
        await asyncio.to_thread(self._db.save_verdict, record)
        # A second failure to read the evidence is no news.
        if stored is None or judgement.verdict != DEGRADED:
            await self._emitter.emit(record)
        return record

    async def _evaluate(self, alert: Alert, arrived: float) -> Judgement:
        cause: dict[str, str]
        try:
            async with asyncio.timeout(self._limit_s - (time.monotonic() - arrived)):
                unread = await self._refresh()
                collected = await collect(
                    self._db, self._prometheus, alert.env, alert.starts_at, alert
                )
                unread |= collected.unread
                judgement = await asyncio.to_thread(evaluate, collected.evidence, set(unread))
            if is_degraded(unread):
                log.warning("verdict degraded", extra={"causes": unread})
            return judgement
        except TimeoutError:
            cause = {"evaluation": f"not complete in {self._limit_s:g} s"}
        except Exception as exc:
            log.error("evaluation failed", exc_info=exc)
            cause = {"evaluation": type(exc).__name__}
        log.warning("verdict degraded", extra={"causes": cause})
        return Judgement(DEGRADED, Onset(alert.starts_at, "alert_starts_at"), "static_fallback")

    async def _refresh(self) -> dict[str, str]:
        """Reads the deploys and log lines since the last cycle. What it could not read, and why."""
        if self._cycle is None:
            return dict.fromkeys((CHANGES, TEMPLATES), "LOKI_URL is not set")
        try:
            await self._cycle.run()
        except NotReadError as exc:
            log.warning("evidence not refreshed", exc_info=exc)
            return {exc.evidence: type(exc.__cause__).__name__}
        return {}


def _uuid7() -> str:
    """Time-ordered (RFC 9562). In the standard library only from Python 3.14 on."""
    value = (time.time_ns() // 1_000_000) << 80 | int.from_bytes(os.urandom(10))
    value = value & ~(0xF << 76) | 0x7 << 76
    value = value & ~(0x3 << 62) | 0x2 << 62
    return str(uuid.UUID(int=value))
