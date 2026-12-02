"""
Collectors
==========

The history the dashboard keeps (its blueprint's "data spine"): each collector
reads one thing on a timer, tidies it, and stores it in the portal database,
with a health row the dashboard's Admin › Connections page shows.

  * pivot_status  every STATUS_S: every pivot's state, direction, water, angle,
                  speed, depth, pressure and contact, from the same cached
                  FieldNET list the pivot log reads (no extra calls).
                  Kept KEEP_DAYS.
  * water_day     every WATER_S: one day's hours run and applied depth per pivot
                  (server.water_report). It reads the newest day that needs it:
                  never read, or read before FieldNET had finished with it
                  (within SETTLE_H of the day's end), back to the season's start
                  (April 1). So a new install fills the last two weeks within a
                  day, and each day is read again once its numbers have settled.
                  While it's filling in days older than BACKFILL_DAYS it reads one
                  every CATCHUP_S instead, so a season fills in a few days.

Storage: pumpgroups.pivot_status, pumpgroups.water_day and
pumpgroups.collector, from the dashboard's migration 002 (run at its deploy).
Until they exist, the collectors say so once and look again every
MISSING_RETRY_S. Read only towards FieldNET. Set COLLECTORS_ENABLED=0 to stop
them.

Choosing the day, and turning a FieldNET summary into a row, are pure, so
they're tested without FieldNET or a database (test_collectors.py).
"""

from __future__ import annotations

import asyncio
import os
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Protocol

STATUS_S = 600
WATER_S = 3600
CATCHUP_S = 900
TICK_S = 60
KEEP_DAYS = 400
BACKFILL_DAYS = 14
SETTLE_H = 36
MISSING_RETRY_S = 600

PivotsFn = Callable[[], Awaitable[list[dict[str, Any]]]]
WaterFn = Callable[[date, date], Awaitable[dict[str, Any]]]


def _num(v: Any) -> float | None:
    try:
        return None if v is None else round(float(v), 2)
    except (TypeError, ValueError):
        return None


def status_row(p: dict[str, Any]) -> tuple[Any, ...] | None:
    """(pivot_id, status, direction, water_on, online, angle, speed, depth, pressure) from a
    server.summarize_pivot summary, or None without an id."""
    if not p.get("id"):
        return None
    status = str(p.get("status") or "unknown").lower()
    direction = status.split("-")[0] if status.startswith(("forward", "reverse")) else "stopped"
    return (str(p["id"]), status, direction, bool(p.get("water_on")), str(p.get("online") or "").lower() or None,
            _num(p.get("angle_deg")), _num(p.get("speed_pct")), _num(p.get("depth_in")), _num(p.get("pressure_psi")))


def water_rows(report: dict[str, Any]) -> list[tuple[Any, ...]]:
    """(pivot_id, name, hours, applied_in, covered_pct, acres, acre_in) per pivot from a water report.
    A pivot whose numbers FieldNET couldn't give is left out, so that day is read again."""
    out = []
    for r in report.get("pivots") or []:
        if not r.get("id") or r.get("error"):
            continue
        out.append((str(r["id"]), str(r.get("name") or r["id"]), float(r.get("hours_run") or 0), float(r.get("applied_in") or 0),
                    _num(r.get("covered_pct")), _num(r.get("acres")), _num(r.get("acre_in"))))
    return out


def season_start(today: date) -> date:
    """The irrigation season the history covers: from April 1 (last year's, before April)."""
    start = date(today.year, 4, 1)
    return start if today >= start else date(today.year - 1, 4, 1)


def day_to_read(today: date, read: dict[date, datetime], now: datetime, oldest: date | None = None) -> date | None:
    """The newest day from yesterday back to `oldest` (default: BACKFILL_DAYS back) that was never
    read, or was read before it had settled (less than SETTLE_H after the day ended). None: all read
    and settled. `read` is when each stored day was read; `now` and those times are aware."""
    oldest = oldest or today - timedelta(days=BACKFILL_DAYS)
    for back in range(1, (today - oldest).days + 1):
        d = today - timedelta(days=back)
        at = read.get(d)
        if at is None:
            return d
        day_end = datetime.combine(d + timedelta(days=1), datetime.min.time(), tzinfo=now.tzinfo)
        if at < day_end + timedelta(hours=SETTLE_H) <= now:
            return d
    return None


class Store(Protocol):
    async def save_status(self, rows: list[tuple[Any, ...]]) -> None: ...
    async def prune_status(self, days: int) -> int: ...
    async def water_read(self, since: date) -> dict[date, datetime]: ...
    async def save_water(self, day: date, rows: list[tuple[Any, ...]]) -> None: ...
    async def health(self, name: str, every_s: int, rows: int | None, error: str | None) -> None: ...


class PgStore:
    def __init__(self, db_url: str) -> None:
        self.db_url = db_url
        self._pool = None

    async def pool(self):
        if self._pool is None:
            import asyncpg

            self._pool = await asyncpg.create_pool(self.db_url, min_size=1, max_size=2, command_timeout=30)
        return self._pool

    async def save_status(self, rows: list[tuple[Any, ...]]) -> None:
        db = await self.pool()
        await db.executemany(
            "INSERT INTO pumpgroups.pivot_status (at, pivot_id, status, direction, water_on, online, angle_deg, speed_pct, "
            "depth_in, pressure_psi) VALUES (now(), $1, $2, $3, $4, $5, $6, $7, $8, $9) ON CONFLICT DO NOTHING", rows)

    async def prune_status(self, days: int) -> int:
        db = await self.pool()
        r = await db.execute("DELETE FROM pumpgroups.pivot_status WHERE at < now() - make_interval(days => $1)", days)
        return int(r.split()[-1]) if r else 0

    async def water_read(self, since: date) -> dict[date, datetime]:
        db = await self.pool()
        rows = await db.fetch("SELECT day, min(read_at) AS at FROM pumpgroups.water_day WHERE day >= $1 GROUP BY day", since)
        return {r["day"]: r["at"] for r in rows}

    async def save_water(self, day: date, rows: list[tuple[Any, ...]]) -> None:
        db = await self.pool()
        async with db.acquire() as c, c.transaction():
            await c.executemany(
                "INSERT INTO pumpgroups.water_day (day, pivot_id, pivot_name, hours_run, applied_in, covered_pct, acres, acre_in, read_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, now()) ON CONFLICT (pivot_id, day) DO UPDATE SET pivot_name = EXCLUDED.pivot_name, "
                "hours_run = EXCLUDED.hours_run, applied_in = EXCLUDED.applied_in, covered_pct = EXCLUDED.covered_pct, "
                "acres = EXCLUDED.acres, acre_in = EXCLUDED.acre_in, read_at = now()",
                [(day, *r) for r in rows])

    async def health(self, name: str, every_s: int, rows: int | None, error: str | None) -> None:
        db = await self.pool()
        if error is None:
            await db.execute(
                "INSERT INTO pumpgroups.collector (name, every_s, last_ok_at, rows_last, updated_at) VALUES ($1, $2, now(), $3, now()) "
                "ON CONFLICT (name) DO UPDATE SET every_s = $2, last_ok_at = now(), rows_last = $3, updated_at = now()",
                name, every_s, rows)
        else:
            await db.execute(
                "INSERT INTO pumpgroups.collector (name, every_s, last_error, last_error_at, updated_at) VALUES ($1, $2, $3, now(), now()) "
                "ON CONFLICT (name) DO UPDATE SET every_s = $2, last_error = $3, last_error_at = now(), updated_at = now()",
                name, every_s, error[:500])


class Collectors:
    def __init__(self, store: Store, pivots: PivotsFn, water: WaterFn, tz: Any = timezone.utc,
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.pivots = pivots
        self.water = water
        self.tz = tz
        self.clock = clock
        self.last: dict[str, float] = {}
        self.water_every = WATER_S

    def due(self, name: str, every_s: int) -> bool:
        return self.clock() - self.last.get(name, -1e18) >= every_s

    async def _run(self, name: str, every_s: int, fn: Callable[[], Awaitable[int | None]]) -> None:
        self.last[name] = self.clock()
        try:
            n = await fn()
        except Exception as e:  # noqa: BLE001
            if "does not exist" in str(e):
                raise  # the tables aren't there yet: the loop says so
            print(f"COLLECTOR {name} failed: {type(e).__name__}: {e}", flush=True)
            await self.store.health(name, every_s, None, f"{type(e).__name__}: {e}")
            return
        await self.store.health(name, every_s, n, None)

    async def status(self) -> int:
        rows = [r for r in (status_row(p) for p in await self.pivots()) if r]
        if rows:
            await self.store.save_status(rows)
        if self.due("prune", 86400):
            self.last["prune"] = self.clock()
            await self.store.prune_status(KEEP_DAYS)
        return len(rows)

    async def water_day(self) -> int | None:
        now = datetime.fromtimestamp(self.clock(), self.tz)
        today = now.date()
        oldest = max(season_start(today), today - timedelta(days=KEEP_DAYS))
        day = day_to_read(today, await self.store.water_read(oldest), now, oldest)
        # Filling in the season: the next day soon. Caught up: hourly.
        self.water_every = CATCHUP_S if day is not None and day < today - timedelta(days=BACKFILL_DAYS) else WATER_S
        if day is None:
            return 0
        rows = water_rows(await self.water(day, day))
        if rows:
            await self.store.save_water(day, rows)
        return len(rows)

    async def tick(self) -> None:
        if self.due("pivot_status", STATUS_S):
            await self._run("pivot_status", STATUS_S, self.status)
        if self.due("water_day", self.water_every):
            await self._run("water_day", WATER_S, self.water_day)

    async def run_forever(self) -> None:
        print(f"Collectors: pivot status every {STATUS_S // 60} min, water per day every {WATER_S // 60} min.", flush=True)
        missing_said = False
        while True:
            wait = TICK_S
            try:
                await self.tick()
                missing_said = False
            except Exception as e:  # noqa: BLE001
                if "does not exist" in str(e):
                    if not missing_said:
                        print("COLLECTORS: the history tables aren't there yet (the dashboard's migration 002 adds them "
                              "at its next deploy). Looking again every 10 minutes.", flush=True)
                        missing_said = True
                    self.last.clear()
                    wait = MISSING_RETRY_S
                else:
                    traceback.print_exc()
            await asyncio.sleep(wait)


def from_env(db_url: str, pivots: PivotsFn, water: WaterFn, tz: Any) -> Collectors | None:
    if not db_url or os.environ.get("COLLECTORS_ENABLED", "1").strip() in ("0", "false", "no", "off"):
        return None
    return Collectors(PgStore(db_url), pivots, water, tz)


__all__ = ["Collectors", "PgStore", "status_row", "water_rows", "day_to_read", "season_start", "from_env", "STATUS_S", "WATER_S", "CATCHUP_S",
           "BACKFILL_DAYS", "SETTLE_H", "KEEP_DAYS"]
