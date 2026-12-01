"""Q's two ways to quit, and what the next cold Start screen does with the record they leave.

Driven like test_start_board.py: a fake hub, tmux patched out, the board's own screens pushed over it. The park
screen is driven through its own ``check()`` rather than its 3 s timer; the 2 m ask is driven with PARK_ASK_S
patched small, and its clock moved rather than waited on. ``tmux.kill_all`` is always a counter — nothing here ends
a real session, and no test touches the operator's ``~/.local/state/ctxswitch/last-quit.json`` (tests/conftest.py
moves it into the test's tmp_path).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from ctxswitch.client import fmt
from ctxswitch.client.tui import app as tui
from ctxswitch.client.tmux import Pane
from ctxswitch.common.config import Config

NOW = datetime(2026, 10, 30, 12, 0, 0, tzinfo=timezone.utc)
HOME = "/home/me"
KB, WB, IB, EB, XB = ("laptop/claude/busy1", "laptop/claude/wait1", "laptop/claude/idle1",
                      "laptop/claude/ended1", "devbox/claude/away1")
OPTS = [("claude · max", "claude", "max"), ("shell", "shell", None)]


class FakeClient:
    """The board's hub: the rows it hands out, the messages it has carried, and what ``send`` answered."""

    def __init__(self, rows):
        self.rows = rows
        self.sent: list[tuple[str, str]] = []         # (key, body), in the order they were sent
        self.mids: dict[str, int] = {}                # session key -> the id its send returned
        self.fail_send: set[str] = set()              # keys whose send raises, as a hub that refuses one does
        self.msgs: dict[str, list[dict]] = {}         # session key -> its message rows, as get_session returns them
        self.details: dict[str, dict] = {}            # session key -> what session() answers for it
        self._next = 1

    def sessions(self, host=None, live_only=False):
        return {"sessions": [dict(x) for x in self.rows], "change": 1}

    def session(self, key, turns=50):
        base = next((dict(x) for x in self.rows if x["key"] == key), {"key": key})
        return {**base, **self.details.get(key, {}), "messages": [dict(m) for m in self.msgs.get(key, [])]}

    def send(self, key, body, from_host=None, answers=None):
        if key in self.fail_send:
            raise RuntimeError("no such session")
        self.sent.append((key, body))
        mid = self._next
        self._next += 1
        self.mids[key] = mid
        self.msgs.setdefault(key, []).append({"id": mid, "status": "queued", "body": body})
        return mid

    def attention(self, host=None):
        return {"items": []}

    def hosts(self):
        return [{"host_id": "laptop"}, {"host_id": "devbox"}]

    def spend(self, frm, to, host=None):
        return None

    def viewed(self, key, at):
        pass

    def ws_url(self):
        return "ws://x/v1"

    # -- what the park screen reads as it waits ---------------------------------------------------------------------
    def set_status(self, key, status):
        """The session's live status, as the hub would report it now."""
        self.details.setdefault(key, {})["live_status"] = status

    def reply(self, key, text, status="replied"):
        """The park message's own row moves to ``status`` with that reply, as a replied message reads."""
        for m in self.msgs[key]:
            if m["id"] == self.mids[key]:
                m["status"], m["reply"] = status, text

    def delivered(self, key):
        for m in self.msgs[key]:
            if m["id"] == self.mids[key]:
                m["status"] = "delivered"


async def _look(screen, pilot, s: float = 0.25):
    """One look at the hub, waited out: ``check`` reads it on a worker thread, as the refresh worker does, so the
    rows only say what it found once that one has come back."""
    screen.check()
    await pilot.pause(s)


def _pane(key, i=0):
    return Pane(f"%{i}", f"@{i}", "w", i, 1000 + i, key, "ctx", "agent", 1, "claude", True)


class _Clock:
    """A monotonic clock a test can move: the park screen's 2 m wait is about not forgetting, not about waiting."""

    def __init__(self):
        self.t = 1000.0

    def advance(self, s: float) -> None:
        self.t += s


@pytest.fixture
def monkeypatch_clock(monkeypatch):
    """PARK_ASK_S is patched by the test that wants it; this is the clock it counts on."""
    clock = _Clock()
    monkeypatch.setattr(tui.ParkScreen, "_now", lambda self: clock.t)
    return clock


def _sess(key, *, status="idle", ended=False, ago=180, title="ctx switch", cwd=f"{HOME}/repos/ctxswitch"):
    host, harness = key.split("/")[:2]
    at = (NOW - timedelta(minutes=ago)).isoformat().replace("+00:00", "Z")
    return {"key": key, "host_id": host, "harness": harness, "session_id": key.rsplit("/", 1)[-1], "title": title,
            "live_status": status, "ended": ended, "status_since": at, "last_activity": at, "started_at": at,
            "cwd": cwd, "repo_root": cwd, "git_branch": "main", "turn_count": 3, "meta": {}, "open_asks": []}


def _board(monkeypatch, rows, *, in_tmux=True, panes=None, reach=None, killed=None):
    """A board in tmux over ``rows``, with the park screen's waits cut short and ``kill_all`` counted."""
    cfg = Config(); cfg.hub.token = "t"; cfg.collector.host_id = "laptop"
    killed = [] if killed is None else killed
    # a window here for each of this host's rows, as `ctx tmux` would have made them; another host's session has no
    # pane in this tmux, whatever its status, so a quit here neither ends it nor records it
    ps = ([_pane(s["key"], i) for i, s in enumerate(rows) if s["host_id"] == "laptop"] if panes is None else panes)
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: in_tmux)
    monkeypatch.setattr(tui.tmux, "panes", lambda *a, **k: ps)
    monkeypatch.setattr(tui.tmux, "agent_panes", lambda given=None: list(given if given is not None else ps))
    monkeypatch.setattr(tui.tmux, "my_session", lambda given=None: "ctx")
    monkeypatch.setattr(tui.tmux, "reap_viewer", lambda *a, **k: None)
    monkeypatch.setattr(tui.tmux, "restore_viewer", lambda *a, **k: None)
    monkeypatch.setattr(tui.tmux, "visible_key", lambda ps=None, sessions=None: None)
    monkeypatch.setattr(tui.tmux, "on_screen_keys", lambda ps=None, sessions=None: set())
    # every row resumable by default: it's the ended ones a Start screen lists to bring back
    monkeypatch.setattr(tui.tmux, "reach_all",
                        lambda sessions, host=None, ssh=None: dict(reach if reach is not None
                                                                   else {s["key"]: "resume" for s in rows}))
    monkeypatch.setattr(tui.tmux, "kill_all", lambda: (killed if killed is not None else []).append(1))
    monkeypatch.setattr(tui, "PARK_POLL_S", 0.05)
    monkeypatch.setattr(tui.CtxApp, "listen_ws", lambda self: None)
    monkeypatch.setattr(tui.CtxApp, "join_tmux", lambda self: None)
    app = tui.CtxApp(cfg, None)
    app.client = FakeClient(rows)
    return app


def _quit_file():
    """What Q recorded, as it stands on disk: None when the file isn't there."""
    try:
        return json.loads(tui.LAST_QUIT_FILE.read_text())
    except (OSError, ValueError):
        return None


def _park_screen(app, keys, mid_of=None, failed=(), idle_at_send=()):
    """A mounted ParkScreen over a running board, one row a session — the same items ``park_busy`` would have built,
    with the hub's side of them: each mid is a message the fake carried, queued until the test moves it."""
    items = []
    for k in keys:
        mid = (mid_of or {}).get(k)
        title = fmt.display_title(next((s for s in app.sessions if s["key"] == k), {"key": k})) or k
        items.append({"key": k, "title": title, "mid": mid, "was_busy": k not in idle_at_send,
                      **({"failed": "no such session"} if k in failed else {})})
        if mid is not None:
            app.client._next = max(app.client._next, mid + 1)
            app.client.mids[k] = mid
            app.client.msgs.setdefault(k, []).append({"id": mid, "status": "queued", "body": tui.PARK_MESSAGE})
    seen: list = []
    screen = tui.ParkScreen(items)
    # the board's own callback too, so what an answer does — record, kill, or say the messages stayed — is what
    # the screen's key would have done
    app.push_screen(screen, lambda r: (seen.append(r), app._park_done(r)))
    return screen, seen


# -- Q's own screen -------------------------------------------------------------------------------------------------
async def test_Q_opens_the_choice_and_n_records_every_live_session_then_kills(monkeypatch):
    rows = [_sess(KB, status="busy"), _sess(WB, status="waiting"), _sess(IB), _sess(EB, status="ended", ended=True),
            _sess(XB, status="busy")]
    killed: list = []
    app = _board(monkeypatch, rows, killed=killed)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("Q"); await pilot.pause(0.3)
        assert isinstance(app.screen, tui.QuitScreen)
        assert "[n] now" in app.screen.children[0].render().plain
        await pilot.press("n"); await pilot.pause(0.5)
        assert not isinstance(app.screen, tui.QuitScreen)
    assert len(killed) == 1, "kill_all ran once"
    body = _quit_file()
    assert body["v"] == 1 and body["mode"] == "now"
    assert body["at"].endswith("Z")
    assert [s["key"] for s in body["sessions"]] == [KB, WB, IB]     # live in this tmux: busy, waiting and idle
    assert [s["state"] for s in body["sessions"]] == ["busy", "waiting", "idle"]
    assert [s["harness"] for s in body["sessions"]] == ["claude"] * 3
    assert [s["host_id"] for s in body["sessions"]] == ["laptop"] * 3
    assert [s["cwd"] for s in body["sessions"]] == [f"{HOME}/repos/ctxswitch"] * 3


async def test_Esc_on_the_choice_records_and_ends_nothing(monkeypatch):
    killed: list = []
    app = _board(monkeypatch, [_sess(KB, status="busy")], killed=killed)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("Q"); await pilot.pause(0.3)
        await pilot.press("escape"); await pilot.pause(0.4)
        assert not isinstance(app.screen, tui.QuitScreen)
    assert killed == [] and _quit_file() is None


async def test_outside_tmux_Q_just_exits(monkeypatch):
    """No tmux to end: as it always was, the board closes and no file is written."""
    killed: list = []
    app = _board(monkeypatch, [_sess(KB, status="busy")], in_tmux=False, killed=killed)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("Q"); await pilot.pause(0.4)
    assert killed == [] and _quit_file() is None


# -- p: who gets a park message -------------------------------------------------------------------------------------
async def test_p_sends_the_park_message_once_to_every_live_agent_and_never_an_ended_or_remote_one(monkeypatch):
    rows = [_sess(KB, status="busy"), _sess(KB + "b", status="busy"), _sess(WB, status="waiting"), _sess(IB),
            _sess(EB, status="ended", ended=True), _sess(XB, status="busy", ended=False)]
    ps = [_pane(s["key"], i) for i, s in enumerate(rows) if s["key"] != XB]      # the devbox one has no window here
    killed: list = []
    app = _board(monkeypatch, rows, panes=ps, killed=killed)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("Q"); await pilot.pause(0.3)
        assert app.screen.busy == 4, "busy, busy, waiting and idle in this tmux: every live one"
        await pilot.press("p"); await pilot.pause(0.8)
    assert sorted(app.client.sent) == sorted((k, tui.PARK_MESSAGE) for k in (KB, KB + "b", WB, IB))
    assert killed == [], "the quit waits on the answers"
    assert _quit_file() is None


async def test_p_with_nothing_live_is_n(monkeypatch):
    """N == 0: there is nobody to ask, and the screen says so on its p line."""
    killed: list = []
    # live, but on another host with no window here: nothing in THIS tmux to park (and no cold-start Start screen)
    app = _board(monkeypatch, [_sess(XB, status="busy"), _sess(EB, status="ended", ended=True)], panes=[], killed=killed)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("Q"); await pilot.pause(0.3)
        assert "same as [n]" in app.screen.children[0].render().plain
        await pilot.press("p"); await pilot.pause(0.5)
    assert app.client.sent == [] and len(killed) == 1
    assert _quit_file()["mode"] == "park"


async def test_one_idle_when_told_is_parked_by_its_reply_not_by_still_being_idle(monkeypatch):
    """Idle at the moment p sent it, a session is idle the instant the message lands too: that proves nothing. It
    counts once its turn is over (the hub has its reply), not on delivery."""
    app = _board(monkeypatch, [_sess(IB)])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _park_screen(app, [IB], {IB: 1}, idle_at_send={IB})
        await pilot.pause(0.2)
        app.client.delivered(IB)                                # in, but its turn hasn't run yet
        await _look(screen, pilot)
        assert screen.states[IB] == "parking…", "delivered + idle is not parked for one that was idle already"
        app.client.reply(IB, "committed the docs edit; nothing else open")    # its turn ended, no PARKED word
        await _look(screen, pilot)
        await pilot.pause(0.3)
    assert screen.states[IB] == "idle (parked)" and seen == ["all"]


# -- the park screen's rows -----------------------------------------------------------------------------------------
async def test_parked_by_a_reply_starting_PARKED_then_quits_once(monkeypatch):
    app = _board(monkeypatch, [_sess(KB, status="busy"), _sess(KB + "b", status="busy")])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _park_screen(app, [KB, KB + "b"], {KB: 1, KB + "b": 2})
        await pilot.pause(0.2)
        assert screen.body().plain.startswith("parked 0/2") and "parking…" in screen.body().plain
        app.client.reply(KB, "PARKED: stopped mid-refactor, next is the store")
        await _look(screen, pilot)
        assert screen.states[KB].startswith("parked") and screen.parked_n() == 1
        assert "parked: stopped mid-refactor, next is the store" in screen.body().plain
        assert seen == [] and not screen.done
        app.client.reply(KB + "b", "parked: at a safe point, nothing else queued")   # case-insensitive
        await _look(screen, pilot)
        await pilot.pause(0.3)
    assert seen == ["all"] and screen.done and screen.parked_n() == 2


async def test_a_reply_that_is_not_PARKED_leaves_the_row_parking(monkeypatch):
    app = _board(monkeypatch, [_sess(KB, status="busy")])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _park_screen(app, [KB], {KB: 1})
        await pilot.pause(0.2)
        app.client.reply(KB, "on it, one more step")            # answered, but not parked
        await _look(screen, pilot)
        assert screen.states[KB] == "parking…" and screen.parked_n() == 0
        await pilot.pause(0.3)
    assert seen == [] and not screen.done


async def test_idle_after_the_message_was_delivered_counts_as_parked(monkeypatch):
    """An agent that stopped without saying so is parked too, once the message reached it and it went quiet."""
    app = _board(monkeypatch, [_sess(KB, status="busy")])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _park_screen(app, [KB], {KB: 1})
        await pilot.pause(0.2)
        app.client.delivered(KB)                                # in, and still working: waiting on the answer
        await _look(screen, pilot)
        assert screen.states[KB] == "parking…"
        app.client.set_status(KB, "idle")
        await _look(screen, pilot)
        await pilot.pause(0.3)
    assert screen.states[KB] == "idle (parked)" and seen == ["all"]


async def test_a_message_that_failed_is_shown_and_never_counts_as_parked(monkeypatch):
    app = _board(monkeypatch, [_sess(KB, status="busy")])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _park_screen(app, [KB], {KB: 1})
        await pilot.pause(0.2)
        app.client.set_status(KB, "idle")                       # idle, but nothing ever reached it
        app.client.reply(KB, None, status="failed")
        await _look(screen, pilot)
        assert screen.states[KB].startswith("failed:") and screen.parked_n() == 0
        assert "failed:" in screen.body().plain
        await pilot.pause(0.3)
    assert seen == [] and not screen.done


async def test_a_send_that_raised_shows_failed_and_is_never_counted_parked(monkeypatch, monkeypatch_clock):
    """A session the hub wouldn't take a message from isn't parked, so the quit doesn't go on the others' say-so: it
    waits for the ask, where the operator can still quit. Nothing is waited on forever."""
    killed: list = []
    app = _board(monkeypatch, [_sess(KB, status="busy"), _sess(KB + "b", status="busy")], killed=killed)
    app.client.fail_send.add(KB)
    app.client._next = 2                                        # so the one that did send is id 2
    monkeypatch.setattr(tui, "PARK_ASK_S", 2)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("Q"); await pilot.pause(0.3)
        await pilot.press("p"); await pilot.pause(0.6)
        screen = app.screen
        assert isinstance(screen, tui.ParkScreen), "the park screen came up over the board"
        assert screen.states[KB].startswith("failed:") and screen.states[KB + "b"] == "parking…"
        assert screen.body().plain.startswith("parked 0/2")
        app.client.reply(KB + "b", "PARKED: done here")
        await _look(screen, pilot)
        assert screen.parked_n() == 1 and not screen.done, "one parked, one failed: that isn't all of them"
        assert "failed: no such session" in screen.body().plain
        monkeypatch_clock.advance(3.0)
        await _look(screen, pilot)
        assert screen.asked and "1 still working after 2s" in screen.body().plain, "the failed one is still open"
        await pilot.press("q"); await pilot.pause(0.5)
    assert len(killed) == 1 and _quit_file()["mode"] == "park"
    assert [s["key"] for s in _quit_file()["sessions"]] == [KB, KB + "b"]


async def test_the_screen_polls_on_its_own_timer(monkeypatch):
    """The interval is the screen's own, and the hub is read off the UI thread as the refresh worker reads it: here
    a short one, and the looking has to keep happening with nothing calling it."""
    app = _board(monkeypatch, [_sess(KB, status="busy")])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        looked: list = []
        real = app.client.session
        app.client.session = lambda key, turns=50: (looked.append(key), real(key, turns))[1]
        screen, _ = _park_screen(app, [KB], {KB: 1})
        for _ in range(25):
            await pilot.pause(0.06)
        assert len(looked) >= 2, f"the timer kept looking ({len(looked)} looks)"
        assert screen.busy is False, "each look finished, so none of them stacked up"


# -- the 2 m ask -----------------------------------------------------------------------------------------------------
async def test_the_ask_comes_after_two_minutes_and_w_asks_again(monkeypatch, monkeypatch_clock):
    app = _board(monkeypatch, [_sess(KB, status="busy")])
    monkeypatch.setattr(tui, "PARK_ASK_S", 2)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _park_screen(app, [KB], {KB: 1})
        await pilot.pause(0.2)
        assert not screen.asked and "still working after" not in screen.body().plain
        monkeypatch_clock.advance(1.0)                          # under it: nothing said yet
        await _look(screen, pilot)
        assert not screen.asked
        monkeypatch_clock.advance(1.5)
        await _look(screen, pilot)
        assert screen.asked and "1 still working after 2s" in screen.body().plain
        await pilot.press("w"); await pilot.pause(0.2)
        assert not screen.asked and seen == [] and not screen.done
        monkeypatch_clock.advance(1.5)
        await _look(screen, pilot)
        assert not screen.asked, "w bought another 2 s of waiting, not a question at once"
        monkeypatch_clock.advance(1.0)
        await _look(screen, pilot)
        assert screen.asked, "…and it asks again when that is up"
        await pilot.press("q"); await pilot.pause(0.5)
    assert seen == ["force"] and screen.done


async def test_q_on_the_ask_records_and_kills(monkeypatch):
    killed: list = []
    app = _board(monkeypatch, [_sess(KB, status="busy"), _sess(IB)], killed=killed)
    monkeypatch.setattr(tui, "PARK_ASK_S", 2)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _park_screen(app, [KB], {KB: 1})
        await pilot.pause(0.2)
        screen.next_ask = 0                                     # the wait is up; the next look asks
        await _look(screen, pilot)
        assert screen.asked
        await pilot.press("q"); await pilot.pause(0.5)
    assert seen == ["force"] and len(killed) == 1
    assert _quit_file()["mode"] == "park" and [s["key"] for s in _quit_file()["sessions"]] == [KB, IB]


async def test_Esc_on_the_ask_cancels_the_quit_and_says_the_messages_stay(monkeypatch):
    """The park messages are already with the agents; what stops here is the quit, not them."""
    killed: list = []
    said: list = []
    app = _board(monkeypatch, [_sess(KB, status="busy")], killed=killed)
    monkeypatch.setattr(app, "notify", lambda msg, *a, **k: said.append(msg))
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("Q"); await pilot.pause(0.3)
        await pilot.press("p"); await pilot.pause(0.8)
        screen = app.screen
        assert isinstance(screen, tui.ParkScreen) and app.client.sent == [(KB, tui.PARK_MESSAGE)]
        assert "stay sent" in screen.body().plain
        screen.next_ask = 0
        await _look(screen, pilot)
        assert screen.asked
        await pilot.press("escape"); await pilot.pause(0.5)
        assert not isinstance(app.screen, tui.ParkScreen) and len(app.screen_stack) == 1
    assert killed == [] and _quit_file() is None, "the quit stopped; the record was never written"
    assert any("park messages already sent stay sent" in m for m in said)


async def test_a_park_screen_left_up_never_starts_a_second_quit(monkeypatch):
    """Everything parked while the operator was away: the answer is given once, however often the screen looks."""
    killed: list = []
    app = _board(monkeypatch, [_sess(KB, status="busy")], killed=killed)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _park_screen(app, [KB], {KB: 1})
        await pilot.pause(0.2)
        app.client.reply(KB, "PARKED: at a safe point")
        await _look(screen, pilot)
        screen.check(); screen.check()                          # looked at again after the answer was given
        await pilot.pause(0.5)
    assert len(killed) == 1 and seen == ["all"]


# -- what the next Start screen does with the record ------------------------------------------------------------------
def _write_quit_file(keys, mode="now", at=None):
    """Q's record on disk, two days old by default so the header's "(quit 2d ago)" reads the way it will."""
    at = at or (NOW - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    tui.LAST_QUIT_FILE.write_text(json.dumps(
        {"v": 1, "at": at, "mode": mode,
         "sessions": [{"key": k, "harness": "claude", "host_id": k.split("/")[0], "cwd": f"{HOME}/repos/x",
                       "state": "busy"} for k in keys]}) + "\n")


def _push(app, recents, reach=None):
    """The board's Start screen over a running board, with the last quit's record read the way action_start reads
    it. Returns (the screen, what it dismissed with)."""
    seen: list = []
    screen = tui.StartScreen(OPTS, recents, dict(reach if reach is not None else
                                                 {s["key"]: "resume" for s in recents}), NOW,
                             last_quit=tui._last_quit_set(NOW))
    app.push_screen(screen, lambda r: seen.append(r))
    return screen, seen


async def test_the_last_quit_s_rows_come_first_all_marked_under_their_own_header(monkeypatch):
    rows = [_sess(KB, status="busy", ago=1), _sess(EB, status="ended", ended=True, ago=60),
            _sess(XB, status="ended", ended=True, ago=2880)]
    app = _board(monkeypatch, rows, in_tmux=False)
    _write_quit_file([XB, "devbox/claude/gone1"])               # one here, one no board can list
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _push(app, fmt.recent_sessions(app.sessions, app.reach))
        await pilot.pause(0.3)
        t = screen.query_one("#start_text").render().plain
        assert "reopen your last 1 session (quit 2d ago) — Enter resumes the marked ones" in t
        assert screen.recents[0]["key"] == XB, "the offered row leads the list"
        assert screen.marked == {XB}, "pre-marked, so Enter brings it back"
        assert [x["key"] for x in screen.offered] == [XB] and screen.recents[0] is screen.offered[0]
        assert "reopen your last 2 sessions" not in t, "the one that isn't here isn't counted"
        assert t.index("reopen your last") < t.index("RECENT (2)")
        await pilot.press("enter"); await pilot.pause(0.4)
    assert seen == [("resume", [XB])]
    assert not tui.LAST_QUIT_FILE.exists() and (tui.LAST_QUIT_FILE.with_name(tui.LAST_QUIT_DONE)).exists()


async def test_more_than_one_offered_says_sessions_and_marks_them_all(monkeypatch):
    rows = [_sess(EB, status="ended", ended=True, ago=60), _sess(XB, status="ended", ended=True, ago=2880)]
    app = _board(monkeypatch, rows, in_tmux=False)
    _write_quit_file([EB, XB])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _push(app, fmt.recent_sessions(app.sessions, app.reach))
        await pilot.pause(0.3)
        assert screen.marked == {EB, XB} and "reopen your last 2 sessions" in screen.query_one("#start_text").render().plain
        await pilot.press("enter"); await pilot.pause(0.4)
    assert seen == [("resume", [EB, XB])] and not tui.LAST_QUIT_FILE.exists()


async def test_a_quit_the_file_names_that_is_live_again_or_gone_is_skipped(monkeypatch):
    rows = [_sess(KB, status="idle", ended=False)]
    app = _board(monkeypatch, rows, in_tmux=False)
    _write_quit_file([KB, "devbox/claude/gone1"])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _push(app, fmt.recent_sessions(app.sessions, app.reach))
        await pilot.pause(0.3)
        assert screen.offered == [] and screen.marked == set()
        assert "reopen" not in screen.query_one("#start_text").render().plain
        await pilot.press("escape"); await pilot.pause(0.3)
    assert tui.LAST_QUIT_FILE.exists(), "nothing of it was reopenable: the file is left as it was"


async def test_Esc_with_everything_unmarked_takes_the_offer_down(monkeypatch):
    rows = [_sess(EB, status="ended", ended=True, ago=60)]
    app = _board(monkeypatch, rows, in_tmux=False)
    _write_quit_file([EB])
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _push(app, fmt.recent_sessions(app.sessions, app.reach))
        await pilot.pause(0.3)
        assert screen.marked == {EB}
        await pilot.press("space"); await pilot.pause(0.2)      # not this time
        assert screen.marked == set()
        await pilot.press("escape"); await pilot.pause(0.3)
    assert seen == [None] and not tui.LAST_QUIT_FILE.exists() and (tui.LAST_QUIT_FILE.with_name(tui.LAST_QUIT_DONE)).exists()


async def test_a_start_screen_with_no_file_shows_what_it_always_did(monkeypatch):
    rows = [_sess(EB, status="ended", ended=True, ago=60)]
    app = _board(monkeypatch, rows, in_tmux=False)
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.5)
        screen, seen = _push(app, fmt.recent_sessions(app.sessions, app.reach))
        await pilot.pause(0.3)
        t = screen.query_one("#start_text").render().plain
        assert "reopen" not in t and screen.marked == set() and screen.cursor == 0 and screen.offered == []
        await pilot.press("space"); await pilot.pause(0.2)
        await pilot.press("escape"); await pilot.pause(0.3)
    assert seen == [None] and not list(tui.LAST_QUIT_FILE.parent.glob("last-quit*"))


async def test_the_board_s_own_key_offers_the_last_quit_too(monkeypatch):
    """The offer comes from the board's own s, not only from the cold start that opens the screen by itself."""
    rows = [_sess(EB, status="ended", ended=True, ago=60), _sess(KB, status="idle", ago=1)]
    app = _board(monkeypatch, rows, in_tmux=True, reach={EB: "resume", KB: "pane"})
    _write_quit_file([EB], mode="park")
    monkeypatch.setattr(tui.tmux, "resume_many", lambda sessions, ssh=None: f"resumed {len(sessions)}")
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.6)
        assert not isinstance(app.screen, tui.StartScreen), "something live: the board stays up"
        await pilot.press("s"); await pilot.pause(0.4)
        assert isinstance(app.screen, tui.StartScreen)
        assert "reopen your last 1 session" in app.screen.query_one("#start_text").render().plain
        assert app.screen.marked == {EB}
        await pilot.press("enter"); await pilot.pause(0.5)
    assert not tui.LAST_QUIT_FILE.exists(), "the offer was taken, so it is retired"


# -- the record itself, and the help ----------------------------------------------------------------------------------
def test_a_record_is_written_beside_the_file_and_moved_onto_it():
    """Nothing should read a half-written list: the record lands beside the file and is moved onto it."""
    _write_quit_file([KB])                                      # so the file exists before this write
    tui._record_quit_set([_sess(IB)], "now")
    body = _quit_file()
    assert [s["key"] for s in body["sessions"]] == [IB] and body["mode"] == "now"
    assert not list(tui.LAST_QUIT_FILE.parent.glob("*.tmp")), "no stray temp file left behind"


def test_a_file_this_code_never_wrote_is_not_offered():
    tui.LAST_QUIT_FILE.write_text('{"sessions": [{"key": "x"}]}\n')     # no "v": some other tool's, or an old one's
    assert tui._last_quit_set(NOW) is None
    tui.LAST_QUIT_FILE.write_text("{ not json\n")
    assert tui._last_quit_set(NOW) is None
    assert tui._last_quit_set(NOW) is None                        # and a board with no file at all


def test_a_used_offer_is_never_offered_again():
    _write_quit_file([KB])
    assert tui._last_quit_set(NOW) is not None
    tui._quit_set_done()
    assert tui._last_quit_set(NOW) is None, "the .done name is no offer"


def test_the_record_names_the_state_it_found_each_session_in(monkeypatch):
    """The record says busy / waiting / idle, which is what park's own wording and the offer both read off it."""
    rows = [_sess(KB, status="busy"), _sess(WB, status="waiting"), _sess(IB), _sess(EB, status="ended", ended=True),
            _sess(KB + "o", status="shell")]
    app = _board(monkeypatch, rows)
    app.sessions = rows
    assert [fmt.session_state(s) for s in app._live_here()] == ["busy", "waiting", "idle"]
    assert app._live_here()[-1]["key"] != KB + "o", "a shell isn't a session to park or to offer back"


def test_the_Q_key_still_says_quit_and_the_help_tells_both_ways():
    bound = {k.strip(): b.action for b in tui.CtxApp.BINDINGS for k in b.key.split(",")}
    assert bound["Q"] == "kill_all"
    line = next(words for keys, shown, words in tui.HELP_KEYS if shown == "Q")
    assert "park" in line and "checkpoint" in line and "quit" in line
    tip = dict(tui.HELP_TIPS)["Starting cold"]
    assert "Q" in tip and "park" in tip and "once" in tip
    assert "Q" in tui.key_bar(tui.CtxApp.BINDINGS, 400).plain
