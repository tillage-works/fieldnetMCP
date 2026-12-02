"""Tests for collectors.py: choosing the day, the rows, and a pass with the database in memory.
Run: python test_collectors.py"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

from collectors import (BACKFILL_DAYS, CATCHUP_S, SETTINGS_S, SETTLE_H, STATUS_S, WATER_S, Collectors, day_to_read,
                        season_start, settings_row, status_row, water_rows)

UTC = timezone.utc


def at(d: date, hours: float) -> datetime:
    return datetime.combine(d, datetime.min.time(), tzinfo=UTC) + timedelta(hours=hours)


def test_status_row():
    r = status_row({"id": "w26", "status": "Forward-Wet", "water_on": True, "online": "Online", "angle_deg": 123.456,
                    "speed_pct": 40, "depth_in": 0.35, "pressure_psi": 31.2})
    assert r == ("w26", "forward-wet", "forward", True, "online", 123.46, 40.0, 0.35, 31.2)
    assert status_row({"id": "x", "status": "Stopped-Low pressure"})[2] == "stopped"
    assert status_row({"name": "no id"}) is None


def test_water_rows_leave_out_what_fieldnet_couldnt_give():
    rows = water_rows({"pivots": [
        {"id": "a", "name": "M-1", "hours_run": 10.5, "applied_in": 0.42, "covered_pct": 80, "acres": 125.1, "acre_in": 52.5},
        {"id": "b", "name": "M-2", "hours_run": 0},
        {"id": "c", "name": "M-3", "hours_run": 3, "error": "Couldn't read its map"},
    ]})
    assert [r[0] for r in rows] == ["a", "b"]
    assert rows[1][2:4] == (0.0, 0.0)


def test_day_to_read_newest_first_then_settles():
    today = date(2026, 7, 15)
    now = at(today, 9)
    yesterday = today - timedelta(days=1)
    assert day_to_read(today, {}, now) == yesterday  # nothing read: yesterday first
    read = {today - timedelta(days=k): at(today - timedelta(days=k) + timedelta(days=1), 1) for k in range(1, BACKFILL_DAYS + 1)}
    # Each read an hour after its day ended. Settled 36 h after the day ends: at 9 am the 13th hasn't
    # (noon today), so the newest to read again is the 12th.
    assert day_to_read(today, read, now) == today - timedelta(days=3)
    settled = {d: at(d + timedelta(days=1), SETTLE_H + 1) for d in read}
    settled[yesterday] = at(today, 1)  # yesterday read early, but its settle time hasn't come
    assert day_to_read(today, settled, now) is None
    gap = dict(settled)
    del gap[today - timedelta(days=9)]
    assert day_to_read(today, gap, now) == today - timedelta(days=9)  # a missing day is filled


def test_the_season_and_filling_it_in():
    assert season_start(date(2026, 7, 15)) == date(2026, 4, 1)
    assert season_start(date(2027, 2, 1)) == date(2026, 4, 1), "before April: last year's season"
    today = date(2026, 7, 15)
    now = at(today, 9)
    settled = {today - timedelta(days=k): at(today - timedelta(days=k - 3), 0) for k in range(1, BACKFILL_DAYS + 1)}
    settled[today - timedelta(days=1)] = at(today, 1)  # yesterday early, not settled yet: left
    assert day_to_read(today, settled, now) is None, "the last two weeks are done"
    assert day_to_read(today, settled, now, date(2026, 4, 1)) == today - timedelta(days=BACKFILL_DAYS + 1), "then older, newest first"
    assert day_to_read(today, settled, now, today - timedelta(days=BACKFILL_DAYS)) is None


def test_settings_row_turns_fieldnet_units_into_the_screen_s():
    # W-26 as FieldNET sends it; its Settings screen says 454.9 gal/min, 603 min, 982.9 ft, 0.14 in.
    w26 = {"id": "w26", "designed_flow": 28.70058512055089, "run_time_100_percent": 36180.0,
           "system_length_wet": 299.59999999880165, "min_application_100_percent": 0.003600001944}
    assert settings_row("w26", "W-26", w26) == ("w26", "W-26", 454.9, 603.0, 982.9, 0.142)
    assert settings_row("x", "X", {"designed_flow": 0, "run_time_100_percent": None})[2:] == (None, None, None, None)


class MemStore:
    def __init__(self):
        self.status: list[tuple] = []
        self.water: dict[date, list[tuple]] = {}
        self.read: dict[date, datetime] = {}
        self.health_rows: dict[str, tuple] = {}
        self.pruned = 0
        self.now = at(date(2026, 7, 15), 9)
        self.settings: list[tuple] = []

    async def save_status(self, rows):
        self.status.extend(rows)

    async def prune_status(self, days):
        self.pruned += 1
        return 0

    async def water_read(self, since):
        return {d: t for d, t in self.read.items() if d >= since}

    async def save_water(self, day, rows):
        self.water[day] = rows
        self.read[day] = self.now

    async def health(self, name, every_s, rows, error):
        self.health_rows[name] = (every_s, rows, error)

    async def save_settings(self, rows):
        self.settings.extend(rows)


def test_a_pass_stores_status_and_one_day_of_water():
    async def go():
        store = MemStore()
        clock = [store.now.timestamp()]
        asked = []

        async def pivots():
            return [{"id": "a", "status": "Forward-Wet"}, {"id": "b", "status": "Stopped"}]

        async def water(start, end):
            asked.append(start)
            return {"pivots": [{"id": "a", "name": "M-1", "hours_run": 24, "applied_in": 0.5}]}

        c = Collectors(store, pivots, water, UTC, clock=lambda: clock[0])
        await c.tick()
        assert len(store.status) == 2 and store.pruned == 1
        assert asked == [date(2026, 7, 14)] and store.water[date(2026, 7, 14)][0][0] == "a"
        assert store.health_rows["pivot_status"] == (STATUS_S, 2, None)
        assert store.health_rows["water_day"] == (WATER_S, 1, None)
        clock[0] += 60
        await c.tick()
        assert len(store.status) == 2 and len(asked) == 1  # not due yet
        clock[0] += WATER_S
        await c.tick()
        assert len(store.status) == 4 and asked[-1] == date(2026, 7, 13)  # next: the day before
        assert c.water_every == WATER_S  # still in the last two weeks: hourly
        # Two weeks in, it's filling in the season: the next day comes sooner.
        for d in range(1, BACKFILL_DAYS + 1):
            store.read[date(2026, 7, 15) - timedelta(days=d)] = store.now
        clock[0] += WATER_S
        await c.tick()
        assert asked[-1] == date(2026, 7, 15) - timedelta(days=BACKFILL_DAYS + 1) and c.water_every == CATCHUP_S

    asyncio.run(go())


def test_panel_settings_are_read_twice_a_day():
    async def go():
        store = MemStore()
        clock = [store.now.timestamp()]
        asked = []

        async def pivots():
            return [{"id": "a", "name": "M-1"}, {"id": "b", "name": "M-2"}]

        async def water(start, end):
            return {"pivots": []}

        async def settings(ids):
            asked.append(list(ids))
            return {"a": {"designed_flow": 10}}  # M-2 has none: left out

        c = Collectors(store, pivots, water, UTC, clock=lambda: clock[0], settings=settings)
        await c.tick()
        assert asked == [["a", "b"]] and store.settings == [("a", "M-1", 158.5, None, None, None)]
        assert store.health_rows["pivot_settings"] == (SETTINGS_S, 1, None)
        clock[0] += SETTINGS_S - 60
        await c.tick()
        assert len(asked) == 1
        clock[0] += 120
        await c.tick()
        assert len(asked) == 2

    asyncio.run(go())


def test_a_failure_is_recorded_and_the_loop_goes_on():
    async def go():
        store = MemStore()

        async def pivots():
            raise RuntimeError("FieldNET said 503")

        async def water(start, end):
            return {"pivots": []}

        c = Collectors(store, pivots, water, UTC, clock=lambda: store.now.timestamp())
        await c.tick()
        assert store.health_rows["pivot_status"][2] == "RuntimeError: FieldNET said 503"
        assert store.health_rows["water_day"] == (WATER_S, 0, None)

    asyncio.run(go())


def test_missing_tables_go_to_the_loop():
    async def go():
        class Missing(MemStore):
            async def save_status(self, rows):
                raise RuntimeError('relation "pumpgroups.pivot_status" does not exist')

        store = Missing()

        async def pivots():
            return [{"id": "a"}]

        async def water(start, end):
            return {"pivots": []}

        c = Collectors(store, pivots, water, UTC, clock=lambda: store.now.timestamp())
        try:
            await c.tick()
        except RuntimeError as e:
            assert "does not exist" in str(e)
        else:
            raise AssertionError("should have gone to the loop")
        assert "pivot_status" not in store.health_rows

    asyncio.run(go())


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
            print(f"ok  {name}")
    print(f"{n} passed")
