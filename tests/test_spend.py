"""Spend: pricing a session's turns, SAINT's local energy, /v1/spend, and the pool-job parent links behind the jobs."""

import socketserver
import threading
import time

import httpx
import pytest
from starlette.testclient import TestClient

from ctxswitch.hub import spend as S
from ctxswitch.hub.api import Hub
from ctxswitch.hub.store import Store
from ctxswitch.common.config import Config, SeatConfig, load

H = {"Authorization": "Bearer t"}
DAY, NEXT = "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"
IN_DAY = "2026-01-02T10:00:00Z"
P, CHILD, PI, SH, OLD = "laptop/claude/p", "laptop/claude/j1", "laptop/pi/x1", "laptop/shell/s1", "laptop/claude/old"
SAINT_URL = "http://saint.local:4000/usage/v1"


def _sess(store, key, *, profile="", when=IN_DAY, started=None, live=False, **meta):
    h, harness, sid = key.split("/")
    m = {"key": key, "host_id": h, "harness": harness, "session_id": sid, "title": sid, "cwd": "/r", "repo_root": "/r",
         "repo_remote": "git@github.com:me/proj.git", "git_branch": "main", "started_at": started or when,
         "last_activity": when, **({"profile": profile} if profile else {}), **meta}
    store.upsert_session(m)
    if live:
        store.set_liveness(h, [{"key": key, "status": "idle", "status_since": when, "pid": 1, "socket": "/x"}])


def _turn(idx, t=IN_DAY, model="claude-opus-5-5", usage=None, cost=None):
    return {"idx": idx, "started_at": t, "ended_at": t, "user_text": "go", "user_origin": "human", "assistant_text": "ok",
            "tally": {}, "asks": [], "events": [], "complete": True, "offset_end": idx * 100 + 10,
            "usage": usage, "model": model, "cost_usd": cost}


def _u(i=0, o=0, cr=0, cc=0):
    return {"input": i, "output": o, "cache_read": cr, "cache_creation": cc}


def _hub(store, saint=None, prices=None):
    return TestClient(Hub(store, token="t", saint=saint, prices=prices or {}).app(), headers=H)


def _saint(totals=None, jobs=None):
    """A SaintUsage whose cache already holds the window SAINT would answer with (the URL only has to look real):
    the report path reads the cache and never waits, so a test pre-fills it rather than letting a fetch run."""
    s = S.SaintUsage(SAINT_URL)
    s._cache[(s.url, (("from", "later"), ("to", "later")))] = (S.time.time(), {"totals": totals or {}, "jobs": jobs or []})
    s.window = lambda f, t: {"totals": totals or {}, "jobs": jobs or []}       # tests never reach the network
    return s


class _SlowTransport:
    """An httpx transport that holds each answer until ``gate`` is set: what a 6 s SAINT looks like from here. Nothing
    sleeps a fixed length, so a test that releases the gate leaves no thread running behind it."""

    def __init__(self, gate, calls, body=None):
        self.gate, self.calls, self.body = gate, calls, body
        self.body = body or {"totals": {"energy_cost_usd": 0.7, "tokens": {"input": 10}}}

    def wait(self, n=1, timeout=20):
        """Wait until ``n`` answers have been asked for. The fetches run on the refresher thread, so a test that wants
        to see the queue holds waits here rather than racing the thread that fills it."""
        _wait_until(lambda: len(self.calls) >= n, timeout, f"{n} answers to be asked for")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def handle_request(self, request):
        self.calls.append(dict(request.url.params))
        self.gate.wait(20)
        return httpx.Response(200, json=self.body)


def _hung_server():
    """A socket that takes the request and never answers: what a SAINT that stops answering looks like from here. httpx's
    timeout is its own deadline on the connection, and a mock transport never goes near one, so this is the only honest
    way to see one fire. The listener is closed at the end of the test, not left running."""
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), socketserver.BaseRequestHandler)

    class _Quiet(socketserver.BaseRequestHandler):
        """Read the request, then say nothing until the peer gives up."""

        def handle(self):
            self.request.settimeout(30)
            try:
                while self.request.recv(4096):
                    pass
            except OSError:
                pass

    srv.RequestHandlerClass = _Quiet
    threading.Thread(target=srv.serve_forever, name="saint-hung", daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/usage/v1"


class _NoThread:
    """A thread that cannot be started: what a box out of threads looks like from a fetch."""

    def __init__(self, **kw):
        self.kw = kw

    def start(self):
        raise RuntimeError("can't start new thread")


def _wait_for_thread(s):
    """Wait until ``s`` has started its refresher (bounded): the reads answer at once, so a test that means to see the
    refresher behind them waits here rather than racing the thread that starts it."""
    _wait_until(lambda: s._refresher is not None, what="the refresher to start")


def _saint_on(gate, calls, **kw):
    """A SaintUsage whose answers wait on ``gate``; ``calls`` collects what SAINT was asked for. The rest go to
    SaintUsage: ``timeout``, ``ttl``, …"""
    return S.SaintUsage(SAINT_URL, transport=_SlowTransport(gate, calls), **kw)


def _key(s, **params):
    """The cache key SaintUsage builds for ``params`` — what a test passes to ``_fetch`` directly."""
    return (s.url, tuple(sorted(params.items())))


def _client_failure(reason):
    """``True`` when ``reason`` is httpx's own account of a fetch that could not complete: a deadline (ReadTimeout), or
    a connection that went (ReadError, ConnectError, ConnectTimeout, WriteError). Which one a hung peer produces
    depends on where in the exchange it stopped answering, so a test that pins one of them pins the fake rather than
    the behaviour."""
    return isinstance(reason, str) and reason.split(":", 1)[0] in ("ReadTimeout", "ReadError", "ConnectError",
                                                                   "ConnectTimeout", "WriteError")


def _wait_until(fn, timeout=3.0, what="a SAINT fetch"):
    """Wait (bounded) until ``fn`` holds: nothing here waits open-ended."""
    deadline = S.time.time() + timeout
    while S.time.time() < deadline:
        if fn():
            return
        S.time.sleep(0.01)
    raise AssertionError(f"{what} never happened")


def _settle(s, timeout=3.0):
    """Wait (bounded) until ``s``'s refresher owes no fetch and is running none."""
    _wait_until(lambda: not s._queued and s._running is None, timeout, "the refresher to finish")


# -- pricing -----------------------------------------------------------------------------------------------------
def test_norm_model_canonicalizes_what_a_transcript_names():
    assert S.norm_model("us.anthropic.claude-opus-5-5") == "claude-opus-5-5"
    assert S.norm_model("anthropic.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5-20251001"
    assert S.norm_model("saint/saint-auto") == "saint/saint-auto"        # a machine, not our cloud: stays put
    assert S.norm_model("bedrock/claude-sonnet-5") == "claude-sonnet-5"


def test_rates_for_matches_the_longest_prefix():
    assert S.rates_for("claude-haiku-4-5-20251001") == S.RATES["claude-haiku-4-5"]
    assert S.rates_for("us.anthropic.claude-opus-5-5")["input"] == 4.4
    assert S.rates_for("qwen3") is None and S.rates_for("") is None
    assert S.rates_for("claude-opus-5-5", {"claude-opus-5-5": {"input": 1.0}}) == {"input": 1.0}


def test_price_is_tokens_per_million_times_the_rate():
    rates = S.rates_for("claude-opus-5-5")
    assert S.price(_u(i=1_000_000, cr=2_000_000), rates) == pytest.approx(4.4 + 0.44)
    assert S.price(_u(), rates) == 0.0
    with pytest.raises(KeyError):                                        # tokens of a type with no rate: unpriced
        S.price(_u(i=10), {"output": 1.0})


def test_session_spend_counts_tokens_whether_or_not_they_priced_out():
    t = lambda i, m, **kw: _turn(i, model=m, usage=_u(i=1_000_000, o=1_000_000), **kw)
    d = S.session_spend([t(0, "claude-opus-5-5"), t(1, "claude-opus-5-5")])
    assert d["usd"] == pytest.approx(2 * 4.4 + 2 * 22.0) and d["tokens"] == 4_000_000   # 2M in, 2M out
    assert d["by_type"] == _u(i=2_000_000, o=2_000_000) and d["unpriced"] is False

    pi = S.session_spend([_turn(0, model="saint/saint-auto", usage=_u(i=500_000), cost=0.5)])
    assert pi["usd"] == pytest.approx(0.5) and pi["tokens"] == 500_000    # pi priced itself; its tokens still count

    free = S.session_spend([t(0, "saint/saint-auto")])
    assert free["usd"] is None and free["unpriced"] and free["tokens"] == 2_000_000
    assert S.session_spend([])["usd"] is None and S.session_spend([])["tokens"] == 0


def test_hub_prices_override_the_table_for_a_model():
    prices = {"my-model": {"input": 1.0, "output": 2.0, "cache_read": 0.0, "cache_creation": 0.0}}
    d = S.session_spend([_turn(0, model="my-model", usage=_u(i=1_000_000, o=1_000_000))], prices=prices)
    assert d["usd"] == pytest.approx(3.0) and d["unpriced"] is False
    assert S.session_spend([_turn(0, model="claude-opus-5-5", usage=_u(i=1_000_000))], prices=prices)["usd"] == pytest.approx(4.4)


# -- SAINT's usage endpoint --------------------------------------------------------------------------------------
def test_the_reason_reported_is_the_one_for_the_url_that_was_asked_about():
    """A report's reason is its own URL's: a URL never asked about has none — however many others failed — one whose
    fetch failed and has since recovered has none, and the number it would have replaced survives a failure."""
    calls = []

    def broken(request):
        calls.append(dict(request.url.params))
        if dict(request.url.params).get("session") == "abc":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"totals": {"energy_cost_usd": 0.5}})

    s = S.SaintUsage(SAINT_URL, transport=httpx.MockTransport(broken))
    old = S.time.time() - s.ttl - 1                                    # both entries are past the ttl: refreshes due
    win = _key(s, **{"from": DAY[:10], "to": NEXT[:10]})
    s._cache[win] = (old, {"totals": {"energy_cost_usd": 0.4}})
    s._cache[_key(s, session="abc")] = (old, {"totals": {"energy_cost_usd": 0.7}})
    assert s.session("abc")["totals"]["energy_cost_usd"] == 0.7            # both answer from the cache at once
    assert s.window(DAY, NEXT)["totals"]["energy_cost_usd"] == 0.4
    assert s.why({"session": "never asked"}) is None                        # a URL never asked about has no reason,
    _wait_until(lambda: len(calls) == 2, what="both URLs to be fetched")
    _settle(s)
    assert s.why({"session": "abc"}).startswith("ConnectError:")            # the session's fetch failed
    assert s.session("abc")["totals"]["energy_cost_usd"] == 0.7            # and kept the number it would have replaced
    _wait_until(lambda: s.window(DAY, NEXT)["totals"]["energy_cost_usd"] == 0.5, what="the window's fetch to land")
    _settle(s)
    assert s.why({"from": DAY[:10], "to": NEXT[:10]}) is None               # the window's fetch succeeded
    s._cache[win] = (s._cache[win][0] - s.ttl - 1, s._cache[win][1])        # the window's entry goes stale again
    s.window(DAY, NEXT)                                                    # a request asks for it again
    _settle(s)                                                             # its fetch runs, and answers
    assert s.why({"from": DAY[:10], "to": NEXT[:10]}) is None               # and no reason sticks beside it
    s.close()


def test_a_session_fetch_that_fails_puts_no_reason_on_a_report_for_another_window(tmp_path):
    """A session's own URL fails while the report answers a window it was never asked about: the report has no reason.
    With a reason that stood in for one never asked, this printed the session's ConnectError beside "local —"."""
    store = Store(tmp_path / "h.db")
    _sess(store, PI)
    store.upsert_turns(PI, [_turn(0, model="saint/saint-auto", usage=_u(i=10))], None)
    seen = []

    def handler(request):
        p = dict(request.url.params)
        seen.append(p)
        if "session" in p:                                       # the session's own URL: refused
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"totals": {"energy_cost_usd": 0.5, "tokens": {"input": 10}}})

    saint = S.SaintUsage(SAINT_URL, transport=httpx.MockTransport(handler))
    hub = Hub(store, token="t", saint=saint)
    c = TestClient(hub.app(), headers=H)
    try:
        assert c.get(f"/v1/sessions/{PI}", headers=H).json()["spend"]["local"] is None   # no local numbers yet
        _wait_until(lambda: any("session" in p for p in seen), what="the session detail to reach SAINT")
        _wait_until(lambda: _key(saint, session="x1") in saint._errors, what="the session's fetch to be refused")
        assert saint.why({"session": "x1"}).startswith("ConnectError:")     # that URL has its own reason
        win = _key(saint, **{"from": DAY[:10], "to": NEXT[:10]})
        assert win not in saint._cache                                          # the report's window was never asked
        body = c.get("/v1/spend", params={"from": DAY, "to": NEXT}, headers=H).json()
        assert body["local"]["error"] is None                                    # no reason stands in for it
        assert body["local"]["source"] is None and body["local"]["energy_usd"] is None
        _wait_until(lambda: win in saint._cache, what="the report's window to be fetched")
        _settle(saint)
        body = c.get("/v1/spend", params={"from": DAY, "to": NEXT}, headers=H).json()
        assert body["local"]["source"] == "saint" and body["local"]["error"] is None   # no reason, and the number
        assert body["local"]["energy_usd"] == pytest.approx(0.5)
    finally:
        hub.saint.close()


def test_saint_usage_fills_its_cache_in_the_background_and_never_waits():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"totals": {"energy_cost_usd": 1.0, "tokens": {"input": 10}}})

    s = S.SaintUsage(SAINT_URL, transport=httpx.MockTransport(handler))
    win = {"from": "2026-01-02", "to": "2026-01-03"}
    t0 = time.monotonic()
    assert s.window("2026-01-02T23:30:00Z", "2026-01-03T00:30:00Z") is None           # cold: nothing to return yet
    assert time.monotonic() - t0 < 0.05                                              # the fetch didn't hold the call
    _wait_until(lambda: s.window("2026-01-02T23:30:00Z", "2026-01-03T00:30:00Z") is not None,
                what="the background fetch to land in the cache")
    assert s.window("2026-01-02T23:30:00Z", "2026-01-03T00:30:00Z")["totals"]["energy_cost_usd"] == 1.0
    assert seen == [{"from": "2026-01-02", "to": "2026-01-03"}]                       # dates, UTC, one fetch
    assert s.session("abc") is None                                                 # a second URL: fetched, not waited for
    _wait_until(lambda: s.session("abc") is not None, what="the session's fetch to land")
    assert seen[-1] == {"session": "abc"} and s.why(win) is None and s.why({"session": "abc"}) is None
    s.close()
    assert S.SaintUsage("").window(DAY, NEXT) is None                                 # no endpoint configured


def test_a_blocked_fetch_does_not_block_a_call_and_the_next_one_gets_the_value():
    """A SAINT that takes seconds costs the caller nothing: the call answers at once with what there is, the fetch runs
    behind it, and the next call gets the number."""
    gate, calls = threading.Event(), []
    s = _saint_on(gate, calls, timeout=5.0)
    t0 = time.monotonic()
    assert s.session("abc") is None and time.monotonic() - t0 < 0.05      # a call never waits on the fetch
    _wait_until(lambda: calls, what="the fetch to start")
    assert s.session("abc") is None and len(calls) == 1                   # one fetch, still running, not waited for
    assert s._running == _key(s, session="abc") and s.why({"session": "abc"}) is None    # still going: nothing failed
    gate.set()
    _wait_until(lambda: s.session("abc") is not None, what="the fetch to land")
    assert s.session("abc") == {"totals": {"energy_cost_usd": 0.7, "tokens": {"input": 10}}}
    assert len(calls) == 1 and s.why({"session": "abc"}) is None           # the fresh cache answered it
    s.close()


def test_calls_during_one_in_flight_refresh_start_only_one_fetch_of_that_url():
    """The same URL is never fetched twice while its fetch runs, however many calls ask for it; a different URL waits
    its turn rather than being fetched alongside."""
    gate, calls = threading.Event(), []
    s = _saint_on(gate, calls)
    win = _key(s, **{"from": DAY[:10], "to": NEXT[:10]})
    for _ in range(5):                                          # however many calls ask, one URL is queued once
        assert s.session("abc") is None and s.window(DAY, NEXT) is None
    abc = _key(s, session="abc")
    _wait_until(lambda: s._running is not None, what="a fetch to be running")
    assert {s._running, *s._queued} == {abc, win} and len(s._queued) == 1        # what the queue actually holds:
    assert s._queued.isdisjoint((s._running,))                              # one running, one waiting, no overlap
    before = len(s._queued)
    s.session("abc"); s.window(DAY, NEXT)                                 # asked for again while a fetch runs
    assert len(s._queued) == before and s._queued.isdisjoint((s._running,))      # neither is queued a second time
    assert len(calls) == 1 and s.why({"session": "abc"}) is None
    gate.set()
    _wait_until(lambda: len(calls) == 2, what="the queued URL to be fetched")
    _wait_until(lambda: s.session("abc") is not None and s.window(DAY, NEXT) is not None, what="both to land")
    _settle(s)
    # one fetch per URL, whichever the refresher took first: it owes each queued URL once, not in any order
    assert sorted(calls, key=repr) == sorted([{"session": "abc"}, {"from": DAY[:10], "to": NEXT[:10]}], key=repr)
    assert s.why({"session": "abc"}) is None and s.why({"from": DAY[:10], "to": NEXT[:10]}) is None


def test_a_stale_value_keeps_answering_while_its_refresh_is_in_flight():
    """The brief's shape: an expired entry gives what there is and leaves the refresh to the background, so a report
    during a slow or failing SAINT still shows the last good number instead of a blank."""
    gate, calls = threading.Event(), []
    s = _saint_on(gate, calls)
    key = _key(s, **{"from": DAY[:10], "to": NEXT[:10]})
    s._cache[key] = (S.time.time() - s.ttl - 1, {"totals": {"energy_cost_usd": 0.4}})     # stale: a refresh is due
    t0 = time.monotonic()
    assert s.window(DAY, NEXT)["totals"]["energy_cost_usd"] == 0.4
    assert time.monotonic() - t0 < 0.05                      # the stale value answered without waiting for SAINT
    _wait_until(lambda: calls, what="the refresh to start")
    assert s.window(DAY, NEXT)["totals"]["energy_cost_usd"] == 0.4 and s._running == key
    gate.set()
    _wait_until(lambda: s.window(DAY, NEXT)["totals"]["energy_cost_usd"] == 0.7, what="the refresh to land")


def test_a_refresh_that_gives_up_keeps_the_value_it_would_have_replaced():
    """A fetch ends at httpx's deadline whether or not SAINT answered: the entry it would have replaced is still what
    the report shows, its reason is recorded, and the URL is fetchable again — a Saint that is down costs freshness."""
    srv, url = _hung_server()
    try:
        s = S.SaintUsage(url, timeout=0.3)
        key = (s.url, (("session", "abc"),))
        s._cache[key] = (S.time.time() - s.ttl - 1, {"totals": {"energy_cost_usd": 0.9}})
        assert s.session("abc")["totals"]["energy_cost_usd"] == 0.9        # the stale value answers at once
        _wait_until(lambda: s.why({"session": "abc"}) is not None, what="the deadline to end the fetch")
        assert _client_failure(s.why({"session": "abc"}))                    # and that URL is the one blamed
        assert s.session("abc")["totals"]["energy_cost_usd"] == 0.9        # the value it would have replaced is kept
        assert len(s._cache) == 1                                         # nothing cached over it
        _settle(s)
        assert s._queued == set() and s._running is None                   # nothing stranded: the queue drained
    finally:
        s.close()
        srv.shutdown()
        srv.server_close()


def test_a_hung_SAINT_costs_at_most_one_timeout_per_url_and_never_exhausts_the_refresher():
    """Every URL gets its turn: no fetch waits on another, so a Saint that stops answering costs the hub its freshness
    — one httpx timeout per URL — and never strands a URL or holds anything open-ended."""
    srv, url = _hung_server()
    try:
        s = S.SaintUsage(url, timeout=0.3)
        assert s.session("abc") is None and s.session("def") is None and s.window(DAY, NEXT) is None
        _wait_until(lambda: s.why({"session": "abc"}) is not None, what="the first deadline to end its fetch")
        _wait_until(lambda: s.why({"from": DAY[:10], "to": NEXT[:10]}) is not None, what="the last URL's deadline")
        _settle(s)                                             # the queue drained: no fetch waits on another fetch
        assert s._queued == set() and not s._cache and s.session("abc") is None
        assert all(_client_failure(s.why(p)) for p in ({"session": "abc"}, {"session": "def"},
                                                       {"from": DAY[:10], "to": NEXT[:10]}))
    finally:
        s.close()
        srv.shutdown()
        srv.server_close()


def test_a_failing_refresh_keeps_the_previous_value_and_says_why():
    def first(request):
        return httpx.Response(200, json={"totals": {"energy_cost_usd": 0.4}})

    def broken(request):
        raise httpx.ConnectError("connection refused")

    s = S.SaintUsage(SAINT_URL, transport=httpx.MockTransport(first))
    key = _key(s, **{"from": DAY[:10], "to": NEXT[:10]})
    s._fetch(key)                                         # the first fetch fills the cache
    s.transport = httpx.MockTransport(broken)            # SAINT goes down before the ttl expires
    s._cache[key] = (S.time.time() - s.ttl - 1, s._cache[key][1])   # the entry is stale now: a refresh is due
    s.window(DAY, NEXT)                                  # what a request does: the stale value now, a refresh behind it
    _wait_until(lambda: s.why({"from": DAY[:10], "to": NEXT[:10]}) is not None, what="the refresh to fail")
    assert s.why({"from": DAY[:10], "to": NEXT[:10]}).startswith("ConnectError:")
    _settle(s)
    assert s.window(DAY, NEXT)["totals"]["energy_cost_usd"] == 0.4          # the last good number, with the reason
    s.close()


def test_a_key_whose_refresh_could_not_start_is_fetched_again(monkeypatch):
    """A box out of threads must not strand a URL for the life of the process: the reason is recorded, the URL stays
    queued rather than marked as being fetched, and once threads can start again it is fetched."""
    asked = []

    def handler(request):
        asked.append(dict(request.url.params))
        return httpx.Response(200, json={"totals": {"energy_cost_usd": 0.2}})

    monkeypatch.setattr(S.threading, "Thread", _NoThread)
    s = S.SaintUsage(SAINT_URL, transport=httpx.MockTransport(handler))
    assert s.session("abc") is None                                     # served without local spend
    _wait_until(lambda: s.why({"session": "abc"}) is not None, what="the reason to be recorded")
    assert s.why({"session": "abc"}).startswith("RuntimeError:")
    assert s._running is None and _key(s, session="abc") in s._queued    # queued, not stranded as running

    monkeypatch.undo()
    s2 = S.SaintUsage(SAINT_URL, transport=httpx.MockTransport(handler))
    assert s2.session("abc") is None
    _wait_until(lambda: asked, what="the URL to be fetched once threads start again")
    assert asked == [{"session": "abc"}] and s2.why({"session": "abc"}) is None


def test_every_url_wants_a_refresh_is_queued_once_and_none_is_queued_after_close():
    """The queue holds each URL once however often it is asked, and a closed instance asks for nothing more: it stops
    fetching even for a URL whose entry is stale, and nothing is left waiting behind it."""
    gate, calls = threading.Event(), []
    s = _saint_on(gate, calls)
    assert s.session("abc") is None and s.session("def") is None and s.window(DAY, NEXT) is None   # answered at once
    s.transport.wait(1)                                          # one fetch under way, the rest waiting their turn
    assert {s._running, *s._queued} == {_key(s, session="abc"), _key(s, session="def"),
                                        _key(s, **{"from": DAY[:10], "to": NEXT[:10]})}
    assert len(calls) == 1 and len(s._queued) == 2 and s._queued.isdisjoint((s._running,))  # one running, two waiting
    for _ in range(5):                                     # however often they are asked, each URL is queued once
        s.session("abc"); s.session("def"); s.window(DAY, NEXT)
    assert len(calls) == 1 and len(s._queued) == 2 and s._queued.isdisjoint((s._running,))
    _wait_for_thread(s)                                             # one refresher for all three, not one each
    gate.set()
    _settle(s)
    assert len(calls) == 3                                              # fetched once each, one at a time
    s.close()
    assert s._closed and not s._queued and s._refresher is not None               # closed, drained, refresher stopped
    stale = _key(s, session="stale")
    s._cache[stale] = (S.time.time() - s.ttl - 1, {"totals": {"energy_cost_usd": 0.4}})
    assert s.session("stale")["totals"]["energy_cost_usd"] == 0.4                 # a closed one still serves what it has
    assert not s._queued and len(calls) == 3                                       # and fetches nothing more


def test_saint_usage_reports_a_failure_as_none_with_a_reason():
    def handler(request):
        raise httpx.ConnectError("connection refused")

    s = S.SaintUsage(SAINT_URL, transport=httpx.MockTransport(handler))
    assert s.window(DAY, NEXT) is None
    _wait_until(lambda: s.why({"from": DAY[:10], "to": NEXT[:10]}) is not None, what="the failure to be reported")
    assert s.why({"from": DAY[:10], "to": NEXT[:10]}).startswith("ConnectError:")
    s.close()


def test_usage_url_defaults_to_the_preferred_seat_box():
    cfg = Config()
    cfg.seats = [SeatConfig(url="http://other.local:4000/v1", priority=1), SeatConfig(url="http://saint.local:8000/v1/", priority=5)]
    assert cfg.hub.usage_endpoint(cfg.seats) == "http://other.local:4000/usage/v1"
    cfg.hub.usage_url = "http://box:1/usage/v1"
    assert cfg.hub.usage_endpoint(cfg.seats) == "http://box:1/usage/v1"
    cfg.hub.usage_url = False                                          # `usage_url = false` in the file: no local
    assert cfg.hub.usage_endpoint(cfg.seats) == ""
    cfg.hub.usage_url, cfg.seats = "", [SeatConfig(url="http://127.0.0.1:4000/v1")]
    cfg.seats[0].priority = 0
    assert cfg.hub.usage_endpoint(cfg.seats) == "http://127.0.0.1:4000/usage/v1"


# -- the store's side --------------------------------------------------------------------------------------------
def test_pool_job_columns_round_trip_and_link(tmp_path):
    store = Store(tmp_path / "hub.db")
    _sess(store, P)
    _sess(store, CHILD, parent_key=P, job="sa-7-j1", job_status="ok", job_brief="brief.md", started="2026-01-02T11:00:00Z")
    _sess(store, "laptop/claude/j2", parent_key=P, job="sa-7-j2", started="2026-01-02T12:00:00Z")
    for k in (P, CHILD, "laptop/claude/j2"):
        store.upsert_turns(k, [_turn(0)], None)
    assert store.children(P) == ["laptop/claude/j2", CHILD]             # newest started_at first
    rows = {r["key"]: r for r in store.sessions()}
    assert (rows[CHILD]["parent_key"], rows[CHILD]["job"], rows[CHILD]["job_status"]) == (P, "sa-7-j1", "ok")
    assert (rows[P]["children"], rows[CHILD]["children"]) == (2, 0)
    one = store.session(P)
    assert one["children_keys"] == ["laptop/claude/j2", CHILD] and one["children"] == 2
    store.upsert_turns(CHILD, [_turn(0, usage=_u(i=1_000_000, o=1_000_000))], None)
    assert store.session(CHILD)["spend"]["by_type"] == _u(i=1_000_000, o=1_000_000)
    assert store.session(CHILD)["spend"]["model"] == "claude-opus-5-5"


def test_an_older_database_gains_the_columns(tmp_path):
    import sqlite3
    db = tmp_path / "hub.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE sessions (key TEXT PRIMARY KEY, host_id TEXT NOT NULL, harness TEXT NOT NULL, "
                      "session_id TEXT NOT NULL, meta TEXT NOT NULL, title TEXT, cwd TEXT, repo_root TEXT, "
                      "repo_remote TEXT, git_branch TEXT, started_at TEXT, last_activity TEXT, "
                      "ended INTEGER NOT NULL DEFAULT 0, live_status TEXT NOT NULL DEFAULT 'unknown', status_since TEXT, "
                      "pid INTEGER, socket TEXT, last_viewed_at TEXT, updated REAL NOT NULL);")
    con.commit(); con.close()
    store = Store(db)
    _sess(store, P, parent_key="laptop/claude/other", job="sa-1")
    store.upsert_turns(P, [_turn(0)], None)
    assert store.children("laptop/claude/other") == [P] and store.sessions()[0]["job"] == "sa-1"


# -- /v1/spend ---------------------------------------------------------------------------------------------------
def _corpus(store):
    _sess(store, P, profile="bedrock")
    store.upsert_turns(P, [_turn(0, usage=_u(i=1_000_000, o=1_000_000)), _turn(1, "2026-01-02T11:00:00Z",
                                                                              model="claude-sonnet-5", usage=_u(i=500_000))], None)
    _sess(store, CHILD, profile="max", parent_key=P, job="sa-9-j1", job_status="ok", job_brief="runtime.md",
          job_tokens=_u(i=500_000, o=250_000, cr=250_000), job_dur_s=72, job_turns=30)
    store.upsert_turns(CHILD, [_turn(0, model="saint/saint-auto", usage=_u(i=200_000))], None)
    _sess(store, PI)
    store.upsert_turns(PI, [_turn(0, model="saint/saint-auto", usage=_u(i=400_000), cost=0.5)], None)
    _sess(store, "laptop/pi/x2")                                           # a local model pi did not price: tokens, no $
    store.upsert_turns("laptop/pi/x2", [_turn(0, model="saint/saint-auto", usage=_u(i=200_000))], None)
    _sess(store, SH)
    store.upsert_turns(SH, [_turn(0, model="", usage=None)], None)
    _sess(store, OLD, profile="bedrock", when="2026-01-01T10:00:00Z")
    store.upsert_turns(OLD, [_turn(0, "2026-01-01T10:00:00Z", usage=_u(i=9_000_000))], None)


def _window_totals():
    return {"energy_cost_usd": 1.0, "requests": 342, "tokens_by_type": _u(i=5_000_000, o=2_000_000, cr=3_000_000)}


def test_spend_totals_the_window_by_account_and_model(tmp_path):
    store = Store(tmp_path / "hub.db")
    _corpus(store)
    c = _hub(store, saint=_saint(_window_totals()))
    body = c.get("/v1/spend", params={"from": DAY, "to": NEXT}).json()
    assert body["window"] == {"from": DAY, "to": NEXT}
    # opus turn 4.4+22, sonnet turn 1.1, pi's own 0.50; pi's unpriced saint turn and the shell add tokens, no $;
    # CHILD is a pool job: its turns ran locally, so nothing of it is cloud
    assert body["cloud"]["usd"] == pytest.approx(27.5 + 0.5)
    assert body["cloud"]["tokens"] == _u(i=2_100_000, o=1_000_000)
    assert [a["account"] for a in body["cloud"]["by_account"]] == ["bedrock", "pi"]            # by $, then tokens
    assert body["cloud"]["by_account"][1]["sessions"] == 2 and "local-pool" not in [a["account"] for a in body["cloud"]["by_account"]]
    assert body["cloud"]["by_account"][0]["usd"] == pytest.approx(27.5) and body["cloud"]["by_account"][0]["sessions"] == 1
    assert {m["model"]: m["priced"] for m in body["cloud"]["by_model"]}["saint/saint-auto"] is False
    assert body["unpriced_models"] == ["saint/saint-auto"]
    assert body["rates"] == "default"
    assert body["total_usd"] == pytest.approx(28.0 + 1.0)               # cloud + SAINT's energy
    assert [s["key"] for s in body["sessions"]][0] == P and body["sessions"][0]["usd"] == pytest.approx(27.5)
    assert SH not in [s["key"] for s in body["sessions"]]              # the shell recorded nothing: not a spend row


def test_spend_local_energy_and_the_pool_jobs(tmp_path):
    store = Store(tmp_path / "hub.db")
    _corpus(store)
    c = _hub(store, saint=_saint(_window_totals()))
    body = c.get("/v1/spend", params={"from": DAY, "to": NEXT}).json()
    local = body["local"]
    assert (local["energy_usd"], local["tokens"], local["requests"], local["source"]) == (1.0, 10_000_000, 342, "saint")
    assert local["price_as"] == "claude-opus-5-5" and local["error"] is None
    assert local["if_cloud_usd"] == pytest.approx(5 * 4.4 + 2 * 22 + 3 * 0.22)
    (job,) = body["jobs"]
    assert (job["job"], job["status"], job["brief"], job["parent_key"], job["turns"], job["dur_s"]) == \
           ("sa-9-j1", "ok", "runtime.md", P, 30, 72)
    assert job["parent_title"] == "p" and job["tokens"] == 1_000_000
    assert job["local_usd"] == pytest.approx(1.0 * 1_000_000 / 10_000_000)          # the window's $/token
    assert job["if_cloud_usd"] == pytest.approx(0.5 * 4.4 + 0.25 * 22 + 0.25 * 0.22)


def test_spend_filters_by_window_and_host_and_validates_the_timestamps(tmp_path):
    store = Store(tmp_path / "hub.db")
    _corpus(store)
    _sess(store, "desk/claude/d1", when=IN_DAY)
    store.upsert_turns("desk/claude/d1", [_turn(0, usage=_u(i=1_000_000))], None)
    c = _hub(store)
    url = lambda **p: c.get("/v1/spend", params=p)   # "from" is a keyword: pass it in a dict
    assert c.get("/v1/spend").status_code == 200                                  # defaults: the last day
    assert url(**{"from": "not-a-timestamp"}).status_code == 400 and url(to="nope").status_code == 400
    assert url(**{"from": DAY, "to": DAY}).status_code == 400                                # from must be before to
    assert TestClient(Hub(store, token="t").app()).get("/v1/spend").status_code == 401   # auth required
    day = url(**{"from": DAY, "to": NEXT}).json()
    assert OLD not in [s["key"] for s in day["sessions"]]                          # last year's turns are out
    assert day["cloud"]["tokens"] == _u(i=3_100_000, o=1_000_000)             # the corpus's 2.1M + desk's 1M
    half = url(**{"from": "2026-01-02T10:30:00Z", "to": NEXT}).json()              # only turns that started after it
    assert half["cloud"]["tokens"] == _u(i=500_000) and half["cloud"]["usd"] == pytest.approx(1.1)
    desk = url(**{"from": DAY, "to": NEXT}, host="desk").json()
    assert [s["key"] for s in desk["sessions"]] == ["desk/claude/d1"] and desk["cloud"]["usd"] == pytest.approx(4.4)
    assert url(**{"from": DAY, "to": NEXT}, host="nobody").json()["cloud"]["usd"] == 0.0


def test_spend_reports_the_cloud_when_SAINT_is_unreachable(tmp_path):
    store = Store(tmp_path / "hub.db")
    _corpus(store)
    saint = S.SaintUsage("http://saint.local:4000/usage/v1")
    saint._errors[_key(saint, **{"from": DAY[:10], "to": NEXT[:10]})] = "ConnectError: connection refused"
    saint.window = lambda f, t: None                             # the window's fetch fails, and says why
    body = _hub(store, saint=saint).get("/v1/spend", params={"from": DAY, "to": NEXT}).json()
    assert body["local"]["energy_usd"] is None and body["local"]["error"] == "ConnectError: connection refused"
    assert body["local"]["source"] is None and body["local"]["if_cloud_usd"] is None
    assert body["total_usd"] == pytest.approx(body["cloud"]["usd"])               # cloud only
    assert body["jobs"][0]["local_usd"] is None and body["jobs"][0]["if_cloud_usd"] is not None


def test_spend_without_a_usage_endpoint_has_no_local_at_all(tmp_path):
    store = Store(tmp_path / "hub.db")
    _corpus(store)
    body = _hub(store, saint=S.SaintUsage("")).get("/v1/spend", params={"from": DAY, "to": NEXT}).json()
    assert body["local"] == {"energy_usd": None, "if_cloud_usd": None, "tokens": 0, "requests": 0,
                             "price_as": "claude-opus-5-5", "source": None, "error": None}


def test_spend_lists_a_job_saint_knows_that_the_ledger_never_linked(tmp_path):
    store = Store(tmp_path / "hub.db")
    _sess(store, P)
    store.upsert_turns(P, [_turn(0)], None)
    c = _hub(store, saint=_saint(_window_totals(), [{"job": "sa-4-j1", "status": "error:timeout", "turns": 3,
                                                     "tokens_by_type": _u(i=1_000_000), "started_at": IN_DAY}]))
    (job,) = c.get("/v1/spend", params={"from": DAY, "to": NEXT}).json()["jobs"]
    assert (job["job"], job["status"], job["tokens"], job["key"]) == ("sa-4-j1", "error:timeout", 1_000_000, "")
    assert job["local_usd"] == pytest.approx(0.1)


# -- the session endpoints ---------------------------------------------------------------------------------------
def test_session_rows_carry_the_link_and_their_spend(tmp_path):
    store = Store(tmp_path / "hub.db")
    _sess(store, P)
    _sess(store, CHILD, parent_key=P, job="sa-2-j1", job_status="running", profile="max")
    store.set_liveness("laptop", [{"key": k, "status": "idle", "status_since": IN_DAY, "pid": 1, "socket": "/x"} for k in (P, CHILD)])
    store.upsert_turns(CHILD, [_turn(0, model="claude-haiku-4-5-20251001-v1:0", usage=_u(i=1_000_000, o=1_000_000))], None)
    rows = {r["key"]: r for r in _hub(store).get("/v1/sessions", headers=H).json()["sessions"]}
    assert (rows[CHILD]["parent_key"], rows[CHILD]["job"], rows[CHILD]["job_status"], rows[CHILD]["job_brief"]) == \
           (P, "sa-2-j1", "running", "")
    assert rows[P]["children"] == 1 and rows[CHILD]["children"] == 0
    # a pool job's turns ran on the local seats whatever model the worker reported: no cloud dollars, a local estimate
    assert rows[CHILD]["spend"]["usd"] is None and rows[CHILD]["spend"]["tokens"] == 2_000_000
    assert rows[CHILD]["spend"]["account"] == "local-pool" and rows[CHILD]["spend"]["unpriced"] is False
    assert rows[CHILD]["spend"]["local"] is True and rows[CHILD]["spend"]["local_usd"] is None    # no SAINT here
    rate = _hub(store, saint=_saint({"energy_cost_usd": 2.0, "requests": 1, "tokens_by_type": _u(i=20_000_000)}))
    rows = {r["key"]: r for r in rate.get("/v1/sessions", headers=H).json()["sessions"]}
    assert rows[CHILD]["spend"]["local_usd"] == pytest.approx(2.0 * 2_000_000 / 20_000_000)      # its turns' tokens × $/token
    assert rows[P]["spend"].get("local_usd") is None                                            # not a job
    assert rows[P]["spend"] == {"usd": None, "tokens": 0, "by_type": _u(), "model": "", "account": "default",
                                "unpriced": False}
    one = _hub(store).get(f"/v1/sessions/{P}", headers=H).json()
    assert one["children_keys"] == [CHILD] and one["children"] == 1 and one["spend"]["local"] is None


def test_a_detail_row_asks_SAINT_about_its_session(tmp_path):
    store = Store(tmp_path / "hub.db")
    _sess(store, PI)
    store.upsert_turns(PI, [_turn(0, model="saint/saint-auto", usage=_u(i=10))], None)
    _sess(store, SH)
    store.upsert_turns(SH, [_turn(0, model="", usage=None)], None)
    saint = S.SaintUsage("http://saint.local:4000/usage/v1")
    saint.session = lambda sid: {"totals": {"energy_cost_usd": 0.48, "tokens": {"input": 17_300_000}, "requests": 342}}
    body = _hub(store, saint=saint).get(f"/v1/sessions/{PI}", headers=H).json()
    assert body["spend"]["local"] == {"energy_usd": 0.48, "tokens": 17_300_000, "requests": 342}
    shell = _hub(store, saint=saint).get(f"/v1/sessions/{SH}", headers=H).json()
    assert shell["spend"]["local"] is None                                # a bash never ran on SAINT


def test_a_config_may_price_a_model_the_hub_does_not_know(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[hub]\nurl = "http://h:7433"\nusage_url = "http://box:1/usage/v1"\n'
                        '[hub.prices."my-model"]\ninput = 1.0\noutput = 2.0\ncache_read = 0.1\ncache_creation = 0.0\n')
    cfg = load(cfg_file)
    assert cfg.hub.prices == {"my-model": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_creation": 0.0}}
    assert cfg.hub.usage_url == "http://box:1/usage/v1" and cfg.hub.local_price_as == "claude-opus-5-5"
    store = Store(tmp_path / "hub.db")
    _sess(store, P)
    store.upsert_turns(P, [_turn(0, model="my-model", usage=_u(i=1_000_000, o=1_000_000))], None)
    body = _hub(store, prices=cfg.hub.prices).get("/v1/spend", params={"from": DAY, "to": NEXT}).json()
    assert body["rates"] == "config" and body["cloud"]["usd"] == pytest.approx(3.0) and body["unpriced_models"] == []
    assert _hub(store, prices=cfg.hub.prices).get(f"/v1/sessions/{P}", headers=H).json()["spend"]["usd"] == pytest.approx(3.0)


def test_a_running_job_without_a_ledger_token_count_shows_its_turns_tokens(tmp_path):
    store = Store(tmp_path / "hub.db")
    _sess(store, P)
    _sess(store, CHILD, parent_key=P, job="sa-run-j1", job_status="running")       # no job_tokens yet: the end line hasn't come
    store.upsert_turns(CHILD, [_turn(0, usage=_u(i=300_000, o=50_000)), _turn(1, model="claude-sonnet-5", usage=_u(i=150_000))], None)
    body = _hub(store).get("/v1/spend", params={"from": DAY, "to": NEXT}).json()
    (job,) = body["jobs"]
    assert job["tokens"] == 500_000 and job["status"] == "running" and body["cloud"]["usd"] == 0.0


# -- no request ever waits on SAINT ------------------------------------------------------------------------------
def test_health_and_a_session_answer_while_SAINT_is_blocked(tmp_path):
    """SAINT taking 6 s must not hold the hub's event loop: /v1/health and a session detail answer at once, without
    their local numbers, and the fetch SAINT gets is started off the loop."""
    store = Store(tmp_path / "hub.db")
    _sess(store, PI)
    store.upsert_turns(PI, [_turn(0, model="saint/saint-auto", usage=_u(i=10))], None)
    _sess(store, CHILD, parent_key=P, job="sa-blocked-j1", job_status="running")
    gate, calls = threading.Event(), []
    saint = _saint_on(gate, calls)
    c = _hub(store, saint=saint)
    for path in ("/v1/health", f"/v1/sessions/{PI}", f"/v1/sessions/{CHILD}", "/v1/spend"):
        t0 = time.monotonic()
        r = c.get(path, headers=H, params={"from": DAY, "to": NEXT} if path == "/v1/spend" else {})
        assert r.status_code == 200 and time.monotonic() - t0 < 0.2, path
    one = c.get(f"/v1/sessions/{PI}", headers=H).json()
    assert one["spend"]["local"] is None                                  # served without local spend, not waiting
    _wait_until(lambda: calls, what="SAINT to be asked in the background")
    gate.set()
    assert c.get("/v1/health", headers=H).json()["ok"]
