"""
FieldNET read-only MCP server
=============================

Wraps Lindsay FieldNET NextGen's internal REST API (https://v2.api.myfieldnet.com)
as a small set of read-only MCP tools, so Claude can answer questions like
"how much water has M-32 had since Oct 1" from any chat or Cowork session.

Deploy on Render (or anywhere) and add it to Claude as a custom connector
with "No sign in" + request header  X-API-Key: <MCP_AUTH_TOKEN>.

Environment variables
---------------------
FIELDNET_REFRESH_TOKEN   required  refresh token copied from the web app's localStorage
MCP_AUTH_TOKEN           required  any long random string; Claude sends it in the X-API-Key header
FIELDNET_ORG_ID          optional  organization GUID; auto-detected from the account if unset
FIELDNET_TZ              optional  IANA timezone for date ranges (default America/Los_Angeles)
FIELDNET_CLIENT_ID       optional  defaults to the NextGen web app's public client id
PORT                     optional  Render sets this automatically

Only GET endpoints are used, unless MCP_WRITE_TOKEN (control tools) or the pump
group watcher (WATCHER_ENABLED, see watcher.py) is switched on.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import math
import os
import re
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import json

import httpx
import websockets
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

import programs as _programs

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

API = os.environ.get("FIELDNET_API_URL", "https://v2.api.myfieldnet.com")
CLIENT_ID = os.environ.get("FIELDNET_CLIENT_ID", "1f5ef800-1061-4146-95b1-42139f1f187a")
ORG_ID = os.environ.get("FIELDNET_ORG_ID", "")
REFRESH_TOKEN = os.environ.get("FIELDNET_REFRESH_TOKEN", "")
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")
# Optional. When set, the control tools below are enabled, and only for requests
# that present THIS key (not the read-only key). Leave unset for a read-only server.
MCP_WRITE_TOKEN = os.environ.get("MCP_WRITE_TOKEN", "")
# The Hyer Farms dashboard's Irrigation controls (POST /api/pivots/{id}/control). Separate from the
# connector's write key so the dashboard's control can be switched off or rotated on its own.
PORTAL_CONTROL_KEY = os.environ.get("PORTAL_CONTROL_KEY", "")
TZ = ZoneInfo(os.environ.get("FIELDNET_TZ", "America/Los_Angeles"))
WS_URL = os.environ.get("FIELDNET_WS_URL", "wss://v2.api.myfieldnet.com/websocket")

MM_PER_IN = 25.4
PSI_PER_BAR = 14.5038
M2_PER_AC = 4046.856

# ---------------------------------------------------------------------------
# Auth / token manager
# ---------------------------------------------------------------------------


class TokenManager:
    """Holds the refresh token and mints 10-minute access tokens on demand."""

    def __init__(self, refresh_token: str) -> None:
        self._refresh_token = refresh_token
        self._access_token: str | None = None
        self._expires_at: float = 0.0
        self._lock = asyncio.Lock()

    async def access_token(self, client: httpx.AsyncClient, force: bool = False) -> str:
        async with self._lock:
            if not force and self._access_token and time.time() < self._expires_at - 60:
                return self._access_token
            if not self._refresh_token:
                raise RuntimeError("FIELDNET_REFRESH_TOKEN is not set")
            r = await client.post(
                f"{API}/connect/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": CLIENT_ID,
                    "refresh_token": self._refresh_token,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=20,
            )
            if r.status_code != 200:
                raise RuntimeError(
                    f"FieldNET token refresh failed ({r.status_code}). "
                    "The refresh token may have expired; copy a fresh one from the web app."
                )
            body = r.json()
            self._access_token = body["access_token"]
            self._expires_at = time.time() + int(body.get("expires_in", 600))
            # Refresh tokens did not rotate in testing, but handle it if they start to.
            if body.get("refresh_token") and body["refresh_token"] != self._refresh_token:
                self._refresh_token = body["refresh_token"]
                print("NOTE: FieldNET issued a new refresh token; update FIELDNET_REFRESH_TOKEN "
                      "in the environment before the next restart.", flush=True)
            return self._access_token


tokens = TokenManager(REFRESH_TOKEN)
_http = httpx.AsyncClient(timeout=30)


async def api_get(path: str, params: dict[str, Any] | None = None) -> Any:
    """GET from the FieldNET API with automatic token refresh on 401."""
    for attempt in (0, 1):
        tok = await tokens.access_token(_http, force=bool(attempt))
        r = await _http.get(f"{API}{path}", params=params, headers={"Authorization": f"Bearer {tok}"})
        if r.status_code == 401 and attempt == 0:
            continue
        r.raise_for_status()
        return r.json() if r.content else None
    raise RuntimeError("unreachable")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_pivot_cache: dict[str, Any] = {"at": 0.0, "list": []}


async def org_id() -> str:
    """Return FIELDNET_ORG_ID, or discover it from the account's organizations."""
    global ORG_ID
    if ORG_ID:
        return ORG_ID
    orgs = await api_get("/organizations") or []
    if isinstance(orgs, dict):
        orgs = orgs.get("items", [])
    customers = [o for o in orgs if "customer" in (o.get("type") or [])] or orgs
    if not customers:
        raise RuntimeError("No FieldNET organization found for this account; set FIELDNET_ORG_ID.")
    ORG_ID = customers[0]["id"]
    names = ", ".join(f"{o.get('name')} ({o.get('id')})" for o in customers)
    print(f"Using FieldNET organization {customers[0].get('name')} ({ORG_ID}). "
          f"Available: {names}", flush=True)
    return ORG_ID


async def get_pivots(max_age_s: int = 60) -> list[dict[str, Any]]:
    if time.time() - _pivot_cache["at"] > max_age_s:
        data = await api_get("/irrigation-controllers", {"organization-id": await org_id(), "page-size": 1000})
        _pivot_cache["list"] = data if isinstance(data, list) else data.get("items", [])
        _pivot_cache["at"] = time.time()
    return _pivot_cache["list"]


async def resolve_pivot(name_or_id: str) -> dict[str, Any]:
    pivots = await get_pivots(max_age_s=600)
    key = name_or_id.strip().lower().replace(" ", "")
    for p in pivots:
        if p.get("id", "").lower() == key:
            return p
    for p in pivots:
        if (p.get("name") or "").lower().replace(" ", "") == key:
            return p
    names = ", ".join(sorted(p.get("name") or "?" for p in pivots))
    raise ValueError(f"No pivot named '{name_or_id}'. Known pivots: {names}")


def mm_to_in(v: float | None) -> float | None:
    return None if v is None else round(v / MM_PER_IN, 2)


def bar_to_psi(v: float | None) -> float | None:
    return None if v is None else round(v * PSI_PER_BAR, 0)


def pct(v: float | None) -> float | None:
    return None if v is None else round(v * 100, 1)


def _parse_day(s: str | None, default: date) -> date:
    return default if not s else date.fromisoformat(s)


def _range(from_date: str | None, to_date: str | None, default_days: int) -> tuple[date, date]:
    today = datetime.now(TZ).date()
    end = _parse_day(to_date, today)
    start = _parse_day(from_date, end - timedelta(days=default_days))
    return start, end


def _iso_bounds(start: date, end: date) -> tuple[str, str]:
    s = datetime.combine(start, datetime.min.time(), TZ)
    e = datetime.combine(end, datetime.max.time().replace(microsecond=999000), TZ)
    return s.isoformat(timespec="milliseconds"), e.isoformat(timespec="milliseconds")


def summarize_pivot(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": p.get("name"),
        "id": p.get("id"),
        "status": p.get("operational_status"),
        "online": p.get("communication_status"),
        "direction": p.get("direction"),
        "angle_deg": p.get("pivot_angle"),
        "speed_pct": pct(p.get("speed")),
        "depth_in": mm_to_in(p.get("application_depth")),
        "pressure_psi": bar_to_psi(p.get("pressure")),
        "water_on": p.get("is_water_on"),
        "endgun_1_on": p.get("is_endgun_1_on"),
        "service_stop_deg": p.get("service_stop"),
        "plan": p.get("plan"),
        "status_since": p.get("last_updated"),
    }


def wedges_from_geojson(fc: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn FieldNET's applied-irrigation polygons into (start_deg, end_deg, depth) wedges."""
    feats = fc.get("features", [])
    pts: list[tuple[float, float]] = []

    def rings(g: dict[str, Any]):
        if g["type"] == "Polygon":
            yield from g["coordinates"]
        elif g["type"] == "MultiPolygon":
            for poly in g["coordinates"]:
                yield from poly

    for f in feats:
        for ring in rings(f["geometry"]):
            pts.extend((x, y) for x, y in ring)
    if not pts:
        return []
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    k = math.cos(math.radians(cy))
    R = max((max(xs) - min(xs)) / 2 * k, (max(ys) - min(ys)) / 2)

    out: list[dict[str, Any]] = []
    for f in feats:
        depth_mm = f.get("properties", {}).get("depth")
        g = f["geometry"]
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        for poly in polys:
            bearings: list[float] = []
            for ring in poly:
                for x, y in ring:
                    dx, dy = (x - cx) * k, y - cy
                    if math.hypot(dx, dy) > 0.5 * R:
                        bearings.append((math.degrees(math.atan2(dx, dy)) + 360) % 360)
            if not bearings:
                continue
            bearings.sort()
            gaps = [((bearings[(i + 1) % len(bearings)] - b) % 360) for i, b in enumerate(bearings)]
            gi = max(range(len(gaps)), key=gaps.__getitem__)
            start = bearings[(gi + 1) % len(bearings)]
            end = bearings[gi]
            span = (end - start) % 360 or 360.0
            out.append({
                "from_deg": round(start, 1),
                "to_deg": round(end, 1),
                "span_deg": round(span, 1),
                "share_pct": round(span / 3.6, 1),
                "depth_in": mm_to_in(depth_mm),
                "depth_mm": depth_mm,
            })
    out.sort(key=lambda w: w["from_deg"])
    return out


def wet_runs(samples: list[dict[str, Any]], wet_bar: float = 0.8) -> list[dict[str, Any]]:
    """Split a pressure/position series into runs where pressure indicates water on."""
    runs: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    for s in samples:
        wet = (s.get("pressure") or 0) >= wet_bar
        if wet:
            cur.append(s)
        elif cur:
            runs.append(_run_summary(cur, ended=True))
            cur = []
    if cur:
        runs.append(_run_summary(cur, ended=False))
    return runs


def _run_summary(pts: list[dict[str, Any]], ended: bool) -> dict[str, Any]:
    travel = 0.0
    for a, b in zip(pts, pts[1:]):
        d = (b.get("position") or 0) - (a.get("position") or 0)
        if d > 180:
            d -= 360
        if d < -180:
            d += 360
        travel += d
    t0 = datetime.fromisoformat(pts[0]["date"])
    t1 = datetime.fromisoformat(pts[-1]["date"])
    return {
        "start": pts[0]["date"],
        "start_deg": pts[0].get("position"),
        "end": pts[-1]["date"],
        "end_deg": pts[-1].get("position"),
        "hours": round((t1 - t0).total_seconds() / 3600, 1),
        "net_travel_deg": round(travel),
        "direction": "forward" if travel > 0 else ("reverse" if travel < 0 else "none"),
        "ongoing": not ended,
    }


# ---------------------------------------------------------------------------
# MCP server + tools
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "FieldNET",
    instructions=(
        "Read-only access to Lindsay FieldNET pivot data for this farm. Pivots are named like "
        "M-31, W-2, R-12. Angles are degrees clockwise from north (0 = north). Depths are inches, "
        "pressure psi, speed percent of full. Dates are YYYY-MM-DD in America/Los_Angeles. "
        + ("Connectors holding the write key can control pivots with pivot_control (and stop_pivot). "
           "FieldNET applies the whole control panel at once, so put ALL requested changes for a pivot "
           "in ONE pivot_control call; never split them across calls. Each call previews first and "
           "only sends when repeated with confirm=true and the preview_token. Always show the user "
           "the preview (including 'pivot_will') and get a clear yes before confirming."
           if MCP_WRITE_TOKEN else "Nothing here can control equipment.")
    ),
    stateless_http=True,
    json_response=True,
    # The SDK's DNS-rebinding guard only trusts localhost Host headers by default,
    # which returns 421 to any public hostname. The API key gates access instead.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


@mcp.tool()
async def list_pivots(status: str | None = None, watering_only: bool = False) -> list[dict[str, Any]]:
    """List every pivot with its current state (status, direction, angle, speed %, depth in, psi, water on).

    Args:
        status: optional filter, e.g. 'forward-wet', 'stopped', 'low-pressure-shutdown'.
        watering_only: if true, only pivots with water on.
    """
    pivots = await get_pivots(max_age_s=30)
    rows = [summarize_pivot(p) for p in pivots]
    if status:
        rows = [r for r in rows if (r["status"] or "") == status]
    if watering_only:
        rows = [r for r in rows if r["water_on"]]
    rows.sort(key=lambda r: r["name"] or "")
    return rows


@mcp.tool()
async def pivot_status(pivot: str, poll: bool = False) -> dict[str, Any]:
    """Current state of one pivot by name (e.g. 'W-2'): status, direction, angle, speed, depth, psi, service stop.

    FieldNET only refreshes a pivot's position and status when the panel reports
    in, so the cached reading can be minutes old. poll=true asks the panel for a
    fresh report first (like the Poll/refresh button in the app; takes ~5-45 s).
    Use it whenever the current angle or status matters."""
    p = await resolve_pivot(pivot)
    poll_result = None
    if poll:
        poll_result = await poll_pivot(p["id"])
    fresh = await get_pivots(max_age_s=0 if poll else 30)
    p = next((x for x in fresh if x["id"] == p["id"]), p)
    out = summarize_pivot(p)
    out["lat"] = p.get("latitude")
    out["lon"] = p.get("longitude")
    out["depth_at_full_speed_in"] = p.get("application_depth_at_full_speed")
    out["auto_reverse"] = p.get("is_auto_reverse_on")
    out["auto_restart"] = p.get("is_auto_restart_on")
    if poll_result is not None:
        out["poll"] = poll_result
    return out


@mcp.tool()
async def pivot_track(pivot: str, from_date: str | None = None, to_date: str | None = None) -> dict[str, Any]:
    """Position and pressure samples for a pivot over a date range, grouped into wet runs.

    Use this to see where laps started/stopped and which direction it ran.
    Defaults to the last 7 days. Dates are YYYY-MM-DD.
    """
    p = await resolve_pivot(pivot)
    start, end = _range(from_date, to_date, 7)
    s_iso, e_iso = _iso_bounds(start, end)
    samples = await api_get(f"/irrigation-systems/{p['id']}/pressure-position-report", {"from": s_iso, "to": e_iso})
    samples = [s for s in (samples or []) if s.get("position") is not None]
    for s in samples:
        s["pressure_psi"] = bar_to_psi(s.get("pressure"))
    runs = wet_runs(samples)
    return {
        "pivot": p.get("name"),
        "from": start.isoformat(),
        "to": end.isoformat(),
        "sample_count": len(samples),
        "wet_runs": [r for r in runs if r["hours"] >= 0.5 or r["ongoing"]],
        "latest": samples[-1] if samples else None,
    }


async def _applied_wedges(pivot_id: str, start: date, end: date) -> list[dict[str, Any]]:
    s_iso, e_iso = _iso_bounds(start, end)
    fc = await api_get(f"/irrigation-systems/{pivot_id}/applied-irrigation", {"from": s_iso, "to": e_iso, "use-season": "false"})
    return wedges_from_geojson(fc or {})


@mcp.tool()
async def applied_irrigation(pivot: str, from_date: str | None = None, to_date: str | None = None) -> dict[str, Any]:
    """Water applied per wedge of the circle over a date range (the 'Applied Irrigation' map as numbers).

    Returns wedges with from/to bearing, share of field, and depth in inches. Defaults to last 7 days.
    """
    p = await resolve_pivot(pivot)
    start, end = _range(from_date, to_date, 7)
    wedges = await _applied_wedges(p["id"], start, end)
    covered = sum(w["span_deg"] for w in wedges)
    avg = (sum(w["span_deg"] * (w["depth_in"] or 0) for w in wedges) / covered) if covered else 0
    return {
        "pivot": p.get("name"),
        "from": start.isoformat(),
        "to": end.isoformat(),
        "covered_pct": round(covered / 3.6, 1),
        "avg_depth_in_on_covered": round(avg, 2),
        "min_depth_in": min((w["depth_in"] or 0 for w in wedges), default=0),
        "max_depth_in": max((w["depth_in"] or 0 for w in wedges), default=0),
        "wedges": wedges,
    }


@mcp.tool()
async def plan_even_up(pivot: str, max_depth_per_pass_in: float = _programs.DEFAULT_MAX_DEPTH_IN,
                       from_date: str | None = None, to_date: str | None = None,
                       target_in: float | None = None, tolerance_in: float = 0.05,
                       restart_minutes: float = 5.0, poll: bool = False) -> dict[str, Any]:
    """PLAN ONLY (sends nothing): how to even up the water applied around a pivot's circle.

    Reads the Applied Irrigation wedges for a date range, the pivot's position and FieldNET's
    depth/circle-time calibration, and proposes position-based steps: direction, water on/off,
    depth per pass, and the angle each step ends at (use it as the service stop), with how long
    each takes, the clock time it should finish, and the depth every wedge ends up with.
    - max_depth_per_pass_in: the most the ground takes in one pass right now (the intake limit).
      It changes with soil, season and conditions, so ask the user each time; 0.3 if they don't say.
    - from_date/to_date: the applied-water range to even up (default: last 30 days).
    - target_in: depth to bring every wedge to (default: the wettest wedge).
    - poll=true asks the panel for a fresh position first (~5-45 s).
    Shortfalls under half a pass at 100% speed can't be helped without overwatering; the notes say so."""
    p = await resolve_pivot(pivot)
    start, end = _range(from_date, to_date, 30)
    raw = await _applied_wedges(p["id"], start, end)
    if poll:
        await poll_pivot(p["id"])
    fresh = await get_pivots(max_age_s=0 if poll else 30)
    p = next((x for x in fresh if x["id"] == p["id"]), p)
    ws = await ws_session()
    try:
        live = await live_status(ws, p["id"])
    finally:
        await ws.close()
    rcf, frt = live.get("rate_conversion_factor"), live.get("full_run_time")
    if not rcf or not frt:
        raise ValueError("FieldNET has no depth calibration or circle time for this pivot, so passes can't be timed.")

    status = str(p.get("operational_status") or "").lower()
    direction = str(p.get("direction") or "").lower()
    moving = direction in MOVING_PREFIXES and status.startswith(MOVING_PREFIXES)
    state = _programs.PivotState(
        angle=float(p.get("pivot_angle") or 0.0),
        direction=direction if moving else "stopped",
        depth_in=mm_to_in(p.get("application_depth")) if moving else None,
        water_on=bool(p.get("is_water_on")) and moving,
    )
    profile = _programs.FieldProfile(depth_full_in=rcf * IN_PER_M, circle_hours_full=frt / 3600.0,
                                     max_depth_in=max_depth_per_pass_in, restart_minutes=restart_minutes)
    # Plan on the exact millimetre figures FieldNET reports, not the rounded inches.
    wedges = [_programs.Wedge(w["from_deg"], w["to_deg"], (w["depth_mm"] / MM_PER_IN) if w.get("depth_mm") is not None
                              else (w["depth_in"] or 0.0)) for w in raw]
    plan = _programs.plan_even_up(wedges, state, profile, target_in=target_in, tolerance_in=tolerance_in)

    now = datetime.now(TZ)
    for st in plan["steps"]:
        st["service_stop_deg"] = st["end_deg"]
        st["done_by"] = (now + timedelta(hours=st["done_after_hours"])).strftime("%a %-I:%M %p")
    if plan["steps"]:
        plan["finish_by"] = plan["steps"][-1]["done_by"]
    plan["notes"].append("FieldNET reports applied depth in whole millimetres, so every wedge figure is ±0.02\".")
    return {
        "pivot": p.get("name"),
        "applied_from": start.isoformat(),
        "applied_to": end.isoformat(),
        "position_as_of": p.get("last_updated"),
        **plan,
        "sent_nothing": True,
        "to_run_by_hand": ("Each step is ONE pivot_control call with its direction, water_on, depth_in and "
                           "service_stop_deg = the step's end angle, sent when the previous step reaches its end "
                           "('flying': just before the angle, no stop; 'stop': after the service stop halts it)."),
    }


@mcp.tool()
async def daily_report(pivot: str, from_date: str | None = None, to_date: str | None = None) -> dict[str, Any]:
    """Daily hours run and acres irrigated for a pivot. Defaults to last 14 days.

    Note: pivots set up as hour counters report volume/flow as 0 (no flow rate configured).
    """
    p = await resolve_pivot(pivot)
    start, end = _range(from_date, to_date, 14)
    s_iso, e_iso = _iso_bounds(start, end)
    rows = await api_get(
        f"/irrigation-systems/{p['id']}/daily-report",
        {"from": s_iso, "to": e_iso, "timezone": str(TZ), "from-date": start.isoformat(), "to-date": end.isoformat()},
    )
    days = []
    for r in rows or []:
        days.append({
            "date": (r.get("date") or "")[:10],
            "hours_run": round(r.get("hours_run") or 0, 1),
            "acres_irrigated": round((r.get("area_applied") or 0) / M2_PER_AC, 1),
            "avg_depth_in": mm_to_in(r.get("average_depth")) if r.get("average_depth") else 0,
            "volume_ac_ft": r.get("volume_applied"),
        })
    return {
        "pivot": p.get("name"),
        "from": start.isoformat(),
        "to": end.isoformat(),
        "total_hours": round(sum(d["hours_run"] for d in days), 1),
        "days": days,
    }


@mcp.tool()
async def irrigation_overview(from_date: str | None = None, to_date: str | None = None, pivots: list[str] | None = None) -> list[dict[str, Any]]:
    """Hours run, irrigated acres, volume and depth per pivot over a range (the Irrigation Overview report).

    Defaults to last 30 days and all pivots. Pass a list of names to limit it (faster).
    """
    start, end = _range(from_date, to_date, 30)
    s_iso, e_iso = _iso_bounds(start, end)
    org = await org_id()
    all_p = await get_pivots(max_age_s=600)
    targets = all_p if not pivots else [await resolve_pivot(n) for n in pivots]
    sem = asyncio.Semaphore(8)

    async def one(p: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            try:
                r = await api_get(
                    f"/irrigation-systems/{org}/overview-report/{p['id']}",
                    {"from": s_iso, "to": e_iso, "from-date": start.isoformat(), "to-date": end.isoformat()},
                )
            except Exception as e:  # noqa: BLE001
                return {"pivot": p.get("name"), "error": str(e)[:120]}
            r = r or {}
            return {
                "pivot": p.get("name"),
                "hours_run": r.get("hours_run"),
                "irrigated_acres": round((r.get("irrigated_area") or r.get("area_applied") or 0) / M2_PER_AC, 1)
                if (r.get("irrigated_area") or r.get("area_applied")) else r.get("irrigated_area"),
                "volume_ac_ft": r.get("volume_applied"),
                "avg_flow_gpm": r.get("average_flow"),
                "depth_in": mm_to_in(r.get("depth")) if r.get("depth") else r.get("depth"),
                "raw": r,
            }

    rows = await asyncio.gather(*(one(p) for p in targets))
    return sorted(rows, key=lambda r: r.get("pivot") or "")


@mcp.tool()
async def pivot_history(pivot: str, hours: int = 48) -> dict[str, Any]:
    """Raw controller telemetry rows (status, position, rate, pressure, faults) for the last N hours."""
    p = await resolve_pivot(pivot)
    rows = await api_get(f"/irrigation-controllers/{p['id']}/history") or []
    cutoff = datetime.now(TZ) - timedelta(hours=hours)
    keep = []
    for r in rows:
        try:
            t = datetime.fromisoformat(r["timestamp"])
        except Exception:  # noqa: BLE001
            continue
        if t >= cutoff:
            keep.append({
                "time": r["timestamp"],
                "status": r.get("status"),
                "direction": r.get("direction"),
                "position_deg": r.get("position"),
                "rate_pct": pct(r.get("rate")),
                "pressure_psi": bar_to_psi(r.get("pressure")),
                "irrigating": r.get("is_irrigating"),
                "moving": r.get("is_moving"),
                "fault": r.get("fault_result"),
                "note": r.get("note"),
            })
    keep.sort(key=lambda r: r["time"])
    return {"pivot": p.get("name"), "hours": hours, "rows": keep[-500:]}


# ---------------------------------------------------------------------------
# Control (write) tools — only registered when MCP_WRITE_TOKEN is set
# ---------------------------------------------------------------------------
#
# How the web app controls a pivot: it opens the WebSocket, authenticates,
# subscribes to the pivot's "pivot-status", copies the current state into a
# view-model, changes the fields the user touched, and sends
#   {"command_type": "pivot-control-dashboard-apply", "payload": {...}}
# with the full view-model. We do exactly the same.
#
# Speed math (from the app):  rate is a 0.01–1 fraction of full speed.
#   circle_time_hours = full_run_time_s / 3600 / rate
#   depth_m           = rate_conversion_factor / rate
#
# Guardrails: a separate key (MCP_WRITE_TOKEN); every tool previews the change
# and does nothing until called again with confirm=true; every applied command
# is logged.

async def _raw_get(path: str) -> dict[str, Any]:
    """GET a FieldNET path and report what came back, errors included (for pivot_raw's look-arounds)."""
    try:
        body = await api_get(path)
        text = json.dumps(body, default=str)
        return {"status": 200, "body": body if len(text) <= 20_000 else text[:20_000] + "…"}
    except httpx.HTTPStatusError as e:
        return {"status": e.response.status_code, "body": e.response.text[:500]}
    except Exception as e:  # noqa: BLE001
        return {"status": None, "error": f"{type(e).__name__}: {e}"}


# FieldNET's own web app, whose public code shows how it makes calls this server doesn't know yet.
APP_URLS = ("https://app.myfieldnet.com/", "https://www.myfieldnet.com/", "https://myfieldnet.com/")
_SCRIPT = re.compile(r"""<(?:script[^>]+src|link[^>]+href)=["']([^"']+\.js[^"']*)["']""", re.I)
# Any quoted path to a JavaScript file (Vite "assets/EndGuns-a1B2c3.js", Angular "chunk-ABCD1234.js", "./x.js"…)
_JS_PATH = re.compile(r"""["'`]((?:\.{1,2}/|/)?(?:[\w@.-]+/)*[\w@.-]+\.m?js)(?:\?[^"'`]*)?["'`]""")
# Webpack's chunk map: "static/js/" + e + "." + {12:"a1b2c3d4", …}[e] + ".chunk.js"
_WEBPACK_MAP = re.compile(r"""(?:["'`]([\w./-]*)["'`]\s*\+\s*)?\w+\s*\+\s*["'`]([.-])["'`]\s*\+\s*\{([^{}]{4,40000})\}\[\w+\]\s*\+\s*["'`]((?:\.chunk)?\.m?js)["'`]""")
_PAIR = re.compile(r"""["']?([\w-]+)["']?\s*:\s*["']([0-9a-zA-Z_-]{5,})["']""")
_MENTION = re.compile(r"end[-_ ]?guns?", re.I)
# Where the app sends or handles its end gun commands (not the enum lines that only name them).
_FOCUS = re.compile(r"""\.Endgun(?:Apply|Poll|Status)\b(?!\s*=)|(?<![=:])\s*["'`]endgun-(?:apply|poll|status)["'`]""")
_app_code: dict[str, Any] = {"at": 0.0, "out": None}
# The app's JavaScript as last read (url, text), for fieldnet_app_search. Kept with _app_code (6 hours).
_app_js: dict[str, Any] = {"at": 0.0, "files": []}
# Searched in the app code on every pivot_raw (fieldnet_app_search does any other).
RAW_SEARCHES = (r"designed.?flow",)


def _script_urls(text: str, base: str, root: str | None = None) -> list[str]:
    """JavaScript files a page or bundle refers to, on the same site: script tags, module preloads, quoted .js
    paths (tried against the file's folder and the site root) and webpack chunk maps. Names with "gun" in
    them come first."""
    from urllib.parse import urljoin, urlsplit

    root = root or urljoin(base, "/")
    found = [urljoin(base, m) for m in _SCRIPT.findall(text)]
    for m in _JS_PATH.findall(text):
        found.append(urljoin(base, m))
        if not m.startswith((".", "/")):
            found.append(urljoin(root, m))
    for m in _WEBPACK_MAP.finditer(text):
        prefix, sep, body, suffix = m.groups()
        for k, h in _PAIR.findall(body):
            name = f"{prefix or ''}{k}{sep}{h}{suffix}"
            found += [urljoin(root, name), urljoin(base, name)]
    host = urlsplit(base).hostname or ""
    same = [u.split("?")[0] for u in found if (urlsplit(u).hostname or "") == host]
    same = list(dict.fromkeys(same))
    return sorted(same, key=lambda u: 0 if re.search(r"gun", u.rsplit("/", 1)[-1], re.I) else 1)


def _focus(js: str, file: str, room: int = 1800, limit: int = 12) -> list[dict[str, Any]]:
    """Wide snippets around each place the app sends or handles an end gun command."""
    out: list[dict[str, Any]] = []
    for m in _FOCUS.finditer(js):
        if out and m.start() < out[-1]["from"] + len(out[-1]["text"]) - room // 2:
            continue  # inside the last snippet
        start = max(0, m.start() - room)
        out.append({"file": file, "from": start, "match": m.group(0).strip(), "text": js[start:m.end() + room]})
        if len(out) >= limit:
            break
    return out


_MODEL = re.compile(r"""(?:mn|y)\(["']custom_endgun_tables["']""")
_WIRE = re.compile(r"""command_type""")


def _around(js: str, file: str, pattern: re.Pattern, before: int, after: int, limit: int) -> list[dict[str, Any]]:
    """Snippets with `before`/`after` characters around each match (for model and wire-format definitions)."""
    out: list[dict[str, Any]] = []
    for m in pattern.finditer(js):
        if out and m.start() < out[-1]["from"] + len(out[-1]["text"]):
            continue
        start = max(0, m.start() - before)
        out.append({"file": file, "from": start, "text": js[start:m.end() + after]})
        if len(out) >= limit:
            break
    return out


def _mentions(js: str, file: str, room: int = 220) -> list[dict[str, Any]]:
    """Snippets around each end gun mention, merged when they overlap."""
    out: list[dict[str, Any]] = []
    last_end = -1
    for m in _MENTION.finditer(js):
        start, end = max(0, m.start() - room), min(len(js), m.end() + room)
        if out and start <= last_end:
            out[-1]["text"] = js[out[-1]["from"]:end]
        else:
            out.append({"file": file, "from": start, "text": js[start:end]})
        last_end = end
    return out


async def _app_code_mentions(max_files: int = 250, max_hits: int = 80, max_bytes: int = 80_000_000) -> dict[str, Any]:
    """Search FieldNET's web app code for end gun calls. Cached for 6 hours; read only. Lists the files it
    read, so an empty result can be told apart from a search that never reached the right code."""
    if _app_code["out"] is not None and time.time() - _app_code["at"] < 6 * 3600:
        return _app_code["out"]
    out: dict[str, Any] = {"pages": {}, "files": [], "focus": [], "models": [], "wire": [], "hits": [], "missing": 0}
    texts: list[tuple[str, str]] = []
    read_bytes = 0
    async with httpx.AsyncClient(timeout=30, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 fieldnet-mcp"}) as c:
        for url in APP_URLS:
            try:
                r = await c.get(url)
            except Exception as e:  # noqa: BLE001
                out["pages"][url] = f"{type(e).__name__}: {e}"[:200]
                continue
            out["pages"][url] = {"status": r.status_code, "final": str(r.url), "bytes": len(r.content)}
            if r.status_code != 200:
                continue
            root = str(r.url).split("#")[0]
            queue, seen = _script_urls(r.text, root, root), set()
            while queue and len(out["files"]) < max_files and read_bytes < max_bytes:
                f = queue.pop(0)
                if f in seen:
                    continue
                seen.add(f)
                try:
                    resp = await c.get(f)
                except Exception:  # noqa: BLE001
                    continue
                if resp.status_code != 200 or "html" in resp.headers.get("content-type", ""):
                    out["missing"] += 1
                    continue
                js = resp.text
                read_bytes += len(js)
                texts.append((f, js))
                hits = _mentions(js, f)
                out["files"].append({"url": f, "bytes": len(js), "hits": len(hits)})
                out["hits"].extend(hits)
                out["focus"].extend(_focus(js, f))
                # The end gun apply form's field list (it's defined just before custom_endgun_tables) and how
                # the app wraps websocket commands.
                out["models"].extend(_around(js, f, _MODEL, 3500, 400, 6))
                out["wire"].extend(_around(js, f, _WIRE, 700, 500, 6))
                queue.extend(u for u in _script_urls(js, f, root) if u not in seen)
            if out["files"]:
                break
    out["hits_total"] = len(out["hits"])
    out["hits"] = out["hits"][:max_hits]
    out["focus"] = out["focus"][:24]
    out["models"] = out["models"][:6]
    out["wire"] = out["wire"][:6]
    out["bytes_read"] = read_bytes
    _app_code.update(at=time.time(), out=out)
    _app_js.update(at=time.time(), files=texts)
    return out


def app_search(files: list[tuple[str, str]], pattern: str, room: int = 400, limit: int = 30) -> list[dict[str, Any]]:
    """Snippets around each match of `pattern` (a regular expression, any case) in the app's code."""
    rx = re.compile(pattern, re.I)
    out: list[dict[str, Any]] = []
    for url, js in files:
        for m in rx.finditer(js):
            if out and out[-1]["file"] == url and m.start() < out[-1]["from"] + len(out[-1]["text"]):
                continue  # inside the last snippet
            start = max(0, m.start() - room)
            out.append({"file": url, "from": start, "match": m.group(0), "text": js[start:m.end() + room]})
            if len(out) >= limit:
                return out
    return out


@mcp.tool()
async def pivot_raw(pivot: str) -> dict[str, Any]:
    """Everything FieldNET says about one pivot, unprocessed: its record in the controller list, its live
    panel status, what a few related FieldNET paths answer (its end gun tables included), and the places
    in FieldNET's own web app code that mention end guns. Read only. For working out settings this
    server doesn't handle yet (e.g. how the end gun is switched)."""
    p = await resolve_pivot(pivot)
    eid = p["id"]
    out: dict[str, Any] = {"pivot": p.get("name"), "controller": p}
    try:
        ws = await ws_session()
        try:
            out["live"] = await live_status(ws, eid)
            # The end gun status FieldNET's app builds its endgun-apply from (subscribe only; nothing sent to the panel).
            try:
                await ws.send(json.dumps({"command_type": "subscribe", "id": eid, "event_type": "endgun-status"}))
                msg = await ws_wait(ws, lambda m: m.get("event_type") == "endgun-status"
                                    and ((m.get("payload") or {}).get("id") in (eid, None)), 8.0)
                out["endgun_status"] = msg["payload"] if msg else None
            except Exception as e:  # noqa: BLE001
                out["endgun_status_error"] = f"{type(e).__name__}: {e}"
            # The panel settings FieldNET's Settings screen shows (Designed Flow in L/s, run time…).
            try:
                await ws.send(json.dumps({"command_type": "subscribe", "id": eid, "event_type": SETTINGS_EVENT}))
                msg = await ws_wait(ws, lambda m: m.get("event_type") == SETTINGS_EVENT
                                    and ((m.get("payload") or {}).get("id") in (eid, None)), 6.0)
                out["settings"] = msg["payload"] if msg else None
            except Exception as e:  # noqa: BLE001
                out["settings_error"] = f"{type(e).__name__}: {e}"
        finally:
            await ws.close()
    except Exception as e:  # noqa: BLE001
        out["live_error"] = f"{type(e).__name__}: {e}"
    paths = [f"/irrigation-controllers/{eid}", f"/irrigation-controllers/{eid}/settings"]
    for n in (1, 2):  # FieldNET's app reads end gun tables at /irrigation-controllers/{id}/endguns/{n}/tables/{table}
        tid = (out.get("live") or {}).get(f"endgun_{n}_table_id")
        if tid:
            paths.append(f"/irrigation-controllers/{eid}/endguns/{n}/tables/{tid}")
    out["paths"] = {path: await _raw_get(path) for path in dict.fromkeys(paths)}
    try:
        out["app_code"] = await _app_code_mentions()
        # Where FieldNET's screens get settings this server doesn't read yet (the pivot's Designed Flow).
        out["app_search"] = {p: app_search(_app_js["files"], p, 900, 12) for p in RAW_SEARCHES}
    except Exception as e:  # noqa: BLE001
        out["app_code"] = {"error": f"{type(e).__name__}: {e}"}
    return out


@mcp.tool()
async def fieldnet_app_search(pattern: str, room: int = 400) -> dict[str, Any]:
    """Search FieldNET's own web app code (public JavaScript) for a word or regular expression, any case, and
    return the code around each match (at most 30), e.g. "designed.?flow" to find which field or call a
    setting on the app's screens comes from. Read only; the code is read at most every 6 hours."""
    if not pattern or len(pattern) > 100:
        return {"error": "Give a pattern of 1 to 100 characters."}
    try:
        re.compile(pattern)
    except re.error as e:
        return {"error": f"That pattern isn't a regular expression: {e}"}
    if not _app_js["files"] or time.time() - _app_js["at"] > 6 * 3600:
        _app_code.update(at=0.0, out=None)
        await _app_code_mentions()
    hits = app_search(_app_js["files"], pattern, max(50, min(int(room), 3000)))
    return {"pattern": pattern, "files_searched": len(_app_js["files"]), "hits": hits}


DIRECTION_KEYS = ("forward", "reverse", "stopped")


def _control_changes(direction: str | None = None, water_on: bool | None = None,
                     service_stop_deg: float | None = None, clear_service_stop: bool = False,
                     service_stop_repeat: bool | None = None, auto_reverse: bool | None = None,
                     auto_restart: bool | None = None, accessory_1: bool | None = None) -> dict[str, Any]:
    """Panel payload changes from control arguments (pivot_control and the dashboard's endpoint)."""
    ch: dict[str, Any] = {}
    if direction is not None:
        d = str(direction).strip().lower()
        if d not in DIRECTION_KEYS:
            raise ValueError("direction must be 'forward', 'reverse' or 'stopped'")
        ch["direction_key"] = d
    if water_on is not None:
        ch["water_on"] = bool(water_on)
    if clear_service_stop and service_stop_deg is not None:
        raise ValueError("Give service_stop_deg or clear_service_stop, not both.")
    if clear_service_stop:
        ch["service_stop_angle"] = None
    elif service_stop_deg is not None:
        ch["service_stop_angle"] = float(service_stop_deg) % 360
    if service_stop_repeat is not None:
        ch["service_stop_repeat_on"] = bool(service_stop_repeat)
    if auto_reverse is not None:
        ch["auto_reverse_on"] = bool(auto_reverse)
    if auto_restart is not None:
        ch["auto_restart_on"] = bool(auto_restart)
    if accessory_1 is not None:
        ch["aux_1_on"] = bool(accessory_1)
    return ch
IN_PER_M = 39.3701


def _presented_key(ctx: Context | None) -> str:
    try:
        req = ctx.request_context.request  # type: ignore[union-attr]
        return (req.headers.get("x-api-key")
                or req.headers.get("authorization", "").removeprefix("Bearer ").strip()
                or req.query_params.get("key", ""))
    except Exception:  # noqa: BLE001
        return ""


def _require_write(ctx: Context | None) -> None:
    if not MCP_WRITE_TOKEN:
        raise PermissionError("Control tools are disabled on this server (MCP_WRITE_TOKEN not set).")
    if _presented_key(ctx) != MCP_WRITE_TOKEN:
        raise PermissionError("This connector only has read access. Control requires the write key.")


async def ws_session(timeout: float = 15.0):
    """Open, authenticate and return a websocket connection to FieldNET."""
    tok = await tokens.access_token(_http)
    ws = await websockets.connect(WS_URL, open_timeout=timeout, close_timeout=5)
    await ws.send(json.dumps({"command_type": "auth-request", "token": tok, "organization_id": await org_id()}))
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.time())))
        if msg.get("event_type") == "auth-result":
            if msg.get("payload") == "success":
                return ws
            await ws.close()
            raise RuntimeError(f"FieldNET websocket auth failed: {msg}")
    await ws.close()
    raise TimeoutError("FieldNET websocket auth timed out")


async def ws_wait(ws, predicate, timeout: float):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.time()))
        except asyncio.TimeoutError:
            break
        try:
            msg = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        if predicate(msg):
            return msg
    return None


async def live_status(ws, equipment_id: str, timeout: float = 10.0) -> dict[str, Any]:
    await ws.send(json.dumps({"command_type": "subscribe", "id": equipment_id, "event_type": "pivot-status"}))
    msg = await ws_wait(ws, lambda m: m.get("event_type") == "pivot-status"
                        and (m.get("payload") or {}).get("id") == equipment_id, timeout)
    if not msg:
        raise TimeoutError("No pivot-status received for this pivot (is the RTU online?)")
    return msg["payload"]


POLL_TOPIC = "pivot-control-dashboard-poll"
APPLY_TOPIC = "pivot-control-dashboard-apply"
FINAL_CMD_STATES = ("successful", "failure", "waiting-for-online-status")


async def ws_command_status(ws, equipment_id: str, kind: str, topic: str, timeout: float) -> dict[str, Any] | None:
    """Wait for the final status of a poll/apply command.

    FieldNET reports progress as {event_type: 'poll-event'|'apply-event',
    payload: {equipment_id, event_type: <topic>, status, progress}} with status
    in-progress -> successful / failure / waiting-for-online-status."""
    last: dict[str, Any] | None = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = await ws_wait(ws, lambda m: m.get("event_type") == kind
                            and (m.get("payload") or {}).get("equipment_id") == equipment_id
                            and (m.get("payload") or {}).get("event_type") == topic,
                            max(0.1, deadline - time.time()))
        if not msg:
            break
        last = msg["payload"]
        if (last.get("status") or "") in FINAL_CMD_STATES:
            return last
    return last


# ---------------------------------------------------------------------------
# End guns: switched with their own command, not the control panel's apply.
# Found in FieldNET's web app (nextgen.myfieldnet.com, the "app-endgun-command"
# component): it reads the pivot's "endgun-status", copies it into an apply form
# (equipment_id, endgun_1..4_active_table with 1 where the status has none,
# endgun_1..4_enabled) and sends {command_type: "endgun-apply", payload: form}.
# Results come back on the "endgun-apply" topic. Series 700 panels use a
# different command, so only pivot-control panels are handled here.
# ---------------------------------------------------------------------------

ENDGUN_APPLY = "endgun-apply"
ENDGUN_POLL = "endgun-poll"
ENDGUNS = (1, 2, 3, 4)


async def endgun_status(ws, equipment_id: str, timeout: float = 8.0) -> dict[str, Any]:
    """The pivot's end gun status (enabled flags and active tables), as FieldNET's app reads it."""
    await ws.send(json.dumps({"command_type": "subscribe", "id": equipment_id, "event_type": "endgun-status"}))
    msg = await ws_wait(ws, lambda m: m.get("event_type") == "endgun-status"
                        and (m.get("payload") or {}).get("equipment_id", equipment_id) == equipment_id, timeout)
    if not msg:
        raise TimeoutError("No end gun status from FieldNET for this pivot.")
    return msg["payload"]


async def ws_topic_status(ws, equipment_id: str, topic: str, timeout: float) -> dict[str, Any] | None:
    """Final status of a command on `topic`, whatever the event's own name (endgun-apply's isn't documented)."""
    last: dict[str, Any] | None = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = await ws_wait(ws, lambda m: isinstance(m.get("payload"), dict)
                            and m["payload"].get("equipment_id") == equipment_id
                            and m["payload"].get("event_type") == topic and "status" in m["payload"],
                            max(0.1, deadline - time.time()))
        if not msg:
            break
        last = msg["payload"]
        if (last.get("status") or "") in FINAL_CMD_STATES:
            return last
    return last


def endgun_args(status: dict[str, Any], equipment_id: str, enable: dict[int, bool]) -> dict[str, Any]:
    """The apply form FieldNET's app sends, from the end gun status, with `enable` changed."""
    args: dict[str, Any] = {"equipment_id": status.get("equipment_id") or equipment_id}
    for n in ENDGUNS:
        t = status.get(f"endgun_{n}_active_table")
        args[f"endgun_{n}_active_table"] = t if t is not None else 1  # the app's `?? 1`
    for n in ENDGUNS:
        args[f"endgun_{n}_enabled"] = status.get(f"endgun_{n}_enabled")
    for n, on in enable.items():
        args[f"endgun_{n}_enabled"] = bool(on)
    return args


def _endguns(d: dict[str, Any]) -> dict[str, bool]:
    return {f"endgun_{n}_enabled": d[f"endgun_{n}_enabled"] for n in ENDGUNS if d.get(f"endgun_{n}_enabled") is not None}


async def _endgun_apply(ctx: Context | None, pivot: str, endgun: int, enabled: bool, confirm: bool,
                        preview_token: str | None = None, poll: bool = True, source: str | None = None,
                        who: str = "", authorized: bool = False) -> dict[str, Any]:
    """Turn one end gun on (it sprays in its table's areas) or off, previewed then sent, like _apply.
    Everything else in the end gun form is sent back as FieldNET has it."""
    if not authorized:
        _require_write(ctx)
    src = source or "claude"
    by = who if authorized else "Claude"
    if endgun not in ENDGUNS:
        raise ValueError("endgun must be 1 to 4.")
    p = await resolve_pivot(pivot)
    eid, name = p["id"], p.get("name")
    ws = await ws_session()
    try:
        poll_result = None
        if poll:
            try:
                await ws.send(json.dumps({"command_type": "subscribe", "id": eid, "event_type": ENDGUN_POLL}))
                await ws.send(json.dumps({"command_type": ENDGUN_POLL, "payload": {"equipment_id": eid}}))
                st = await ws_topic_status(ws, eid, ENDGUN_POLL, 45.0)
                poll_result = {"status": (st or {}).get("status") or "no-response"}
            except Exception as e:  # noqa: BLE001 - a fresh reading is nice to have, not required
                poll_result = {"status": f"error: {type(e).__name__}"}
        live = await live_status(ws, eid)
        if (live.get("pivot_type") or p.get("subtype")) != "pivot-control":
            return {"pivot": name, "applied": False, "error": "End gun control isn't supported for this panel type yet."}
        if not live.get("rtu_online"):
            return {"pivot": name, "applied": False, "error": "RTU is offline; command would not be delivered."}
        status = await endgun_status(ws, eid)
        cur = status.get(f"endgun_{endgun}_enabled")
        if cur is None:
            return {"pivot": name, "applied": False, "error": f"{name} has no end gun {endgun}."}
        args = endgun_args(status, eid, {endgun: enabled})
        token = _payload_token(args)
        key = f"endgun_{endgun}_enabled"
        diff = {key: {"from": cur, "to": bool(enabled)}} if bool(cur) != bool(enabled) else {}
        summary = {"poll": poll_result, "endgun": endgun, "final_settings": _endguns(args),
                   "pivot_will": f"END GUN {endgun} {'ON (sprays in its areas)' if enabled else 'OFF'}"}
        if not confirm or preview_token != token:
            out = {"pivot": name, "applied": False, "preview": True, "current": _endguns(status), "would_change": diff,
                   **summary, "preview_token": token,
                   "next_step": "Show this to the user. If they approve, call again with confirm=true and this preview_token."}
            if confirm and preview_token != token:
                out["note"] = "Not sent: the end gun settings changed since the preview. This is a fresh preview."
            return out
        if not diff:
            return {"pivot": name, "applied": False, "no_change": True, "note": "No change from current state.",
                    "current": _endguns(status), **summary}
        print(f"CONTROL {datetime.now(TZ).isoformat(timespec='seconds')} {name} [{src}{f': {by}' if by else ''}] "
              f"{json.dumps(diff)}", flush=True)
        await ws.send(json.dumps({"command_type": "subscribe", "id": eid, "event_type": ENDGUN_APPLY}))
        await ws.send(json.dumps({"command_type": ENDGUN_APPLY, "payload": args}))
        ack = await ws_topic_status(ws, eid, ENDGUN_APPLY, 45.0)
        ack_status = (ack or {}).get("status") or "no-response"
        result: dict[str, Any] = {"pivot": name, "applied": ack_status == "successful", "sent": True,
                                  "panel_ack": ack_status, "changed": diff, "current": _endguns(status), **summary}
        if ack_status == "failure":
            result["error"] = "The panel reported the end gun change FAILED."
        elif ack_status == "waiting-for-online-status":
            result["note"] = "Queued: the panel is offline; FieldNET will deliver it when it reconnects."
        elif ack_status != "successful":
            result["note"] = "Sent, but no final acknowledgement from the panel within 45 s."
        try:
            now = await endgun_status(ws, eid, timeout=8.0)
            result["now"] = _endguns(now)
            if ack_status not in ("successful", "failure") and now.get(key) == bool(enabled):
                result["applied"] = True  # FieldNET already shows it
        except Exception:  # noqa: BLE001
            pass
        if PIVOT_LOG:
            await PIVOT_LOG.record_command(pivot_id=eid, pivot_name=name, source=src, who=by or None, diff=diff,
                                           after=_endguns(args), ack=ack_status, angle=live.get("current_angle"))
        return result
    finally:
        await ws.close()


async def ws_poll(ws, equipment_id: str, timeout: float = 45.0) -> dict[str, Any]:
    """Ask the panel for a fresh report (the app's Poll button)."""
    await ws.send(json.dumps({"command_type": "subscribe", "id": equipment_id, "event_type": POLL_TOPIC}))
    await ws.send(json.dumps({"command_type": POLL_TOPIC, "payload": {"equipment_id": equipment_id}}))
    st = await ws_command_status(ws, equipment_id, "poll-event", POLL_TOPIC, timeout)
    status = (st or {}).get("status") or "no-response"
    return {"status": status, "fresh": status == "successful",
            "at": datetime.now(TZ).isoformat(timespec="seconds")}


async def poll_pivot(equipment_id: str, timeout: float = 45.0) -> dict[str, Any]:
    ws = await ws_session()
    try:
        return await ws_poll(ws, equipment_id, timeout)
    finally:
        await ws.close()


def _rate_from(status: dict[str, Any], speed_pct: float | None, depth_in: float | None, hours: float | None) -> float | None:
    given = [v is not None for v in (speed_pct, depth_in, hours)]
    if sum(given) == 0:
        return None
    if sum(given) > 1:
        raise ValueError("Give only one of speed_pct, depth_in or hours.")
    if speed_pct is not None:
        rate = speed_pct / 100.0
    elif depth_in is not None:
        rcf = status.get("rate_conversion_factor")
        if not rcf:
            raise ValueError("This pivot has no depth calibration (rate_conversion_factor); use speed_pct.")
        rate = rcf / (depth_in / IN_PER_M)
    else:
        frt = status.get("full_run_time")
        if not frt:
            raise ValueError("This pivot has no full-circle time; use speed_pct.")
        rate = (frt / 3600.0) / hours  # type: ignore[operator]
    return max(0.01, min(1.0, round(rate, 4)))


def _describe(status: dict[str, Any], rate: float | None = None) -> dict[str, Any]:
    r = status.get("rate") if rate is None else rate
    rcf, frt = status.get("rate_conversion_factor"), status.get("full_run_time")
    return {
        "direction_key": status.get("direction_key"),
        "status": status.get("operational_status"),
        "angle_deg": status.get("current_angle"),
        "water_on": status.get("water_on"),
        "speed_pct": pct(r),
        "depth_in": round(rcf / r * IN_PER_M, 2) if (rcf and r) else None,
        "circle_hours": round(frt / 3600.0 / r, 1) if (frt and r) else None,
        "service_stop_deg": status.get("service_stop"),
        "service_stop_repeat": status.get("service_stop_repeat_on"),
        "plan_id": status.get("current_plan_id"),
        "auto_reverse": status.get("auto_reverse_on"),
        "auto_restart": status.get("auto_restart_on"),
        "accessory_1": status.get("accessory_1_on"),
        "endgun_1_enabled": status.get("endgun_1_enabled"),
        "endgun_2_enabled": status.get("endgun_2_enabled"),
        "endgun_1_on": status.get("endgun_1_on"),
        "endgun_2_on": status.get("endgun_2_on"),
        "rtu_online": status.get("rtu_online"),
    }


async def _plan_id_for(equipment_id: str, plan: str | None) -> str | None:
    """Resolve a plan name (or 'manual') to its id."""
    if plan is None:
        return None
    if plan.strip().lower() in ("manual", "manual mode", "none", ""):
        return None
    plans = await api_get(f"/irrigation-controllers/{equipment_id}/plans") or []
    if isinstance(plans, dict):
        plans = plans.get("items", [])
    for p in plans:
        if (p.get("name") or "").strip().lower() == plan.strip().lower() or p.get("id") == plan:
            return p["id"]
    names = ", ".join(p.get("name") or "?" for p in plans)
    raise ValueError(f"No plan named '{plan}' on this pivot. Plans: {names or '(none)'}")


MOVING_PREFIXES = ("forward", "reverse")


def _effective_direction(status: dict[str, Any]) -> str:
    """The direction the pivot is actually doing right now.

    FieldNET keeps reporting the last commanded direction_key after a fault or
    shutdown (e.g. 'forward' while in low-pressure-shutdown). Re-sending that
    stale value restarts the pivot, so anything not visibly moving counts as
    'stopped'."""
    op = (status.get("operational_status") or "").lower()
    d = (status.get("direction_key") or "").lower()
    if op.startswith(MOVING_PREFIXES) and d in MOVING_PREFIXES:
        return d
    return "stopped"


def _payload_token(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:10]


async def _apply(ctx: Context | None, pivot: str, changes: dict[str, Any], confirm: bool,
                 preview_token: str | None = None, poll: bool = True,
                 speed_pct: float | None = None, depth_in: float | None = None, hours: float | None = None,
                 plan: str | None = None, internal: bool = False, send: bool = True,
                 verify: "Callable[[dict[str, Any]], str | None] | None" = None,
                 source: str | None = None, who: str = "", authorized: bool = False) -> dict[str, Any]:
    """Build ONE complete control-panel payload and (on confirm) send it once.

    FieldNET applies the whole panel at once, so every field is sent every
    time. Fields not given are carried over from the live state, except
    direction, which defaults to what the pivot is actually doing (stopped
    unless it is visibly moving).

    internal=True is ONLY for the pump group watcher (watcher.py) and the program
    engine (engine.py): it skips the connector key check and the human preview
    step, because a person already approved these settings when they set the
    group live or armed the program. send=False builds and checks everything but
    sends nothing (practice). verify(final_settings) returns a reason when what
    FieldNET would apply doesn't match what was meant; then nothing is sent.

    authorized=True is for the dashboard's control endpoint (api_pivot_control): it
    checked the dashboard's key itself, and keeps the preview/confirm step.

    Chemigation (aux 1, the chemical pumps) only runs with the pivot running wet:
    asking for it otherwise is refused, and a command that leaves the pivot stopped
    or dry turns it off (the preview says so).

    Every command sent is written to the pivot log (pivotlog.py) with its source:
    'pump-group' (who = the group), 'program' (the program's name is looked up),
    'portal' (who = the person) or, for the FieldNET Control connector, 'claude'."""
    src = source or ("pump-group" if internal else "claude")
    by = who if (internal or authorized) else "Claude"
    if not internal and not authorized:
        _require_write(ctx)
    p = await resolve_pivot(pivot)
    eid = p["id"]
    ws = await ws_session()
    try:
        poll_result = await ws_poll(ws, eid) if poll else None
        status = await live_status(ws, eid)
        rate = _rate_from(status, speed_pct, depth_in, hours)
        if plan is not None:
            changes["plan_id"] = await _plan_id_for(eid, plan)
        if rate is not None:
            changes["rate"] = rate
        eff_dir = _effective_direction(status)
        payload = {
            "equipment_id": eid,
            "direction_key": eff_dir,
            "plan_id": status.get("current_plan_id"),
            "aux_1_on": status.get("accessory_1_on"),
            "chem_stop": status.get("chem_stop"),
            "auto_restart_on": status.get("auto_restart_on"),
            "auto_reverse_on": status.get("auto_reverse_on"),
            "service_stop_angle": status.get("service_stop"),
            "service_stop_repeat_on": status.get("service_stop_repeat_on"),
            "water_on": status.get("water_on"),
            "rate": status.get("rate"),
        }
        before = _describe(dict(status, direction_key=eff_dir))
        payload.update(changes)
        notes: list[str] = []
        if payload.get("aux_1_on") and not (payload["direction_key"] in MOVING_PREFIXES and payload["water_on"]):
            if changes.get("aux_1_on"):
                return {"pivot": p["name"], "applied": False, "current": before,
                        "error": "Chemigation (aux 1) can only be on while the pivot runs wet."}
            payload["aux_1_on"] = False
            notes.append("Chemigation (aux 1) turns off: the pivot won't be running wet.")
        after_status = dict(status, **{
            "direction_key": payload["direction_key"], "water_on": payload["water_on"], "rate": payload["rate"],
            "service_stop": payload["service_stop_angle"], "service_stop_repeat_on": payload["service_stop_repeat_on"],
            "current_plan_id": payload["plan_id"], "auto_reverse_on": payload["auto_reverse_on"],
            "auto_restart_on": payload["auto_restart_on"], "accessory_1_on": payload["aux_1_on"],
        })
        after = _describe(after_status)
        diff = {k: {"from": before[k], "to": after[k]} for k in after if before.get(k) != after.get(k)
                and k not in ("status", "angle_deg", "rtu_online")}
        token = _payload_token(payload)
        will_move = payload["direction_key"] in MOVING_PREFIXES
        summary = {
            "poll": poll_result,
            "pivot_will": (f"RUN {payload['direction_key'].upper()}, water {'ON' if payload['water_on'] else 'OFF'}"
                           if will_move else "BE STOPPED"),
            "final_settings": after,
            **({"notes": notes} if notes else {}),
        }
        if not status.get("rtu_online"):
            return {"pivot": p["name"], "applied": False, "error": "RTU is offline; command would not be delivered.", "current": before}
        if verify is not None:
            mismatch = verify(after)
            if mismatch:
                return {"pivot": p["name"], "applied": False, "mismatch": mismatch, "current": before,
                        "would_change": diff, **summary}
        if internal and not send:
            return {"pivot": p["name"], "applied": False, "preview": True, "current": before,
                    "would_change": diff, **summary}
        if not internal and (not confirm or preview_token != token):
            out = {"pivot": p["name"], "applied": False, "preview": True, "current": before,
                   "would_change": diff, **summary, "preview_token": token,
                   "next_step": "Show this to the user. If they approve, call again with the same arguments, "
                                "confirm=true and this preview_token. Everything is sent in one apply."}
            if confirm and preview_token != token:
                out["note"] = ("Not sent: no preview_token, or the pivot's state changed since the preview. "
                               "This is a fresh preview; confirm again with its token.")
            return out
        if not diff:
            return {"pivot": p["name"], "applied": False, "no_change": True, "note": "No change from current state.",
                    "current": before, **summary}
        print(f"CONTROL {datetime.now(TZ).isoformat(timespec='seconds')} {p['name']} "
              f"[{src}{f': {by}' if by else ''}] {json.dumps(diff)}", flush=True)
        await ws.send(json.dumps({"command_type": "subscribe", "id": eid, "event_type": APPLY_TOPIC}))
        await ws.send(json.dumps({"command_type": APPLY_TOPIC, "payload": payload}))
        ack = await ws_command_status(ws, eid, "apply-event", APPLY_TOPIC, 45.0)
        ack_status = (ack or {}).get("status") or "no-response"
        result: dict[str, Any] = {"pivot": p["name"], "applied": ack_status == "successful",
                                  "sent": True, "panel_ack": ack_status, "changed": diff, **summary}
        if ack_status == "failure":
            result["error"] = "The panel reported the apply FAILED."
        elif ack_status == "waiting-for-online-status":
            result["note"] = "Queued: the panel is offline; FieldNET will deliver it when it reconnects."
        elif ack_status != "successful":
            result["note"] = "Sent, but no final acknowledgement from the panel within 45 s; check status with poll=true."
        if PIVOT_LOG:
            await PIVOT_LOG.record_command(pivot_id=eid, pivot_name=p["name"], source=src, who=by or None, diff=diff,
                                           after=after, ack=ack_status, plan_name=plan, angle=status.get("current_angle"))
        try:
            fresh = await live_status(ws, eid, timeout=8.0)
            result["now"] = _describe(fresh)
        except Exception:  # noqa: BLE001
            pass
        return result
    finally:
        await ws.close()


if MCP_WRITE_TOKEN:

    @mcp.tool()
    async def pivot_control_preview(pivot: str, ctx: Context, poll: bool = True) -> dict[str, Any]:
        """Show a pivot's current control settings (direction, water, speed %, depth, circle hours, service stop, plan, toggles).
        Polls the panel first for a fresh reading unless poll=false."""
        _require_write(ctx)
        p = await resolve_pivot(pivot)
        ws = await ws_session()
        try:
            poll_result = await ws_poll(ws, p["id"]) if poll else None
            st = await live_status(ws, p["id"])
        finally:
            await ws.close()
        cur = _describe(dict(st, direction_key=_effective_direction(st)))
        cur["last_commanded_direction"] = st.get("direction_key")
        return {"pivot": p["name"], "poll": poll_result, "current": cur}

    @mcp.tool()
    async def pivot_control(pivot: str,
                            direction: str | None = None,
                            water_on: bool | None = None,
                            speed_pct: float | None = None,
                            depth_in: float | None = None,
                            hours: float | None = None,
                            service_stop_deg: float | None = None,
                            clear_service_stop: bool = False,
                            service_stop_repeat: bool | None = None,
                            plan: str | None = None,
                            auto_reverse: bool | None = None,
                            auto_restart: bool | None = None,
                            accessory_1: bool | None = None,
                            confirm: bool = False,
                            preview_token: str | None = None,
                            ctx: Context = None) -> dict[str, Any]:  # type: ignore[assignment]
        """Set ALL desired pivot controls in ONE command, like the FieldNET control panel's Apply.

        Put every change in a single call (e.g. direction='reverse', water_on=false,
        speed_pct=90, service_stop_deg=260). Never split changes across calls:
        FieldNET applies the whole panel each time.
        - direction: 'forward', 'reverse' or 'stopped'. If omitted, the pivot keeps
          doing what it is doing now (a stopped or faulted pivot stays stopped).
        - speed: give ONE of speed_pct (1-100), depth_in (inches per pass) or hours (per circle).
        - service_stop_deg sets the stop angle; clear_service_stop=true removes it.
        - plan: saved plan name, or 'manual'.
        Unspecified settings are kept. First call returns a preview and a
        preview_token; after the user approves, call again with the same
        arguments plus confirm=true and that preview_token."""
        ch = _control_changes(direction, water_on, service_stop_deg, clear_service_stop, service_stop_repeat,
                              auto_reverse, auto_restart, accessory_1)
        if not ch and plan is None and all(v is None for v in (speed_pct, depth_in, hours)):
            raise ValueError("No changes given.")
        return await _apply(ctx, pivot, ch, confirm, preview_token,
                            speed_pct=speed_pct, depth_in=depth_in, hours=hours, plan=plan)

    @mcp.tool()
    async def endgun_control(pivot: str, endgun: int, enabled: bool, confirm: bool = False,
                             preview_token: str | None = None, ctx: Context = None) -> dict[str, Any]:  # type: ignore[assignment]
        """Turn a pivot's end gun on (it sprays in the areas of its end gun table) or off. endgun is 1 or 2.
        Previews first; confirm=true with the preview_token to send. Separate from pivot_control: FieldNET
        switches end guns with their own command."""
        return await _endgun_apply(ctx, pivot, int(endgun), bool(enabled), confirm, preview_token)

    @mcp.tool()
    async def stop_pivot(pivot: str, confirm: bool = False, preview_token: str | None = None,
                         ctx: Context = None) -> dict[str, Any]:  # type: ignore[assignment]
        """Stop a pivot (direction 'stopped'), leaving other settings as they are. Previews first;
        confirm=true with the preview_token to send."""
        return await _apply(ctx, pivot, {"direction_key": "stopped"}, confirm, preview_token)

    @mcp.tool()
    async def list_plans(pivot: str, ctx: Context) -> list[dict[str, Any]]:
        """List the saved plans on a pivot (names you can pass to pivot_control's plan)."""
        _require_write(ctx)
        p = await resolve_pivot(pivot)
        plans = await api_get(f"/irrigation-controllers/{p['id']}/plans") or []
        if isinstance(plans, dict):
            plans = plans.get("items", [])
        return [{"name": x.get("name"), "type": x.get("plan_type"), "id": x.get("id")} for x in plans]


# ---------------------------------------------------------------------------
# Pump group fallback watcher (off unless WATCHER_ENABLED=1; see watcher.py)
# ---------------------------------------------------------------------------

import contextlib  # noqa: E402

import watcher as _watcher  # noqa: E402


async def _watcher_pivots() -> list[dict[str, Any]]:
    return await get_pivots(max_age_s=30)


async def _watcher_start(m: "_watcher.Member") -> dict[str, Any]:
    """Start a fallback pivot with the settings saved for it: direction, water on, speed or depth,
    and auto reverse when one is chosen (otherwise the panel's setting is kept)."""
    changes: dict[str, Any] = {"direction_key": m.direction, "water_on": True}
    if m.auto_reverse is not None:
        changes["auto_reverse_on"] = bool(m.auto_reverse)
    return await _apply(None, m.pivot_id, changes, confirm=True,
                        speed_pct=m.speed_pct, depth_in=m.depth_in, internal=True, source="pump-group", who=m.group)


WATCHER = _watcher.from_env(_watcher_pivots, _watcher_start, TZ)


# ---------------------------------------------------------------------------
# Irrigation program engine (off unless PROGRAMS_ENABLED=1; see engine.py)
# ---------------------------------------------------------------------------

import engine as _engine  # noqa: E402


async def _engine_observe(pivot_id: str, poll: bool) -> dict[str, Any]:
    """The pivot's live status, after asking the panel for a fresh report when poll=True."""
    ws = await ws_session()
    try:
        fresh = bool((await ws_poll(ws, pivot_id)).get("fresh")) if poll else False
        return {**await live_status(ws, pivot_id), "_fresh": fresh}
    finally:
        await ws.close()


async def _shuttle_plan(pivot_id: str, s: dict[str, Any], poll: bool = True) -> dict[str, Any]:
    """A shuttle from the pivot's position now (asking the panel first when poll): programs.plan_shuttle."""
    p = await resolve_pivot(pivot_id)
    st = await _engine_observe(p["id"], poll)
    rcf, frt, angle = st.get("rate_conversion_factor"), st.get("full_run_time"), st.get("current_angle")
    if not rcf or not frt:
        raise ValueError("This pivot has no depth calibration or full-circle time in FieldNET, so a shuttle can't be planned.")
    if angle is None:
        raise ValueError("FieldNET hasn't reported where the pivot is.")
    plan = _programs.plan_shuttle(float(s["fromDeg"]), float(s["toDeg"]), float(angle), s.get("passes"),
                                  bool(s.get("waterOn")), s.get("depthIn"), rcf * IN_PER_M, frt / 3600.0, s.get("first"))
    plan["pivot"] = p.get("name")
    plan["position_as_of"] = datetime.now(TZ).isoformat(timespec="seconds") if st.get("_fresh") else None
    return plan


async def _steps_plan(pivot_id: str, s: dict[str, Any], poll: bool = True) -> dict[str, Any]:
    """A program written as a list of steps, from the pivot's position now (asking the panel first when
    poll): programs.plan_steps."""
    p = await resolve_pivot(pivot_id)
    st = await _engine_observe(p["id"], poll)
    rcf, frt, angle = st.get("rate_conversion_factor"), st.get("full_run_time"), st.get("current_angle")
    if not rcf or not frt:
        raise ValueError("This pivot has no depth calibration or full-circle time in FieldNET, so the steps can't be planned.")
    if angle is None:
        raise ValueError("FieldNET hasn't reported where the pivot is.")
    # The dashboard saves the steps as it sent them ({direction, waterOn, depthIn, endDeg | fullCircle});
    # the preview passes them already checked.
    steps = s["steps"] if all("water_on" in x for x in s["steps"]) else steps_settings(s)["steps"]
    plan = _programs.plan_steps(steps, float(angle), rcf * IN_PER_M, frt / 3600.0)
    plan["pivot"] = p.get("name")
    plan["position_as_of"] = datetime.now(TZ).isoformat(timespec="seconds") if st.get("_fresh") else None
    return plan


async def _engine_plan(pivot_id: str, s: dict[str, Any]) -> dict[str, Any]:
    """Work a program out again at start: a shuttle or a list of steps from the pivot's position now, or
    an even-up with the settings the owner chose, up to today."""
    if s.get("kind") == "shuttle":
        return await _shuttle_plan(pivot_id, s, poll=True)
    if s.get("kind") == "steps":
        return await _steps_plan(pivot_id, s, poll=True)
    return await plan_even_up(pivot_id, max_depth_per_pass_in=float(s["maxDepthIn"]), from_date=s.get("fromDate"),
                              to_date=None, target_in=s.get("targetIn"), tolerance_in=float(s.get("toleranceIn") or 0.05),
                              poll=True)


async def _engine_control(pivot_id: str, cmd: dict[str, Any], send: bool,
                          verify: Callable[[dict[str, Any]], str | None]) -> dict[str, Any]:
    """One full-panel command for a program step: direction, water, depth (or 100% for a dry step) and
    the step's end as a one-time service stop. The panel's plan is left as it is: FieldNET calls
    manual mode "manual-mode", and a command that cleared it was accepted but never taken (W-26,
    Nov 4). The engine checks the plan is manual before sending (engine.check_command)."""
    changes: dict[str, Any] = {"direction_key": cmd["direction"], "water_on": bool(cmd["water_on"])}
    if cmd.get("service_stop_deg") is not None:
        changes["service_stop_angle"] = float(cmd["service_stop_deg"]) % 360
        changes["service_stop_repeat_on"] = False
    return await _apply(None, pivot_id, changes, confirm=True, poll=False, speed_pct=cmd.get("speed_pct"),
                        depth_in=cmd.get("depth_in"), internal=True, send=send, verify=verify, source="program")


async def _engine_notify() -> None:
    """Nudge the dashboard to push unsent alerts (the same hook the pump group watcher uses)."""
    url = os.environ.get("PUMPGROUPS_NOTIFY_URL", "")
    if not url:
        return
    try:
        async with httpx.AsyncClient(timeout=90) as c:
            await c.post(url, headers={"X-Pumpgroups-Secret": os.environ.get("PUMPGROUPS_NOTIFY_SECRET", "")})
    except Exception as e:  # noqa: BLE001
        print(f"PROGRAM notify failed: {e}", flush=True)


ENGINE = _engine.from_env(os.environ.get("PUMPGROUPS_DB_URL", ""), TZ, _watcher_pivots, _engine_observe,
                          _engine_plan, _engine_control, _engine_notify)


# ---------------------------------------------------------------------------
# Pivot log (on when PUMPGROUPS_DB_URL is set; PIVOT_LOG_ENABLED=0 switches it off; see pivotlog.py)
# ---------------------------------------------------------------------------

import pivotlog as _pivotlog  # noqa: E402


async def _pivot_summaries() -> list[dict[str, Any]]:
    """Every pivot in one FieldNET call (shared 30 s cache with the watcher and engine)."""
    return [summarize_pivot(p) for p in await get_pivots(max_age_s=30)]


async def _pivot_aux_on(pivot_id: str) -> bool | None:
    """Chemigation (aux 1) on right now, from the panel's live status."""
    ws = await ws_session()
    try:
        return bool((await live_status(ws, pivot_id)).get("accessory_1_on"))
    finally:
        await ws.close()


PIVOT_LOG = _pivotlog.from_env(os.environ.get("PUMPGROUPS_DB_URL", ""), _pivot_summaries, aux_on=_pivot_aux_on,
                               notify=_engine_notify)

import collectors as _collectors  # noqa: E402

# The history the dashboard keeps (collectors.py). water_report is defined further down: looked up when it runs.
SETTINGS_EVENT = "pivot-control-settings"  # the panel settings FieldNET's Settings screen shows (Designed Flow…)


async def panel_settings(ids: list[str], timeout: float = 6.0) -> dict[str, dict[str, Any]]:
    """Each pivot's panel settings (subscribing only: nothing is sent to a panel), in one websocket. A pivot
    FieldNET has none for is left out."""
    out: dict[str, dict[str, Any]] = {}
    ws = await ws_session()
    try:
        for eid in ids:
            try:
                await ws.send(json.dumps({"command_type": "subscribe", "id": eid, "event_type": SETTINGS_EVENT}))
                msg = await ws_wait(ws, lambda m, eid=eid: m.get("event_type") == SETTINGS_EVENT
                                    and (m.get("payload") or {}).get("id") == eid, timeout)
                if msg and isinstance(msg.get("payload"), dict):
                    out[eid] = msg["payload"]
            except Exception as e:  # noqa: BLE001
                print(f"SETTINGS {eid}: {type(e).__name__}: {e}", flush=True)
    finally:
        await ws.close()
    return out


COLLECTORS = _collectors.from_env(os.environ.get("PUMPGROUPS_DB_URL", ""), _pivot_summaries,
                                  lambda start, end: water_report(start, end), TZ, settings=panel_settings)


# ---------------------------------------------------------------------------
# HTTP app with bearer-token gate
# ---------------------------------------------------------------------------


class BearerAuth(BaseHTTPMiddleware):
    """Accepts the shared key as  X-API-Key: <key>  (preferred for Claude custom
    connectors, which may not forward a custom Authorization header), or as
    Authorization: Bearer <key>, or as ?key=<key> for quick manual tests."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        path = request.url.path
        if path in ("/", "/health"):
            return await call_next(request)
        if path.startswith("/.well-known/"):
            return JSONResponse({"error": "not found"}, status_code=404)
        presented = (
            request.headers.get("x-api-key")
            or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            or request.query_params.get("key", "")
        )
        valid = {k for k in (MCP_AUTH_TOKEN, MCP_WRITE_TOKEN) if k}
        if not valid or presented not in valid:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


async def health(_: Request):
    return PlainTextResponse("fieldnet-mcp ok")


async def api_plan_even_up(request: Request):
    """POST /api/plan-even-up: the plan_even_up tool over plain HTTP, for the Hyer Farms dashboard's
    preview. Plan only, sends nothing. Needs the read (or write) key like every other route.

    Body: {"pivot": name or id, "max_depth_per_pass_in"?: 0.3, "from_date"?, "to_date"?,
           "target_in"?, "tolerance_in"?: 0.05, "poll"?: false}
    → 200 the plan · 400 bad input · 422 the planner refused (reason in "error") · 502 FieldNET trouble"""
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "Send a JSON body."}, status_code=400)
    if not isinstance(b, dict) or not isinstance(b.get("pivot"), str) or not b["pivot"].strip():
        return JSONResponse({"error": "pivot (name or id) is required."}, status_code=400)

    def num(key: str, default: float | None, lo: float, hi: float) -> float | None:
        v = b.get(key, default)
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= float(v) <= hi):
            raise ValueError(f"{key} must be a number from {lo:g} to {hi:g}.")
        return float(v)

    def day(key: str) -> str | None:
        v = b.get(key)
        if v is None:
            return None
        try:
            date.fromisoformat(v)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a date like 2026-09-24.") from None
        return v

    try:
        args = {
            "max_depth_per_pass_in": num("max_depth_per_pass_in", _programs.DEFAULT_MAX_DEPTH_IN, 0.05, 2.0),
            "target_in": num("target_in", None, 0.0, 100.0),
            "tolerance_in": num("tolerance_in", 0.05, 0.01, 0.5),
            "from_date": day("from_date"),
            "to_date": day("to_date"),
            "poll": bool(b.get("poll", False)),
        }
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    try:
        plan = await plan_even_up(b["pivot"].strip(), **args)
    except ValueError as e:  # unknown pivot, partial circle, impossible limit, …
        return JSONResponse({"error": str(e)}, status_code=422)
    except Exception as e:  # noqa: BLE001
        print(f"PLAN error {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't read FieldNET right now. Try again in a minute."}, status_code=502)
    return JSONResponse(plan)


async def api_pivot_live(request: Request):
    """GET /api/pivots/{id}/live[?poll=1]: one pivot's full panel settings from FieldNET's live status,
    for the dashboard's pivot page. poll=1 asks the panel for a fresh report first (5-45 s). Read only.
    → 200 {pivot, fresh, read_at, settings: what the panel is set to, panel: the raw live status}
      404 no such pivot · 502 FieldNET trouble"""
    pid = request.path_params["pivot_id"]
    poll = request.query_params.get("poll") in ("1", "true", "yes")
    try:
        p = await resolve_pivot(pid)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    try:
        ws = await ws_session()
        try:
            fresh = bool((await ws_poll(ws, p["id"])).get("fresh")) if poll else False
            status = await live_status(ws, p["id"])
        finally:
            await ws.close()
    except Exception as e:  # noqa: BLE001
        print(f"LIVE error {p.get('name')}: {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't read the panel from FieldNET right now."}, status_code=502)
    settings = _describe(dict(status, direction_key=_effective_direction(status)))
    settings["last_commanded_direction"] = status.get("direction_key")
    return JSONResponse({"pivot": {"id": p["id"], "name": p.get("name")}, "fresh": fresh,
                         "read_at": datetime.now(TZ).isoformat(timespec="seconds"), "settings": settings,
                         "panel": status, "controller": p}, headers={"Cache-Control": "no-store"})


async def api_pivot_applied(request: Request):
    """GET /api/pivots/{id}/applied?from=YYYY-MM-DD&to=YYYY-MM-DD: water applied around the circle
    (the Applied Irrigation map as wedges), default the last 7 days. Read only.
    → 200 {pivot, from, to, covered_pct, wedges} · 400 bad dates · 404 no such pivot · 502 FieldNET trouble"""
    pid = request.path_params["pivot_id"]
    q = request.query_params
    for key in ("from", "to"):
        v = q.get(key)
        if v:
            try:
                date.fromisoformat(v)
            except ValueError:
                return JSONResponse({"error": f"{key} must be a date like 2026-09-24."}, status_code=400)
    try:
        p = await resolve_pivot(pid)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    start, end = _range(q.get("from"), q.get("to"), 7)
    try:
        wedges = await _applied_wedges(p["id"], start, end)
    except Exception as e:  # noqa: BLE001
        print(f"APPLIED error {p.get('name')}: {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't read applied water from FieldNET right now."}, status_code=502)
    covered = sum(w["span_deg"] for w in wedges)
    return JSONResponse({"pivot": {"id": p["id"], "name": p.get("name")}, "from": start.isoformat(),
                         "to": end.isoformat(), "covered_pct": round(covered / 3.6, 1), "wedges": wedges})


def _num_in(v: Any, lo: float, hi: float, name: str) -> float | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= float(v) <= hi):
        raise ValueError(f"{name} must be a number from {lo:g} to {hi:g}.")
    return float(v)


def _bool_or_none(v: Any, name: str) -> bool | None:
    if v is None or isinstance(v, bool):
        return v
    raise ValueError(f"{name} must be true or false.")


async def api_pivot_control(request: Request):
    """POST /api/pivots/{id}/control: the dashboard's Irrigation controls, one full-panel command at a time.
    Needs the read key (X-API-Key) and the dashboard's control key (X-Control-Key = PORTAL_CONTROL_KEY).
    Body: {who: "<person>", changes: {direction, water_on, speed_pct | depth_in | hours, service_stop_deg |
    clear_service_stop, service_stop_repeat, auto_reverse, accessory_1}, confirm, preview_token}.
      * Without confirm: asks the panel for a fresh report, then returns the preview and its preview_token.
        Sends nothing.
      * With confirm=true and that token: sends the command (unless the panel's settings changed since the
        preview: then a fresh preview comes back instead) and writes it to the pivot log as the person's.
    → 200 the preview or the result · 400 bad input · 401/403 keys · 404 no such pivot · 502 FieldNET trouble ·
      503 dashboard control not switched on"""
    if not PORTAL_CONTROL_KEY:
        return JSONResponse({"error": "Control from the dashboard isn't switched on here (PORTAL_CONTROL_KEY)."},
                            status_code=503)
    if not hmac.compare_digest(request.headers.get("x-control-key", "").encode(), PORTAL_CONTROL_KEY.encode()):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "Send a JSON body."}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("changes", {}), dict):
        return JSONResponse({"error": "Send {who, changes}."}, status_code=400)
    who = str(body.get("who") or "").strip()[:80]
    if not who:
        return JSONResponse({"error": "Say who is making the change (who)."}, status_code=400)
    c = body.get("changes") or {}
    try:
        speed = _num_in(c.get("speed_pct"), 1, 100, "speed_pct")
        depth = _num_in(c.get("depth_in"), 0.01, 5, "depth_in")
        hours = _num_in(c.get("hours"), 1, 1000, "hours")
        if sum(v is not None for v in (speed, depth, hours)) > 1:
            raise ValueError("Give only one of speed_pct, depth_in or hours.")
        stop = _num_in(c.get("service_stop_deg"), 0, 360, "service_stop_deg")
        changes = _control_changes(
            direction=c.get("direction"), water_on=_bool_or_none(c.get("water_on"), "water_on"),
            service_stop_deg=stop, clear_service_stop=bool(_bool_or_none(c.get("clear_service_stop"), "clear_service_stop")),
            service_stop_repeat=_bool_or_none(c.get("service_stop_repeat"), "service_stop_repeat"),
            auto_reverse=_bool_or_none(c.get("auto_reverse"), "auto_reverse"),
            accessory_1=_bool_or_none(c.get("accessory_1"), "accessory_1"))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not changes and all(v is None for v in (speed, depth, hours)):
        return JSONResponse({"error": "No changes given."}, status_code=400)
    try:
        await resolve_pivot(request.path_params["pivot_id"])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    confirm = body.get("confirm") is True
    try:
        res = await _apply(None, request.path_params["pivot_id"], changes, confirm, body.get("preview_token"),
                           poll=not confirm, speed_pct=speed, depth_in=depth, hours=hours,
                           authorized=True, source="portal", who=who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:  # noqa: BLE001
        print(f"CONTROL error (dashboard, {who}): {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't reach the panel through FieldNET right now."}, status_code=502)
    res.pop("next_step", None)  # meant for Claude
    return JSONResponse(res)


async def api_pivot_raw(request: Request):
    """GET /api/pivots/{id}/raw: pivot_raw over HTTP (read key), for the dashboard's FieldNET details."""
    try:
        out = await pivot_raw(request.path_params["pivot_id"])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except Exception as e:  # noqa: BLE001
        print(f"RAW error: {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't read FieldNET right now."}, status_code=502)
    return JSONResponse(json.loads(json.dumps(out, default=str)), headers={"Cache-Control": "no-store"})


async def api_pivot_endgun(request: Request):
    """POST /api/pivots/{id}/endgun: the dashboard's end gun switch. Same keys as /control (read key and
    X-Control-Key). Body: {who, endgun: 1-4, enabled: true|false, confirm, preview_token}. Without confirm it
    previews (and asks the panel for fresh end gun settings); with confirm and the token it sends.
    → 200 the preview or result · 400 · 401/403 · 404 · 502 · 503"""
    if not PORTAL_CONTROL_KEY:
        return JSONResponse({"error": "Control from the dashboard isn't switched on here (PORTAL_CONTROL_KEY)."},
                            status_code=503)
    if not hmac.compare_digest(request.headers.get("x-control-key", "").encode(), PORTAL_CONTROL_KEY.encode()):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "Send a JSON body."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Send {who, endgun, enabled}."}, status_code=400)
    who = str(body.get("who") or "").strip()[:80]
    gun, enabled = body.get("endgun"), body.get("enabled")
    if not who:
        return JSONResponse({"error": "Say who is making the change (who)."}, status_code=400)
    if isinstance(gun, bool) or gun not in ENDGUNS:
        return JSONResponse({"error": "endgun must be 1 to 4."}, status_code=400)
    if not isinstance(enabled, bool):
        return JSONResponse({"error": "enabled must be true or false."}, status_code=400)
    try:
        await resolve_pivot(request.path_params["pivot_id"])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    confirm = body.get("confirm") is True
    try:
        res = await _endgun_apply(None, request.path_params["pivot_id"], gun, enabled, confirm, body.get("preview_token"),
                                  poll=not confirm, source="portal", who=who, authorized=True)
    except Exception as e:  # noqa: BLE001
        print(f"ENDGUN error (dashboard, {who}): {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't reach the panel through FieldNET right now."}, status_code=502)
    res.pop("next_step", None)
    return JSONResponse(res)


def shuttle_settings(b: Any) -> dict[str, Any]:
    """Check a shuttle's settings (the dashboard sends them to preview, and saves them with the program)."""
    if not isinstance(b, dict):
        raise ValueError("Send the shuttle's settings.")
    out: dict[str, Any] = {"kind": "shuttle"}
    for k in ("fromDeg", "toDeg"):
        out[k] = _num_in(b.get(k), 0, 360, k)
        if out[k] is None:
            raise ValueError(f"{k} is needed.")
    passes = b.get("passes")
    if passes is not None and (isinstance(passes, bool) or not isinstance(passes, int) or not 1 <= passes <= 1000):
        raise ValueError("passes must be 1 to 1000, or null to leave it on.")
    out["passes"] = passes
    out["waterOn"] = bool(_bool_or_none(b.get("waterOn"), "waterOn"))
    out["depthIn"] = _num_in(b.get("depthIn"), 0.01, 5, "depthIn") if out["waterOn"] else None
    if out["waterOn"] and out["depthIn"] is None:
        raise ValueError("depthIn is needed for a wet shuttle.")
    first = b.get("first")
    if first not in (None, "forward", "reverse"):
        raise ValueError("first must be forward or reverse.")
    out["first"] = first
    return out


def steps_settings(b: Any) -> dict[str, Any]:
    """Check a step program's settings (the dashboard sends them to preview, and saves them with the
    program): {steps: [{direction, waterOn, depthIn, endDeg | fullCircle}]}."""
    if not isinstance(b, dict) or not isinstance(b.get("steps"), list):
        raise ValueError("Send the steps.")
    if not 1 <= len(b["steps"]) <= _programs.STEPS_MAX:
        raise ValueError(f"A program has 1 to {_programs.STEPS_MAX} steps.")
    out = []
    for i, st in enumerate(b["steps"], start=1):
        if not isinstance(st, dict):
            raise ValueError(f"Step {i} isn't readable.")
        direction = st.get("direction")
        if direction not in ("forward", "reverse"):
            raise ValueError(f"Step {i}: direction must be forward or reverse.")
        water_on = bool(_bool_or_none(st.get("waterOn"), f"step {i} waterOn"))
        full = bool(_bool_or_none(st.get("fullCircle"), f"step {i} fullCircle"))
        end = None if full else _num_in(st.get("endDeg"), 0, 360, f"step {i} endDeg")
        if not full and end is None:
            raise ValueError(f"Step {i}: endDeg is needed, or fullCircle.")
        depth = _num_in(st.get("depthIn"), 0.01, 5, f"step {i} depthIn") if water_on else None
        if water_on and depth is None:
            raise ValueError(f"Step {i}: depthIn is needed for a wet step.")
        out.append({"direction": direction, "water_on": water_on, "depth_in": depth, "end_deg": end, "full_circle": full})
    return {"kind": "steps", "steps": out}


async def api_plan_steps(request: Request):
    """POST /api/plan-steps (read key): work out a program written as a list of steps, from the pivot's
    position now. Sends nothing. Body: {pivot, steps: [{direction, waterOn, depthIn, endDeg | fullCircle}], poll?}
    → 200 the plan with the checked settings · 400 bad input · 404 no such pivot · 422 can't · 502 FieldNET trouble"""
    try:
        body = await request.json()
        settings = steps_settings(body)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "Send a JSON body."}, status_code=400)
    try:
        await resolve_pivot(str(body.get("pivot") or ""))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    try:
        plan = await _steps_plan(str(body["pivot"]), settings, poll=body.get("poll") is not False)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    except Exception as e:  # noqa: BLE001
        print(f"STEPS plan error: {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't reach the panel through FieldNET right now."}, status_code=502)
    return JSONResponse({**plan, "settings": settings})


async def api_plan_shuttle(request: Request):
    """POST /api/plan-shuttle (read key): work out a shuttle from the pivot's position now. Sends nothing.
    Body: {pivot, fromDeg, toDeg, passes (null = leave on), waterOn, depthIn, first?, poll?}
    → 200 the plan · 400 bad input · 404 no such pivot · 422 can't (off the strip…) · 502 FieldNET trouble"""
    try:
        body = await request.json()
        settings = shuttle_settings(body)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "Send a JSON body."}, status_code=400)
    try:
        await resolve_pivot(str(body.get("pivot") or ""))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    try:
        plan = await _shuttle_plan(str(body["pivot"]), settings, poll=body.get("poll") is not False)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    except Exception as e:  # noqa: BLE001
        print(f"SHUTTLE plan error: {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't reach the panel through FieldNET right now."}, status_code=502)
    return JSONResponse({**plan, "settings": settings})


def field_acres(p: dict[str, Any]) -> float | None:
    """A pivot's field, from its length (and its arc, for a partial circle): W-26's 299.6 m is 69.7 ac."""
    r = p.get("system_length")
    if not r:
        return None
    full = math.pi * float(r) ** 2 / M2_PER_AC
    a, b = p.get("partial_start_angle") or 0, p.get("partial_end_angle") or 0
    share = (_programs.cw(a, b) / 360.0) if a != b and _programs.cw(a, b) > 0 else 1.0
    return round(full * share, 1)


def applied_depth(wedges: list[dict[str, Any]]) -> dict[str, Any]:
    """The field's average applied depth (span-weighted over the whole circle; unwatered counts as 0),
    the driest and wettest wedge, and how much of the circle got water."""
    covered = sum(w["span_deg"] for w in wedges if w.get("depth_in"))
    total = sum((w.get("depth_in") or 0) * w["span_deg"] for w in wedges)
    depths = [w["depth_in"] for w in wedges if w.get("depth_in")]
    return {"applied_in": round(total / 360.0, 2), "covered_pct": round(covered / 3.6, 1),
            "min_in": round(min(depths), 2) if depths and covered >= 359 else 0.0, "max_in": round(max(depths), 2) if depths else 0.0}


_water_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
WATER_CACHE_S = 15 * 60


async def water_report(start: date, end: date) -> dict[str, Any]:
    """Every pivot's water over a range: hours run (FieldNET's overview report) and the applied depth from
    its applied-irrigation map (FieldNET's own depth and volume are 0 without a flow meter), with acres and
    acre-inches. Maps are only read for pivots that ran. Cached for 15 minutes."""
    key = (start.isoformat(), end.isoformat())
    hit = _water_cache.get(key)
    if hit and time.time() - hit[0] < WATER_CACHE_S:
        return hit[1]
    overview = {r.get("pivot"): r for r in await irrigation_overview(start.isoformat(), end.isoformat())}
    pivots = await get_pivots(max_age_s=600)
    sem = asyncio.Semaphore(6)

    async def one(p: dict[str, Any]) -> dict[str, Any]:
        o = overview.get(p.get("name")) or {}
        hours = float(o.get("hours_run") or 0)
        acres = field_acres(p)
        row: dict[str, Any] = {"id": p.get("id"), "name": p.get("name"), "lat": p.get("latitude"), "lon": p.get("longitude"),
                               "acres": acres, "hours_run": round(hours, 1), "applied_in": 0.0, "covered_pct": 0.0,
                               "min_in": 0.0, "max_in": 0.0, "acre_in": 0.0}
        if o.get("error"):
            row["error"] = "Couldn't read its hours from FieldNET."
        if hours > 0:
            async with sem:
                try:
                    row.update(applied_depth(await _applied_wedges(p["id"], start, end)))
                except Exception as e:  # noqa: BLE001
                    print(f"WATER applied error {p.get('name')}: {type(e).__name__}: {e}", flush=True)
                    row["error"] = "Couldn't read its applied-water map from FieldNET."
            row["acre_in"] = round(row["applied_in"] * acres, 1) if acres else None
        return row

    rows = sorted(await asyncio.gather(*(one(p) for p in pivots)), key=lambda r: r.get("name") or "")
    ran = [r for r in rows if r["hours_run"] > 0]
    out = {"from": start.isoformat(), "to": end.isoformat(), "pivots": rows,
           "totals": {"hours_run": round(sum(r["hours_run"] for r in rows), 1),
                      "acre_in": round(sum(r["acre_in"] or 0 for r in rows), 1), "pivots_run": len(ran)},
           "made_at": datetime.now(TZ).isoformat(timespec="seconds")}
    _water_cache[key] = (time.time(), out)
    return out


async def api_water(request: Request):
    """GET /api/water?from=YYYY-MM-DD&to=YYYY-MM-DD (read key): every pivot's water over the range (default the
    last 7 days): hours run, applied depth from its map, acres and acre-inches. Read only; cached 15 minutes.
    → 200 · 400 bad dates · 502 FieldNET trouble"""
    q = request.query_params
    for k in ("from", "to"):
        if q.get(k):
            try:
                date.fromisoformat(q[k])
            except ValueError:
                return JSONResponse({"error": f"{k} must be a date like 2026-09-24."}, status_code=400)
    start, end = _range(q.get("from"), q.get("to"), 6)
    if (end - start).days > 400:
        return JSONResponse({"error": "That range is too long (400 days at most)."}, status_code=400)
    try:
        return JSONResponse(await water_report(start, end))
    except Exception as e:  # noqa: BLE001
        print(f"WATER error: {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't read FieldNET's reports right now."}, status_code=502)


async def api_pivot_daily(request: Request):
    """GET /api/pivots/{id}/daily?from&to (read key): a pivot's hours run per day (FieldNET's daily report),
    default the last 14 days. → 200 · 400 · 404 · 502"""
    q = request.query_params
    for k in ("from", "to"):
        if q.get(k):
            try:
                date.fromisoformat(q[k])
            except ValueError:
                return JSONResponse({"error": f"{k} must be a date like 2026-09-24."}, status_code=400)
    try:
        await resolve_pivot(request.path_params["pivot_id"])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    try:
        return JSONResponse(await daily_report(request.path_params["pivot_id"], q.get("from"), q.get("to")))
    except Exception as e:  # noqa: BLE001
        print(f"DAILY error: {type(e).__name__}: {e}", flush=True)
        return JSONResponse({"error": "Couldn't read FieldNET's daily report right now."}, status_code=502)


app = mcp.streamable_http_app()
# Second URL for the same MCP endpoint, so a separate "FieldNET Control"
# connector can be added in Claude (it won't accept two connectors with the
# same URL). Access is still decided by which key the connector sends.
from starlette.routing import Route as _Route  # noqa: E402
_mcp_route = next(r for r in app.routes if getattr(r, "path", None) == mcp.settings.streamable_http_path)
app.router.routes.append(_Route("/control/mcp", endpoint=_mcp_route.endpoint, methods=list(_mcp_route.methods or [])))
app.add_route("/", health, methods=["GET"])
app.add_route("/health", health, methods=["GET"])
app.add_route("/api/plan-even-up", api_plan_even_up, methods=["POST"])
app.add_route("/api/plan-shuttle", api_plan_shuttle, methods=["POST"])
app.add_route("/api/plan-steps", api_plan_steps, methods=["POST"])
app.add_route("/api/water", api_water, methods=["GET"])
app.add_route("/api/pivots/{pivot_id}/daily", api_pivot_daily, methods=["GET"])
app.add_route("/api/pivots/{pivot_id}/live", api_pivot_live, methods=["GET"])
app.add_route("/api/pivots/{pivot_id}/applied", api_pivot_applied, methods=["GET"])
app.add_route("/api/pivots/{pivot_id}/control", api_pivot_control, methods=["POST"])
app.add_route("/api/pivots/{pivot_id}/endgun", api_pivot_endgun, methods=["POST"])
app.add_route("/api/pivots/{pivot_id}/raw", api_pivot_raw, methods=["GET"])
app.add_middleware(BearerAuth)

if WATCHER or ENGINE or PIVOT_LOG or COLLECTORS:
    _mcp_lifespan = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def _lifespan(a):  # type: ignore[no-untyped-def]
        async with _mcp_lifespan(a) as state:
            tasks = [asyncio.create_task(x.run_forever()) for x in (WATCHER, ENGINE, PIVOT_LOG, COLLECTORS) if x]
            try:
                yield state
            finally:
                for t in tasks:
                    t.cancel()

    app.router.lifespan_context = _lifespan


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
