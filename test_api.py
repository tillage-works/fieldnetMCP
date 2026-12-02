"""Tests for the dashboard's plan endpoint (POST /api/plan-even-up).

Needs the requirements installed (pip install -r requirements.txt). Run: python test_api.py
FieldNET is replaced by W-26's real readings from Nov 5, so no network is used."""

from __future__ import annotations

import os

os.environ.setdefault("FIELDNET_REFRESH_TOKEN", "test-refresh-token")
os.environ["MCP_AUTH_TOKEN"] = "read-key"
os.environ.pop("WATCHER_ENABLED", None)
os.environ.pop("PUMPGROUPS_DB_URL", None)  # no background jobs or database in tests

from starlette.testclient import TestClient  # noqa: E402

import server  # noqa: E402

W26 = {"id": "c6f28e12", "name": "W-26", "operational_status": "forward-wet", "communication_status": "online",
       "direction": "forward", "pivot_angle": 63.3, "speed": 0.75, "application_depth": 0.19 * 25.4,
       "is_water_on": True, "last_updated": "2026-11-05T15:02:00+00:00"}
WEDGES = [{"from_deg": 61.4, "to_deg": 92.5, "span_deg": 31.1, "depth_in": 3.5, "depth_mm": 89},
          {"from_deg": 92.5, "to_deg": 136.6, "span_deg": 44.1, "depth_in": 3.46, "depth_mm": 88},
          {"from_deg": 136.6, "to_deg": 355.5, "span_deg": 218.9, "depth_in": 2.99, "depth_mm": 76},
          {"from_deg": 355.5, "to_deg": 61.4, "span_deg": 65.9, "depth_in": 3.7, "depth_mm": 94}]


class _WS:
    async def close(self):
        pass


def fake_fieldnet(wedges=WEDGES, fail: Exception | None = None):
    async def resolve(name):
        if fail:
            raise fail
        if name not in ("W-26", W26["id"]):
            raise ValueError(f"No pivot named '{name}'.")
        return dict(W26)

    async def applied(pid, start, end):
        return wedges

    async def pivots(max_age_s=60):
        return [dict(W26)]

    async def ws():
        return _WS()

    async def live(ws, eid, timeout=10.0):
        return {"rate_conversion_factor": 0.1417 / server.IN_PER_M, "full_run_time": 10.05 * 3600}

    server.resolve_pivot, server._applied_wedges, server.get_pivots = resolve, applied, pivots
    server.ws_session, server.live_status = ws, live


client = TestClient(server.app)
KEY = {"X-API-Key": "read-key"}


def test_needs_the_key():
    fake_fieldnet()
    assert client.post("/api/plan-even-up", json={"pivot": "W-26"}).status_code == 401
    assert client.post("/api/plan-even-up", json={"pivot": "W-26"}, headers={"X-API-Key": "wrong"}).status_code == 401


def test_w26_plan():
    fake_fieldnet()
    r = client.post("/api/plan-even-up", headers=KEY,
                    json={"pivot": "W-26", "max_depth_per_pass_in": 0.35, "from_date": "2026-09-24", "to_date": "2026-11-04"})
    assert r.status_code == 200, r.text
    plan = r.json()
    assert [(s["direction"], s["depth_in"], s["end_deg"], s["transition"]) for s in plan["steps"]] == [
        ("forward", 0.19, 136.6, "flying"), ("forward", 0.35, 355.5, "stop"), ("reverse", 0.35, 136.6, "end")]
    assert plan["sent_nothing"] is True and plan["applied_from"] == "2026-09-24"
    assert all(s["service_stop_deg"] == s["end_deg"] for s in plan["steps"])


def test_default_intake_limit_is_0_3():
    fake_fieldnet()
    plan = client.post("/api/plan-even-up", headers=KEY, json={"pivot": "W-26"}).json()
    assert plan["max_depth_per_pass_in"] == 0.3
    assert all((s["depth_in"] or 0) <= 0.3 for s in plan["steps"])


def test_bad_input():
    fake_fieldnet()
    for body, fragment in [
        ({}, "pivot"),
        ({"pivot": "W-26", "max_depth_per_pass_in": "lots"}, "max_depth_per_pass_in"),
        ({"pivot": "W-26", "max_depth_per_pass_in": 5}, "max_depth_per_pass_in"),
        ({"pivot": "W-26", "tolerance_in": True}, "tolerance_in"),
        ({"pivot": "W-26", "from_date": "last tuesday"}, "from_date must be a date"),
        ({"pivot": "W-26", "to_date": 20261104}, "to_date must be a date"),
    ]:
        r = client.post("/api/plan-even-up", headers=KEY, json=body)
        assert r.status_code == 400 and fragment in r.json()["error"], (body, r.text)
    r = client.post("/api/plan-even-up", headers={**KEY, "Content-Type": "application/json"}, content=b"not json")
    assert r.status_code == 400


def test_planner_refusals_are_422():
    fake_fieldnet(wedges=WEDGES[:2])  # only 21% of the circle
    r = client.post("/api/plan-even-up", headers=KEY, json={"pivot": "W-26"})
    assert r.status_code == 422 and "covers only" in r.json()["error"]
    fake_fieldnet()
    r = client.post("/api/plan-even-up", headers=KEY, json={"pivot": "W-99"})
    assert r.status_code == 422 and "No pivot named" in r.json()["error"]


def test_fieldnet_trouble_is_502():
    fake_fieldnet(fail=TimeoutError("FieldNET slow"))
    r = client.post("/api/plan-even-up", headers=KEY, json={"pivot": "W-26"})
    assert r.status_code == 502 and "FieldNET" in r.json()["error"]


def test_program_commands_leave_the_plan_alone():
    """W-26, Nov 4 2026: a command that cleared the panel's "manual-mode" plan was acknowledged but
    never taken. Program step commands must not touch the plan."""
    import asyncio

    seen = {}

    async def fake_apply(ctx, pivot, changes, confirm, **kw):
        seen.update(changes=changes, kw=kw)
        return {"applied": True}

    real = server._apply
    server._apply = fake_apply
    try:
        cmd = {"direction": "forward", "water_on": True, "depth_in": 0.35, "speed_pct": None, "service_stop_deg": 355.5}
        asyncio.run(server._engine_control("W-26", cmd, True, lambda after: None))
    finally:
        server._apply = real
    assert "plan_id" not in seen["changes"], seen
    assert seen["changes"]["service_stop_angle"] == 355.5 and seen["changes"]["service_stop_repeat_on"] is False
    assert seen["kw"]["depth_in"] == 0.35 and seen["kw"]["source"] == "program" and seen["kw"]["internal"] is True


def test_apply_writes_what_it_sends_to_the_pivot_log():
    """Every command sent goes in the pivot log with its source, so the dashboard can say who did what."""
    import asyncio

    import pivotlog

    fake_fieldnet()
    recorded = []
    sent = []

    class Store:
        async def add_command(self, *a):
            recorded.append(a)
            return 1

        async def program_name(self, pivot_id):
            return "W-26 even up"

    class WS(_WS):
        async def send(self, m):
            sent.append(m)

    async def ws():
        return WS()

    async def live(ws, eid, timeout=10.0):
        return {"operational_status": "stopped", "direction_key": "forward", "water_on": True, "current_angle": 152.2,
                "rate": 0.4, "rate_conversion_factor": 0.1417 / server.IN_PER_M, "full_run_time": 10.05 * 3600,
                "service_stop": None, "service_stop_repeat_on": False, "current_plan_id": "manual-mode",
                "auto_reverse_on": False, "auto_restart_on": False, "accessory_1_on": False, "rtu_online": True}

    async def ack(ws, eid, kind, topic, timeout):
        return {"status": "successful"}

    saved = server.ws_session, server.live_status, server.ws_command_status, server.PIVOT_LOG
    server.ws_session, server.live_status, server.ws_command_status = ws, live, ack
    server.PIVOT_LOG = pivotlog.PivotLog(Store(), server._pivot_summaries)
    try:
        res = asyncio.run(server._apply(None, "W-26", {"direction_key": "forward", "service_stop_angle": 150.6},
                                        confirm=True, poll=False, internal=True, source="program"))
        assert res["applied"] and len(sent) == 2
        pid, name, source, who, message, changes, expected, outcome, angle = recorded[-1]
        assert (pid, name, source, who, outcome, angle) == ("c6f28e12", "W-26", "program", "W-26 even up", "taken", 152.2)
        assert message == "Start forward, wet · 0.35″ (40%), service stop 150.6°", message
        assert expected == {"direction": "forward", "service_stop_deg": 150.6}
        asyncio.run(server._apply(None, "W-26", {"direction_key": "forward"}, confirm=True, poll=False, internal=True,
                                  source="pump-group", who="North wells"))
        assert recorded[-1][2:4] == ("pump-group", "North wells")
        # Practice sends nothing and logs nothing.
        n = len(recorded)
        asyncio.run(server._apply(None, "W-26", {"direction_key": "forward"}, confirm=True, poll=False, internal=True,
                                  send=False, source="program"))
        assert len(recorded) == n
    finally:
        server.ws_session, server.live_status, server.ws_command_status, server.PIVOT_LOG = saved


def test_pivot_live_and_applied():
    fake_fieldnet()
    polled = []

    async def poll(ws, eid, timeout=45.0):
        polled.append(eid)
        return {"status": "successful", "fresh": True}

    async def live(ws, eid, timeout=10.0):
        return {"operational_status": "forward-wet", "direction_key": "forward", "water_on": True, "current_angle": 63.3,
                "rate": 0.746, "rate_conversion_factor": 0.1417 / server.IN_PER_M, "full_run_time": 10.05 * 3600,
                "service_stop": 136.6, "service_stop_repeat_on": False, "current_plan_id": "manual-mode",
                "auto_reverse_on": False, "auto_restart_on": False, "accessory_1_on": True, "rtu_online": True}

    real_poll, server.ws_poll, server.live_status = server.ws_poll, poll, live
    try:
        r = client.get("/api/pivots/W-26/live", headers=KEY)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["fresh"] is False and not polled and d["settings"]["service_stop_deg"] == 136.6
        assert d["settings"]["accessory_1"] is True and d["settings"]["depth_in"] == 0.19 and d["panel"]["rtu_online"]
        assert client.get("/api/pivots/W-26/live?poll=1", headers=KEY).json()["fresh"] is True and polled
        assert client.get("/api/pivots/W-99/live", headers=KEY).status_code == 404
        assert client.get("/api/pivots/W-26/live").status_code == 401
    finally:
        server.ws_poll = real_poll
    r = client.get("/api/pivots/W-26/applied?from=2026-09-24&to=2026-11-04", headers=KEY)
    assert r.status_code == 200 and len(r.json()["wedges"]) == 4 and r.json()["covered_pct"] == 100.0, r.text
    assert client.get("/api/pivots/W-26/applied?from=yesterday", headers=KEY).status_code == 400


def _control_fakes(live_overrides=None):
    """FieldNET faked for control commands: a stopped W-26 with water set on. Returns (sent payloads, records)."""
    import pivotlog

    fake_fieldnet()
    sent, recorded, polls = [], [], []

    class Store:
        async def add_command(self, *a):
            recorded.append(a)
            return 1

        async def program_name(self, pivot_id):
            return None

    class WS(_WS):
        async def send(self, m):
            import json as _json
            msg = _json.loads(m)
            if msg.get("command_type") == server.APPLY_TOPIC:
                sent.append(msg["payload"])

    async def ws():
        return WS()

    state = {"operational_status": "stopped", "direction_key": "stopped", "water_on": True, "current_angle": 152.2,
             "rate": 0.4, "rate_conversion_factor": 0.1417 / server.IN_PER_M, "full_run_time": 10.05 * 3600,
             "service_stop": None, "service_stop_repeat_on": False, "current_plan_id": "manual-mode",
             "auto_reverse_on": False, "auto_restart_on": False, "accessory_1_on": False, "rtu_online": True,
             **(live_overrides or {})}

    async def live(ws, eid, timeout=10.0):
        return dict(state)

    async def poll(ws, eid, timeout=45.0):
        polls.append(eid)
        return {"status": "successful", "fresh": True}

    async def ack(ws, eid, kind, topic, timeout):
        return {"status": "successful"}

    saved = (server.ws_session, server.live_status, server.ws_command_status, server.ws_poll, server.PIVOT_LOG,
             server.PORTAL_CONTROL_KEY)
    server.ws_session, server.live_status, server.ws_command_status, server.ws_poll = ws, live, ack, poll
    server.PIVOT_LOG = pivotlog.PivotLog(Store(), server._pivot_summaries)
    server.PORTAL_CONTROL_KEY = "control-key"

    def restore():
        (server.ws_session, server.live_status, server.ws_command_status, server.ws_poll, server.PIVOT_LOG,
         server.PORTAL_CONTROL_KEY) = saved

    return sent, recorded, polls, restore


CONTROL = {**KEY, "X-Control-Key": "control-key"}


def test_dashboard_control_needs_both_keys():
    sent, recorded, polls, restore = _control_fakes()
    try:
        body = {"who": "Sam Crew", "changes": {"direction": "forward"}}
        assert client.post("/api/pivots/W-26/control", json=body).status_code == 401  # no read key
        assert client.post("/api/pivots/W-26/control", json=body, headers=KEY).status_code == 403
        assert client.post("/api/pivots/W-26/control", json=body, headers={**KEY, "X-Control-Key": "nope"}).status_code == 403
        server.PORTAL_CONTROL_KEY = ""
        assert client.post("/api/pivots/W-26/control", json=body, headers=CONTROL).status_code == 503
    finally:
        restore()
    assert not sent


def test_dashboard_control_checks_its_input():
    sent, recorded, polls, restore = _control_fakes()
    try:
        bad = [{"changes": {"direction": "forward"}},  # nobody
               {"who": "Sam", "changes": {}},
               {"who": "Sam", "changes": {"direction": "sideways"}},
               {"who": "Sam", "changes": {"speed_pct": 150}},
               {"who": "Sam", "changes": {"speed_pct": 50, "depth_in": 0.5}},
               {"who": "Sam", "changes": {"water_on": "yes"}},
               {"who": "Sam", "changes": {"service_stop_deg": 400}}]
        for b in bad:
            r = client.post("/api/pivots/W-26/control", json=b, headers=CONTROL)
            assert r.status_code == 400, (b, r.text)
        assert client.post("/api/pivots/W-99/control", json={"who": "Sam", "changes": {"direction": "forward"}},
                           headers=CONTROL).status_code == 404
    finally:
        restore()
    assert not sent


def test_dashboard_control_previews_then_sends_as_the_person():
    sent, recorded, polls, restore = _control_fakes()
    try:
        body = {"who": "Sam Crew", "changes": {"direction": "forward", "depth_in": 0.45, "service_stop_deg": 150.6}}
        r = client.post("/api/pivots/W-26/control", json=body, headers=CONTROL)
        assert r.status_code == 200, r.text
        prev = r.json()
        assert prev["preview"] and prev["preview_token"] and "next_step" not in prev
        assert prev["pivot_will"] == "RUN FORWARD, water ON" and polls == ["c6f28e12"] and not sent
        assert prev["would_change"]["direction_key"] == {"from": "stopped", "to": "forward"}
        # A wrong token sends nothing and comes back as a fresh preview.
        r = client.post("/api/pivots/W-26/control", json={**body, "confirm": True, "preview_token": "stale"}, headers=CONTROL)
        assert r.json().get("preview") and not sent
        r = client.post("/api/pivots/W-26/control", json={**body, "confirm": True, "preview_token": prev["preview_token"]},
                        headers=CONTROL)
        res = r.json()
        assert res["applied"] and res["panel_ack"] == "successful" and len(sent) == 1, res
        assert sent[0]["direction_key"] == "forward" and sent[0]["service_stop_angle"] == 150.6
        assert polls == ["c6f28e12"]  # confirming doesn't poll again
        assert recorded[-1][2:4] == ("portal", "Sam Crew") and recorded[-1][7] == "taken"
    finally:
        restore()


def test_chemigation_only_runs_wet():
    import asyncio

    # Asking for aux 1 on a stopped pivot is refused.
    sent, recorded, polls, restore = _control_fakes()
    try:
        r = client.post("/api/pivots/W-26/control", json={"who": "Sam", "changes": {"accessory_1": True}}, headers=CONTROL)
        assert r.status_code == 200 and r.json()["applied"] is False and "aux 1" in r.json()["error"]
        # With a start wet in the same command it's fine.
        r = client.post("/api/pivots/W-26/control", json={"who": "Sam", "changes": {"accessory_1": True, "direction": "forward",
                                                                                    "water_on": True}}, headers=CONTROL)
        assert r.json().get("preview_token") and "error" not in r.json()
    finally:
        restore()
    # Stopping (or going dry) with the chemical pumps on turns them off too, and says so.
    sent, recorded, polls, restore = _control_fakes({"operational_status": "forward-wet", "direction_key": "forward",
                                                     "accessory_1_on": True})
    try:
        res = asyncio.run(server._apply(None, "W-26", {"direction_key": "stopped"}, confirm=True, poll=False,
                                        internal=True, source="program"))
        assert res["applied"] and sent[-1]["aux_1_on"] is False and res["changed"]["accessory_1"] == {"from": True, "to": False}
        assert any("Chemigation" in n for n in res["notes"])
        res = asyncio.run(server._apply(None, "W-26", {"water_on": False}, confirm=True, poll=False, internal=True,
                                        source="program"))
        assert sent[-1]["aux_1_on"] is False and sent[-1]["direction_key"] == "forward"
    finally:
        restore()


def test_pivot_raw_reports_everything_and_survives_missing_paths():
    import asyncio

    import httpx

    sent, recorded, polls, restore = _control_fakes()
    real_get = server.api_get

    async def api_get(path, params=None):
        if path.endswith("/endgun-tables/t1"):
            return [{"id": "eg1", "enabled": True, "areas": [{"start": 10, "end": 80}]}]
        req = httpx.Request("GET", "https://example.test" + path)
        raise httpx.HTTPStatusError("nope", request=req, response=httpx.Response(404, request=req, text="not found"))

    async def no_app_code(**kw):
        return {"hits": []}

    server.api_get, real_app = api_get, server._app_code_mentions
    server._app_code_mentions = no_app_code
    try:
        out = asyncio.run(server.pivot_raw("W-26"))
    finally:
        server.api_get, server._app_code_mentions = real_get, real_app
        restore()
    assert out["controller"]["name"] == "W-26" and out["live"]["accessory_1_on"] is False
    paths = out["paths"]
    assert list(paths) == ["/irrigation-controllers/c6f28e12", "/irrigation-controllers/c6f28e12/settings"]
    assert "app_code" in out


def test_raw_endpoint():
    fake_fieldnet()
    real = server.pivot_raw

    async def raw(pivot):
        if pivot != "W-26":
            raise ValueError("No pivot named that")
        return {"pivot": "W-26", "controller": {"id": "c6f28e12"}, "paths": {}}

    server.pivot_raw = raw
    try:
        r = client.get("/api/pivots/W-26/raw", headers=KEY)
        assert r.status_code == 200 and r.json()["controller"]["id"] == "c6f28e12"
        assert client.get("/api/pivots/W-99/raw", headers=KEY).status_code == 404
        assert client.get("/api/pivots/W-26/raw").status_code == 401
    finally:
        server.pivot_raw = real



def test_finding_end_gun_code():
    page = "https://app.example/"
    html = '<html><script type="module" src="/assets/index-4f3a9b2c.js"></script><link rel="modulepreload" href="/assets/vendor.1234abcd.js"><script src="https://maps.other.example/x.js"></script></html>'
    assert server._script_urls(html, page) == ["https://app.example/assets/index-4f3a9b2c.js", "https://app.example/assets/vendor.1234abcd.js"]
    # Vite and Angular lazy chunks; names with end/gun first.
    vite = 'const a=()=>import("./Plans-Ab12Cd34.js"),b=()=>import("./EndGuns-Xy98Zw76.js");'
    assert server._script_urls(vite, "https://app.example/assets/index-4f3a9b2c.js")[0] == "https://app.example/assets/EndGuns-Xy98Zw76.js"
    ng = 'loadComponent:()=>import("./chunk-QWER1234.js").then(m=>m.X)'
    assert "https://app.example/chunk-QWER1234.js" in server._script_urls(ng, "https://app.example/main-ABCD.js", page)
    # A webpack chunk map, tried against the site root.
    wp = 'n.u=function(e){return"static/js/"+e+"."+{12:"a1b2c3d4",345:"e5f6a7b8"}[e]+".chunk.js"}'
    urls = server._script_urls(wp, "https://app.example/static/js/runtime-main.js", page)
    assert "https://app.example/static/js/12.a1b2c3d4.chunk.js" in urls and "https://app.example/static/js/345.e5f6a7b8.chunk.js" in urls
    js = 'x' * 600 + 'fetch(`/irrigation-controllers/${id}/endgun-tables/${t}`,{method:"PUT",body:JSON.stringify({enabled:e})})' + "y" * 600 + 'endGun2'
    hits = server._mentions(js, "f.js")
    assert len(hits) == 2 and "endgun-tables" in hits[0]["text"] and "enabled" in hits[0]["text"]
    # Where the app sends its end gun command, not the enum line that names it.
    app = ('e.EndgunApply="endgun-apply",e.EndgunPoll="endgun-poll",' + "z" * 3000
           + 'this._ws.send({command_type:Ze.EndgunApply,payload:{equipment_id:n,endgun_number:i,enabled:r}})')
    f = server._focus(app, "f.js")
    assert len(f) == 1 and f[0]["match"] == ".EndgunApply" and "endgun_number:i,enabled:r" in f[0]["text"]
    model = ('h([y("equipment_id")],l3.prototype,"EquipmentId");h([y("endgun_1_active_table")],l3.prototype,"ActiveTable1");'
             'h([mn("custom_endgun_tables",s3)],l3.prototype,"CustomEndgunTables");')
    got = server._around(model, "f.js", server._MODEL, 3500, 400, 6)
    assert len(got) == 1 and 'y("equipment_id")' in got[0]["text"] and "endgun_1_active_table" in got[0]["text"]


def _endgun_fakes(status=None, pivot_type="pivot-control"):
    """The control fakes plus an end gun status (W-26's real one by default) and endgun-apply capture."""
    import json as _json

    sent, recorded, polls, restore = _control_fakes({"pivot_type": pivot_type})
    applied = []
    eg = dict(status or {"equipment_id": "c6f28e12", "endgun_1_enabled": True, "endgun_2_enabled": True,
                         "endgun_3_enabled": None, "endgun_4_enabled": None, "endgun_1_active_table": None,
                         "endgun_2_active_table": None, "endgun_3_active_table": None, "endgun_4_active_table": None,
                         "endgun_1_active_table_id": "185b8093", "endgun_2_active_table_id": "d035eff8"})

    class WS(_WS):
        async def send(self, m):
            msg = _json.loads(m)
            if msg.get("command_type") == server.ENDGUN_APPLY:
                applied.append(msg["payload"])
                for n in server.ENDGUNS:
                    if msg["payload"].get(f"endgun_{n}_enabled") is not None:
                        eg[f"endgun_{n}_enabled"] = msg["payload"][f"endgun_{n}_enabled"]

    async def ws():
        return WS()

    async def status(ws, eid, timeout=8.0):
        return dict(eg)

    async def topic(ws, eid, topic, timeout):
        return {"status": "successful"}

    saved = (server.ws_session, server.endgun_status, server.ws_topic_status)
    server.ws_session, server.endgun_status, server.ws_topic_status = ws, status, topic

    def restore_all():
        server.ws_session, server.endgun_status, server.ws_topic_status = saved
        restore()

    return applied, recorded, restore_all


def test_endgun_form_is_what_fieldnets_app_sends():
    status = {"equipment_id": "c6f28e12", "endgun_1_enabled": True, "endgun_2_enabled": False, "endgun_3_enabled": None,
              "endgun_4_enabled": None, "endgun_1_active_table": 3, "endgun_2_active_table": None,
              "endgun_3_active_table": None, "endgun_4_active_table": None}
    assert server.endgun_args(status, "c6f28e12", {1: False}) == {
        "equipment_id": "c6f28e12",
        "endgun_1_active_table": 3, "endgun_2_active_table": 1, "endgun_3_active_table": 1, "endgun_4_active_table": 1,
        "endgun_1_enabled": False, "endgun_2_enabled": False, "endgun_3_enabled": None, "endgun_4_enabled": None,
    }


def test_endgun_switch_previews_then_sends_as_the_person():
    applied, recorded, restore = _endgun_fakes()
    try:
        body = {"who": "Sam Crew", "endgun": 1, "enabled": False}
        prev = client.post("/api/pivots/W-26/endgun", json=body, headers=CONTROL).json()
        assert prev["preview"] and prev["would_change"] == {"endgun_1_enabled": {"from": True, "to": False}} and not applied
        assert prev["pivot_will"] == "END GUN 1 OFF" and "next_step" not in prev
        stale = client.post("/api/pivots/W-26/endgun", json={**body, "confirm": True, "preview_token": "old"}, headers=CONTROL)
        assert stale.json().get("preview") and not applied
        res = client.post("/api/pivots/W-26/endgun", json={**body, "confirm": True, "preview_token": prev["preview_token"]},
                          headers=CONTROL).json()
        assert res["applied"] and res["panel_ack"] == "successful" and res["now"]["endgun_1_enabled"] is False, res
        assert applied == [{"equipment_id": "c6f28e12", "endgun_1_active_table": 1, "endgun_2_active_table": 1,
                            "endgun_3_active_table": 1, "endgun_4_active_table": 1, "endgun_1_enabled": False,
                            "endgun_2_enabled": True, "endgun_3_enabled": None, "endgun_4_enabled": None}]
        assert recorded[-1][2:5] == ("portal", "Sam Crew", "End gun 1 off") and recorded[-1][6] == {}  # nothing to watch for
        # Already off: nothing to send.
        again = client.post("/api/pivots/W-26/endgun", json=body, headers=CONTROL).json()
        assert again["would_change"] == {}
    finally:
        restore()


def test_endgun_switch_refuses_what_it_cant_do():
    applied, recorded, restore = _endgun_fakes()
    try:
        r = client.post("/api/pivots/W-26/endgun", json={"who": "Sam", "endgun": 3, "enabled": True}, headers=CONTROL)
        assert r.status_code == 200 and "has no end gun 3" in r.json()["error"]
        for bad in ({"endgun": 1, "enabled": True}, {"who": "Sam", "endgun": 5, "enabled": True},
                    {"who": "Sam", "endgun": True, "enabled": True}, {"who": "Sam", "endgun": 1, "enabled": "off"}):
            assert client.post("/api/pivots/W-26/endgun", json=bad, headers=CONTROL).status_code == 400, bad
        assert client.post("/api/pivots/W-26/endgun", json={"who": "Sam", "endgun": 1, "enabled": False},
                           headers=KEY).status_code == 403
    finally:
        restore()
    applied, recorded, restore = _endgun_fakes(pivot_type="700-series")
    try:
        r = client.post("/api/pivots/W-26/endgun", json={"who": "Sam", "endgun": 1, "enabled": False}, headers=CONTROL)
        assert "isn't supported" in r.json()["error"] and not applied
    finally:
        restore()


def test_plan_shuttle_endpoint():
    fake_fieldnet()
    polls = []

    async def observe(pid, poll):
        polls.append(poll)
        return {"current_angle": 100.0, "rate_conversion_factor": 0.1417 / server.IN_PER_M, "full_run_time": 10.05 * 3600,
                "_fresh": poll}

    real, server._engine_observe = server._engine_observe, observe
    try:
        body = {"pivot": "W-26", "fromDeg": 100, "toDeg": 200, "passes": 2, "waterOn": True, "depthIn": 0.5}
        r = client.post("/api/plan-shuttle", json=body, headers=KEY)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["kind"] == "shuttle" and d["pivot"] == "W-26" and [s["direction"] for s in d["steps"]] == ["forward", "reverse"]
        assert d["settings"] == {"kind": "shuttle", "fromDeg": 100.0, "toDeg": 200.0, "passes": 2, "waterOn": True,
                                 "depthIn": 0.5, "first": None} and polls == [True] and d["position_as_of"]
        assert client.post("/api/plan-shuttle", json={**body, "passes": None}, headers=KEY).json()["shuttle"]["leave_on"]
        for bad in ({**body, "passes": 0}, {**body, "fromDeg": 400}, {**body, "depthIn": None}, {**body, "first": "up"}):
            assert client.post("/api/plan-shuttle", json=bad, headers=KEY).status_code == 400, bad
        assert client.post("/api/plan-shuttle", json={**body, "fromDeg": 250, "toDeg": 300}, headers=KEY).status_code == 422
        assert client.post("/api/plan-shuttle", json={**body, "pivot": "W-99"}, headers=KEY).status_code == 404
        assert client.post("/api/plan-shuttle", json=body).status_code == 401
        # The engine works a shuttle out the same way at start.
        plan = asyncio_run(server._engine_plan("W-26", d["settings"]))
        assert plan["kind"] == "shuttle" and plan["passes"] == 2
    finally:
        server._engine_observe = real


def test_plan_steps_endpoint():
    fake_fieldnet()

    async def observe(pid, poll):
        return {"current_angle": 100.0, "rate_conversion_factor": 0.1417 / server.IN_PER_M, "full_run_time": 10.05 * 3600,
                "_fresh": poll}

    real, server._engine_observe = server._engine_observe, observe
    try:
        body = {"pivot": "W-26", "steps": [{"direction": "forward", "waterOn": True, "depthIn": 0.5, "endDeg": 200},
                                           {"direction": "reverse", "waterOn": False, "endDeg": 150}]}
        r = client.post("/api/plan-steps", json=body, headers=KEY)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["kind"] == "steps" and [s["end_deg"] for s in d["steps"]] == [200.0, 150.0]
        assert d["settings"]["steps"][0] == {"direction": "forward", "water_on": True, "depth_in": 0.5, "end_deg": 200.0, "full_circle": False}
        full = client.post("/api/plan-steps", json={"pivot": "W-26", "steps": [{"direction": "forward", "fullCircle": True}]}, headers=KEY)
        assert full.status_code == 200 and full.json()["steps"][0]["arc_deg"] == 360.0
        for bad in ({**body, "steps": []}, {**body, "steps": [{"direction": "up", "endDeg": 10}]},
                    {**body, "steps": [{"direction": "forward", "waterOn": True, "endDeg": 10}]},
                    {**body, "steps": [{"direction": "forward"}]}, {**body, "steps": "x"}):
            assert client.post("/api/plan-steps", json=bad, headers=KEY).status_code == 400, bad
        assert client.post("/api/plan-steps", json={**body, "steps": [{"direction": "forward", "endDeg": 100}]}, headers=KEY).status_code == 422
        assert client.post("/api/plan-steps", json={**body, "pivot": "W-99"}, headers=KEY).status_code == 404
        assert client.post("/api/plan-steps", json=body).status_code == 401
        plan = asyncio_run(server._engine_plan("W-26", d["settings"]))
        assert plan["kind"] == "steps" and plan["passes"] == 2
        # Saved as the dashboard sent it (camelCase): the engine reads that too.
        saved = asyncio_run(server._engine_plan("W-26", {"kind": "steps", "steps": body["steps"]}))
        assert [s["end_deg"] for s in saved["steps"]] == [200.0, 150.0]
    finally:
        server._engine_observe = real


def test_app_search_finds_code_around_a_word():
    files = [("a.js", "x" * 50 + 'h([y("designed_flow"),C("design:type",Number)],e.prototype,"DesignedFlow")' + "y" * 50),
             ("b.js", "nothing here")]
    hits = server.app_search(files, r"designed.?flow", room=20)
    assert [h["match"] for h in hits] == ["designed_flow", "DesignedFlow"] and hits[0]["file"] == "a.js"
    assert server.app_search(files, "nope") == []


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


def test_water_report():
    fake_fieldnet()
    calls = []
    server._water_cache.clear()

    async def overview(from_date=None, to_date=None, pivots=None):
        return [{"pivot": "W-26", "hours_run": 72.4}, {"pivot": "K-15", "hours_run": 0}]

    async def pivots(max_age_s=60):
        return [dict(W26, system_length=299.6184, latitude=47.16, longitude=-119.05),
                {"id": "k15", "name": "K-15", "system_length": 400.0, "partial_start_angle": 90, "partial_end_angle": 270}]

    async def applied(pid, start, end):
        calls.append(pid)
        return WEDGES

    saved = (server.irrigation_overview, server.get_pivots, server._applied_wedges)
    server.irrigation_overview, server.get_pivots, server._applied_wedges = overview, pivots, applied
    try:
        r = client.get("/api/water?from=2026-11-01&to=2026-11-07", headers=KEY)
        assert r.status_code == 200, r.text
        d = r.json()
        w26 = next(p for p in d["pivots"] if p["name"] == "W-26")
        k15 = next(p for p in d["pivots"] if p["name"] == "K-15")
        # W-26 real Nov wedges: (3.5*31.1 + 3.46*44.1 + 2.99*218.9 + 3.7*65.9) / 360 = 1159.8 / 360 = 3.22"
        assert w26["acres"] == 69.7 and w26["applied_in"] == 3.22 and w26["covered_pct"] == 100.0, w26
        assert w26["min_in"] == 2.99 and w26["max_in"] == 3.7 and w26["acre_in"] == round(3.22 * 69.7, 1)
        assert k15["applied_in"] == 0 and k15["acres"] == round(3.14159265 * 400 ** 2 / 4046.856 / 2, 1)  # half circle
        assert calls == ["c6f28e12"]  # maps only for pivots that ran
        assert d["totals"] == {"hours_run": 72.4, "acre_in": w26["acre_in"], "pivots_run": 1}
        client.get("/api/water?from=2026-11-01&to=2026-11-07", headers=KEY)
        assert calls == ["c6f28e12"]  # cached
        assert client.get("/api/water?from=nope", headers=KEY).status_code == 400
        assert client.get("/api/water?from=2024-01-01&to=2026-11-07", headers=KEY).status_code == 400
        assert client.get("/api/water").status_code == 401
    finally:
        server.irrigation_overview, server.get_pivots, server._applied_wedges = saved
        server._water_cache.clear()


def test_pivot_daily_endpoint():
    fake_fieldnet()

    async def daily(pivot, from_date=None, to_date=None):
        return {"pivot": "W-26", "from": from_date, "to": to_date, "total_hours": 45.0,
                "days": [{"date": "2026-11-03", "hours_run": 20.5}, {"date": "2026-11-04", "hours_run": 24.5}]}

    real, server.daily_report = server.daily_report, daily
    try:
        r = client.get("/api/pivots/W-26/daily?from=2026-11-03&to=2026-11-04", headers=KEY)
        assert r.status_code == 200 and r.json()["total_hours"] == 45.0
        assert client.get("/api/pivots/W-99/daily", headers=KEY).status_code == 404
        assert client.get("/api/pivots/W-26/daily?to=x", headers=KEY).status_code == 400
    finally:
        server.daily_report = real


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
            print(f"ok  {name}")
    print(f"{n} passed")
