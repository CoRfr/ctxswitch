import threading
import time

import httpx
from starlette.testclient import TestClient

from ctxswitch.hub import spend as S
from ctxswitch.hub.api import Hub
from ctxswitch.hub.store import Store

SAINT_URL = "http://saint.local:4000/usage/v1"

META = {"key": "devbox/pi/p1", "host_id": "devbox", "harness": "pi", "session_id": "p1", "title": "pi thing", "cwd": "/r",
        "profile": "saint",
        "repo_root": "/r", "repo_remote": "", "git_branch": "main", "started_at": "2026-10-28T10:00:00Z", "last_activity": "2026-10-28T10:00:00Z"}
TURN = {"idx": 0, "started_at": "2026-10-28T10:00:00Z", "ended_at": "2026-10-28T10:00:09Z", "user_text": "hi", "user_origin": "human",
        "assistant_text": "Which one?", "tally": {"edits": 0, "bash": 0, "reads": 0, "agents": 0, "other": 0, "errors": 0},
        "asks": [{"kind": "plain", "text": "Which one?", "ref": "0:plain", "answered": False, "answer": None, "answered_at": None}],
        "events": [], "complete": True, "offset_end": 10}


def _ingest(c, events, host="devbox", token=None):
    h = {"Authorization": f"Bearer {token}"} if token else {}
    return c.post("/v1/ingest", json={"host_id": host, "events": events}, headers=h)


def test_ingest_query_attention_viewed_and_auth(tmp_path):
    hub = Hub(Store(tmp_path / "h.db"), token="s3cret")
    c = TestClient(hub.app())
    assert c.get("/v1/health").json()["ok"]
    assert _ingest(c, []).status_code == 401
    assert c.get("/v1/sessions").status_code == 401
    r = _ingest(c, [{"seq": 1, "kind": "session", "payload": META},
                    {"seq": 2, "kind": "turns", "payload": {"key": "devbox/pi/p1", "turns": [TURN], "open": None}},
                    {"seq": 3, "kind": "bogus", "payload": {}},
                    {"seq": 4, "kind": "liveness", "payload": {"host_id": "devbox", "sessions": [{"key": "devbox/pi/p1", "status": "idle", "status_since": "2026-10-28T10:00:10Z", "pid": 1, "socket": None}]}}],
                token="s3cret")
    assert r.status_code == 200 and r.json()["acked"] == 4 and r.json()["applied"] == 4
    H = {"Authorization": "Bearer s3cret"}
    s = c.get("/v1/sessions", params={"host": "devbox"}, headers=H).json()["sessions"]
    assert len(s) == 1 and s[0]["live_status"] == "idle" and s[0]["open_asks"][0]["text"] == "Which one?"
    assert c.get("/v1/sessions", params={"host": "laptop"}, headers=H).json()["sessions"] == []
    att = c.get("/v1/attention", headers=H).json()["items"]
    assert len(att) == 1 and att[0]["item"] == "ask"
    one = c.get("/v1/sessions/devbox/pi/p1", headers=H).json()
    assert one["turns"][0]["assistant_text"] == "Which one?" and one["title"] == "pi thing"
    assert c.get("/v1/sessions/nope/x/y", headers=H).status_code == 404
    assert c.post("/v1/sessions/devbox/pi/p1/viewed", json={"at": "2026-10-28T11:00:00Z"}, headers=H).json()["ok"]
    assert c.get("/v1/sessions/devbox/pi/p1", headers=H).json()["last_viewed_at"] == "2026-10-28T11:00:00Z"
    assert [h["host_id"] for h in c.get("/v1/hosts", headers=H).json()] == ["devbox"]
    with c.websocket_connect("/v1/ws?token=s3cret") as ws:
        first = ws.receive_json()
        assert first["change"] == hub.store.change


def test_health_and_a_session_answer_while_SAINT_is_blocked(tmp_path):
    """SAINT's answer arrives only when this test lets it: /v1/health and a session detail answer at once (the session
    without its local numbers), the fetch left behind runs off the hub's event loop — the loop still takes another
    request while it runs — and nothing is left running when the test ends."""
    store = Store(tmp_path / "h.db")
    store.upsert_session(META)
    store.upsert_turns(META["key"], [TURN], None)
    calls, held = [], threading.Event()

    class HeldUp:
        """An httpx transport that holds every answer until ``held`` is set: what a 6 s SAINT looks like from here."""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def handle_request(self, request):
            calls.append(dict(request.url.params))
            held.wait(5)
            return httpx.Response(200, json={"totals": {"energy_cost_usd": 0.5, "tokens": {"input": 10}}})

    hub = Hub(store, token="s3cret", saint=S.SaintUsage(SAINT_URL, transport=HeldUp()))
    c = TestClient(hub.app(), headers={"Authorization": "Bearer s3cret"})
    for path in ("/v1/health", f"/v1/sessions/{META['key']}"):
        t0 = time.monotonic()
        assert c.get(path).status_code == 200 and time.monotonic() - t0 < 0.2, path
    one = c.get(f"/v1/sessions/{META['key']}").json()
    try:
        assert one["spend"]["local"] is None                                    # served without local spend
        deadline = time.monotonic() + 2
        while not calls and time.monotonic() < deadline:
            time.sleep(0.01)
        assert calls, "SAINT was never asked in the background"
        # the fetch is a worker thread's, not the event loop's: the loop still takes requests while it runs
        assert c.get("/v1/health").status_code == 200 and not held.is_set()
        held.set()                                                               # let the fetches answer
    finally:
        hub.saint.close()                                                        # never leave the threads running
