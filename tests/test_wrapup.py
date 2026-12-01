"""Workstream messages (to whichever session is, or next is, live on a repo + branch), retiring an instruction from
the CLI and the board."""
from types import SimpleNamespace

import json
from starlette.testclient import TestClient
from test_phase45 import _session

from ctxswitch.client import fmt
from ctxswitch.client.hubclient import HubClient
from ctxswitch.client.tui import app as tui
from ctxswitch.common.config import Config
from ctxswitch.hub.api import Hub
from ctxswitch.hub.store import Store

H = {"Authorization": "Bearer t"}
WS = "me/proj@main"
LAP, DEV, IDLE, WIN = "laptop/claude/s1", "devbox/pi/p1", "devbox/claude/s2", "laptop/claude-win/w1"


def _live(store, host, *keys, status="idle"):
    store.set_liveness(host, [{"key": k, "status": st, "status_since": "2026-10-29T10:00:00Z", "pid": 1, "socket": "/x"}
                              for k, st in (k if isinstance(k, tuple) else (k, status) for k in keys)])


def test_a_workstream_message_goes_to_the_first_session_live_on_that_work(tmp_path):
    store = Store(tmp_path / "hub.db")
    for k in (LAP, DEV, IDLE, WIN):
        _session(store, k, live=False)
    _session(store, "devbox/claude/other", live=False, remote="git@github.com:me/other.git", when="2026-10-29T11:00:00Z")   # newest
    c = TestClient(Hub(store, token="t").app())
    post = lambda **b: c.post("/v1/workstreams/messages", headers=H, json=b)
    assert post(workstream="nobody/works@here", body="x").status_code == 404
    assert post(workstream=WS, body="  ").status_code == 400
    mid = post(workstream=WS, body="the hub token moved", from_host="laptop").json()["id"]
    assert [m["id"] for m in store.session(LAP)["workstream_messages"]] == [mid]           # shown on every session of it
    assert store.session("devbox/claude/other")["workstream_messages"] == []
    _live(store, "laptop", WIN)                                       # Windows Claude can't take one
    assert store.outbox("laptop") == [] and store.session(LAP)["workstream_messages"] != []
    _live(store, "devbox", (DEV, "busy"), (IDLE, "idle"), ("devbox/claude/other", "idle"))
    (m,) = store.outbox("devbox")
    assert (m["id"], m["key"], m["body"]) == (mid, IDLE, "the hub token moved")             # idle before busy, same work only
    assert store.session(LAP)["workstream_messages"] == [] and store.messages(IDLE)[0]["workstream"] == WS
    _live(store, "laptop", LAP)
    assert store.outbox("laptop") == []                               # taken already: not twice
    store.set_message_status(mid, "devbox", "sent")
    assert store.messages(IDLE)[0]["status"] == "sent"
    gone = post(workstream=WS, body="never mind").json()["id"]
    assert store.cancel_message(gone) and store.session(LAP)["workstream_messages"] == []
    _live(store, "devbox", (DEV, "busy"))
    later = post(workstream=WS, body="later").json()["id"]
    assert [x["key"] for x in store.outbox("devbox") if x["id"] == later] == [DEV]          # busy is still live


def test_the_client_and_cli_send_to_a_sessions_work(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path / "hub.db")
    _session(store, LAP)
    _session(store, "devbox/claude/norepo", remote="", root="")
    cfg = Config(); cfg.hub.token = "t"
    client = HubClient(cfg); client._c = TestClient(Hub(store, token="t").app(), headers=H)
    from ctxswitch.client import cli
    monkeypatch.setattr(cli, "_client", lambda: client)
    args = lambda key, *text: SimpleNamespace(key=key, text=list(text), cancel=None, buffer=False, work=True)
    assert cli.cmd_send(args("s1", "hello", "there")) == 0
    assert "queued for proj@main" in capsys.readouterr().out
    assert [m["body"] for m in store.workstream_messages(WS)] == ["hello there"]
    assert cli.cmd_send(args("norepo", "x")) == 1 and "no workstream" in capsys.readouterr().out
    store.apply_extraction(LAP, {"idx": 0}, [{"kind": "instruction", "text": "don't push", "quote": "q", "extra": {}}], [], [], None)
    (row,) = fmt.instructions(store.session(LAP))
    assert cli.cmd_retire(SimpleNamespace(key="s1", id=row["id"])) == 0 and fmt.instructions(store.session(LAP)) == []
    assert cli.cmd_retire(SimpleNamespace(key="s1", id=row["id"])) == 1 and "no active row" in capsys.readouterr().out.splitlines()[-1]


def test_show_lists_work_messages_nobody_has_taken(tmp_path):
    store = Store(tmp_path / "hub.db")
    _session(store, LAP)
    mid = store.add_workstream_message(WS, "the token moved")
    lines = fmt.show_lines(store.session(LAP), 0)
    i = lines.index("  for this work (proj@main), not taken yet:")
    assert lines[i + 1] == f"    {fmt.MSG_GLYPH['queued']} [{mid}] the token moved" and lines[i + 2].strip() == fmt.WORK_NOTE


def _board(**kw):
    seen = []
    b = SimpleNamespace(input_mode="filter", pending_rules=None, selected=LAP, detail=None, sessions=[],
                        _hide_input=lambda: None, query_one=lambda *a: SimpleNamespace(value=""),
                        _show_input=lambda mode, prompt, *a: seen.append(("input", mode, prompt)),
                        notify=lambda msg, **k: seen.append(("notify", msg)),
                        retire_row=lambda k, i: seen.append(("retire", k, i)), send_work=lambda ws, body: seen.append(("work", ws, body)))
    b._selected_session = lambda: next((x for x in b.sessions if x["key"] == b.selected), None)
    b.action_message_work = lambda: tui.CtxApp.action_message_work(b)
    for k, v in kw.items():
        setattr(b, k, v)
    return b, seen


def test_x_retires_an_instruction_by_its_number():
    rules = [{"kind": "instruction", "active": 1, "id": 11, "text": "a"}, {"kind": "instruction", "active": 0, "id": 12, "text": "b"},
             {"kind": "instruction", "active": 1, "id": 13, "text": "c"}]
    b, seen = _board(detail={"key": "other", "ledger": rules})
    tui.CtxApp.action_retire(b)
    assert seen == [("notify", "no instructions in force to retire")]   # the detail shown is another session's
    b.detail["key"] = LAP; seen.clear()
    tui.CtxApp.action_retire(b)
    assert seen == [("input", "retire", "retire which instruction (1-2)? enter")] and b.pending_rules == (LAP, [11, 13])
    b.input_mode = "retire"
    tui.CtxApp.on_input_submitted(b, SimpleNamespace(value=" 2 "))
    assert seen[-1] == ("retire", LAP, 13) and b.pending_rules is None and b.input_mode == "filter"
    for bad in ("3", "0", "x"):
        b.input_mode, b.pending_rules = "retire", (LAP, [11, 13])
        tui.CtxApp.on_input_submitted(b, SimpleNamespace(value=bad))
        assert seen[-1] == ("notify", f"no instruction {bad!r}")


def test_m_on_a_workstream_header_and_W_message_the_work():
    b, seen = _board(selected="ws:" + WS)
    tui.CtxApp.action_message(b)
    assert seen[-1] == ("input", "work:" + WS, "message to proj@main (the first session live on it, any host), enter to send")
    b.selected, b.sessions = LAP, [{"key": LAP, "workstream": "me/other@dev"}]
    tui.CtxApp.action_message_work(b)
    assert seen[-1][1] == "work:me/other@dev"
    b.sessions = [{"key": LAP, "workstream": None}]
    tui.CtxApp.action_message_work(b)
    assert seen[-1] == ("notify", "not in a repo: no workstream to message")
    b.input_mode = "work:" + WS
    tui.CtxApp.on_input_submitted(b, SimpleNamespace(value="go"))
    assert seen[-1] == ("work", WS, "go")


def test_starting_a_new_agent_logs_and_reports_it(monkeypatch):
    logged, seen = [], []
    monkeypatch.setattr(tui, "popup_log", logged.append)
    monkeypatch.setattr(tui.tmux, "new_agent", lambda harness, cwd: f"started {harness}")
    b = SimpleNamespace(call_from_thread=lambda fn, *a, **k: fn(*a, **k), notify=lambda msg, **k: seen.append(msg))
    tui.CtxApp.start_agent.__wrapped__(b, "pi", "/r")                 # was a NameError, raised in the worker
    assert logged == ["new pi in /r: started pi"] and seen == ["started pi"]


def test_the_legend_explains_every_glyph_the_board_draws():
    from ctxswitch.client import tmux
    text = tui.legend().plain
    glyphs = [*fmt.GLYPH.values(), *(g for r, g in tmux.REACH_GLYPH.items() if r != "none"), *fmt.HARNESS.values(),
              *fmt.MSG_GLYPH.values(), *fmt.CLAIM_GLYPH.values(), "▶", "▾", "+2", "◐4m"]
    lines = text.splitlines()
    for g in set(glyphs) - {"·"}:                                      # "·" is the claim fallback, never drawn alone
        assert any(ln.strip().startswith(g) for ln in lines), g
    for words in tui.STATE_HELP.values():
        assert words in text


def test_a_rows_tooltip_says_it_in_words():
    from datetime import datetime, timezone
    now = datetime(2026, 10, 29, 10, 10, tzinfo=timezone.utc)
    s = {"key": "devbox/pi/p1", "host_id": "devbox", "harness": "pi", "live_status": "idle", "status_since": "2026-10-29T10:07:00Z",
         "repo_root": "/r/proj", "git_branch": "main", "unseen": 2,
         "open_asks": [{"kind": "plain", "text": "Ship it?", "asked_at": "2026-10-29T10:06:00Z"}]}
    tip = tui.row_tip(s, "pane", False, {}, now).splitlines()
    assert tip[0] == "◐ waiting on you: a question, plan, permission prompt or dialog, 3m"
    assert tip[1] == "◐ [plain] waiting 4m: Ship it?"
    assert tip[2].startswith("◆ in ctx's tmux") and tip[3] == "+2 exchanges since you last looked"
    assert tip[4] == "🔭 never opened" and tip[5].startswith("pi on devbox · proj")
    seen = {**s, "last_viewed_at": "2026-10-29T09:10:00Z"}            # looked at an hour ago, not now
    assert tui.row_tip(seen, "pane", False, {}, now).splitlines()[4] == "🔭 last looked at 1h00 ago"
    assert tui.row_tip(seen, "pane", False, {}, now, looked=True).splitlines()[4] == "🔭 on screen now"
    ended = {"key": "k", "host_id": "laptop", "harness": "claude", "live_status": "ended", "ended": True, "last_activity": "2026-10-29T08:10:00Z"}
    t2 = tui.row_tip(ended, "resume", True, {}, now).splitlines()
    assert t2[0] == "– ended (shown with e), last active 2h00 ago" and t2[1] == "▶ on the left now" and len(t2) == 4
    b = SimpleNamespace(sessions=[s], reach={s["key"]: "pane"}, visible_key=None, on_screen=set(), cfg=SimpleNamespace(ssh={}))
    assert tui.CtxApp.tip_for(b, s["key"]).startswith("◐ waiting") and tui.CtxApp.tip_for(b, "gone") is None
    assert tui.CtxApp.tip_for(b, "ws:me/proj@main").startswith("▾ proj@main: the sessions")
    b.on_screen = {s["key"]}
    assert "🔭 on screen now" in tui.CtxApp.tip_for(b, s["key"])      # the board's own view, not the hub's mark


# -- numbered rows and Alt+1…9 ----------------------------------------------------------------------------------
def test_every_alt_digit_a_terminal_sends_reaches_its_slot():
    from textual import events
    from textual._xterm_parser import XTermParser
    bound = {k.strip(): b.action for b in tui.CtxApp.BINDINGS for k in b.key.split(",")}
    for n in range(1, tui.SLOTS + 1):
        p = XTermParser()
        (key,) = [e.key for e in [*p.feed(f"\x1b{n}"), *p.feed("")] if isinstance(e, events.Key)]   # what tmux / WT send
        assert bound.get(key) == f"slot({n})", (n, key)


def test_alt_n_opens_the_session_numbered_n():
    opened, said = [], []
    b = SimpleNamespace(slots=["k1", "k2"], open_key=opened.append, notify=lambda m, **k: said.append(m))
    tui.CtxApp.action_slot(b, 2)
    tui.CtxApp.action_slot(b, 3)
    tui.CtxApp.action_slot(b, 0)
    assert opened == ["k2"] and said == ["no session 3 on the board", "no session 0 on the board"]


def test_a_plain_digit_selects_the_row_and_does_not_open_it():
    selected, said = [], []
    b = SimpleNamespace(slots=["k1", "k2"], select_key=lambda k: selected.append(k) or True,
                        notify=lambda m, **k: said.append(m))
    tui.CtxApp.action_select_slot(b, 2)
    tui.CtxApp.action_select_slot(b, 3)
    assert selected == ["k2"] and said == ["no session 3 on the board"]
    bound = {k.strip(): b.action for b in tui.CtxApp.BINDINGS for k in b.key.split(",")}
    assert all(bound[str(n)] == f"select_slot({n})" for n in range(1, tui.SLOTS + 1))


def test_the_board_binds_alt_digits_to_its_own_pane_in_tmux(monkeypatch):
    calls = []
    monkeypatch.setattr(tui.tmux, "set_role", lambda p, r: calls.append(("role", p, r)))
    monkeypatch.setattr(tui.tmux, "bind_slot_keys", lambda p: calls.append(("bind", p)))
    monkeypatch.setattr(tui.tmux, "pin_board_width", lambda p: calls.append(("pin", p)))
    monkeypatch.setenv("TMUX_PANE", "%7")
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: False)
    tui.CtxApp.join_tmux(None)
    assert calls == []
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: True)
    tui.CtxApp.join_tmux(None)
    assert calls == [("role", "%7", "tui"), ("bind", "%7"), ("pin", "%7")]


def test_angle_keys_step_the_board(monkeypatch):
    """< / > on the board: 5 columns a press, and only where there's a tmux pane to resize."""
    said, called = [], []
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: True)
    monkeypatch.setattr(tui.tmux, "step_width", lambda board, delta: (called.append((board, delta)), "65")[1])
    monkeypatch.setenv("TMUX_PANE", "%9")
    b = SimpleNamespace(notify=lambda m, **k: said.append(m))
    b._step_width = lambda delta: tui.CtxApp._step_width(b, delta)
    tui.CtxApp.action_wider(b)
    tui.CtxApp.action_narrower(b)
    assert called == [("%9", 5), ("%9", -5)] and said == ["board width 65", "board width 65"]
    called.clear(); said.clear()
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: False)
    tui.CtxApp.action_wider(b)
    assert called == [] and said == ["< > resize the board inside ctx tmux"]
    bound = {k.strip() for bd in tui.CtxApp.BINDINGS for k in bd.key.split(",")}
    assert {"less_than_sign", "greater_than_sign"} <= bound
    actions = {b.key: b.action for b in tui.CtxApp.BINDINGS}
    assert (actions["less_than_sign"], actions["greater_than_sign"]) == ("wider", "narrower")   # Rick's choice


def test_n_offers_a_shell_but_x_never_does(monkeypatch):
    """n ends with a plain shell even on a host with no agents installed; x (the exchange picker) never sees it."""
    real = tui.new_session_options
    monkeypatch.setattr(tui, "new_session_options", lambda cfg: [("pi", "pi", None)])
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: True)
    given = []
    b = SimpleNamespace(cfg=Config(), notify=lambda m, **k: None, _picked=lambda choice: None,
                        push_screen=lambda screen, cb: given.append(screen.options))
    tui.CtxApp.action_new_session(b)
    assert given == [[("pi", "pi", None), ("shell", "shell", None)]]
    have = real(Config(), which=lambda c: f"/usr/bin/{c}")        # the real one: x and the mv targets read it too
    assert ("shell", "shell", None) not in have and [o[1] for o in have] == ["claude", "pi", "agy"]


async def test_the_board_numbers_its_session_rows_in_the_order_shown(tmp_path, monkeypatch):
    store = Store(tmp_path / "hub.db")
    extra = [f"laptop/claude/x{i}" for i in range(8)]                  # 11 sessions: only 9 numbers
    for k, st in ((LAP, "idle"), ("laptop/claude/s9", "busy"), (DEV, "idle"), *((x, "idle") for x in extra)):
        _session(store, k)
        store.upsert_turns(k, [{"idx": 0, "started_at": "2026-10-29T10:00:00Z", "ended_at": "2026-10-29T10:00:00Z", "user_text": "go",
                                "user_origin": "human", "assistant_text": "", "tally": {}, "asks": [], "events": [], "complete": True, "offset_end": 1}], None)
    _live(store, "laptop", (LAP, "idle"), ("laptop/claude/s9", "busy"), *((x, "idle") for x in extra)); _live(store, "devbox", (DEV, "idle"))
    store.upsert_turns(DEV, [{"idx": 1, "started_at": "2026-10-29T10:01:00Z", "ended_at": "2026-10-29T10:01:00Z", "user_text": "go on",
                              "user_origin": "human", "assistant_text": "Ship it?", "tally": {}, "events": [], "complete": True, "offset_end": 9,
                              "asks": [{"ref": "1:plain", "kind": "plain", "text": "Ship it?", "answered": False}]}], None)
    cfg = Config(); cfg.hub.token = "t"; cfg.collector.host_id = "laptop"
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: False)
    app = tui.CtxApp(cfg, None)
    app.client._c = TestClient(Hub(store, token="t").app(), headers=H)
    monkeypatch.setattr(tui.CtxApp, "listen_ws", lambda self: None)
    joined = []
    monkeypatch.setattr(tui.CtxApp, "join_tmux", lambda self: joined.append(1))
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(1)
        assert joined == [1]                                              # at start: role + Alt+N bindings
        assert not app.query("#attention") and "1 waiting on you" in app.query_one("#summary").render().plain
        t = app.query_one("#table")
        i = t.get_row_index(DEV)
        assert t.rows[t.coordinate_to_cell_key((i, 0)).row_key].height == 2 and "└ Ship it?" in t.get_row_at(i)[4].plain
        assert all(t.rows[t.coordinate_to_cell_key((j, 0)).row_key].height == 1 for j in range(t.row_count) if j != i)
        bar = app.query_one("#keys")
        shown = bar.render().plain
        assert bar.size.height == len(shown.splitlines()) > 1                       # it grows to fit
        assert all(b.description in shown for b in tui.CtxApp.BINDINGS if b.show)   # nothing cut off
        t = app.query_one("#table")
        nums = [t.get_row_at(i)[0].plain for i in range(t.row_count)]
        assert nums == [str(n) for n in range(1, 10)] + ["", ""] and app.slots[0] == "laptop/claude/s9"   # busy first; 10+ unnumbered
        app.action_toggle_ws(); await pilot.pause(0.3)
        rows = [(t.get_row_at(i)[0].plain, str(t.coordinate_to_cell_key((i, 0)).row_key.value)) for i in range(t.row_count)]
        sessions = [(n, k) for n, k in rows if not k.startswith("ws:")]
        assert [k for _, k in sessions] == app.slots and all(not n for n, k in rows if k.startswith("ws:"))   # headers unnumbered
        assert [n for n, _ in sessions] == [str(i) for i in range(1, 10)] + ["", ""]                         # still 1…9 in order
        opened = []
        monkeypatch.setattr(app, "open_key", opened.append)
        await pilot.press(tui.slot_key(2)); await pilot.pause(0.2)
        assert opened == [app.slots[1]]
        await pilot.press("question_mark"); await pilot.pause(0.3)
        assert isinstance(app.screen, tui.Help) and app.screen.size == app.size        # the whole pane
        scroll = app.screen.query_one("#help")
        await pilot.press("pagedown"); await pilot.pause(0.2)
        assert scroll.scroll_y > 0                                        # it scrolls
        await pilot.press("escape"); await pilot.pause(0.2)
        assert not isinstance(app.screen, tui.Help)
        await pilot.press("question_mark"); await pilot.pause(0.2); await pilot.press("q"); await pilot.pause(0.2)
        assert not isinstance(app.screen, tui.Help) and opened == [app.slots[1]]     # q closes help, doesn't detach


def test_help_documents_every_key_the_board_binds():
    documented = {k for keys, _, _ in tui.HELP_KEYS for k in keys}
    for b in tui.CtxApp.BINDINGS:
        if str(b.action).startswith("slot("):
            assert "slot" in documented
        elif str(b.action).startswith("select_slot("):
            assert "select_slot" in documented
        else:
            for k in b.key.split(","):
                assert k.strip() in documented, (k, b.action)
    bound = {k.strip() for b in tui.CtxApp.BINDINGS for k in b.key.split(",")}
    assert documented - {"slot", "select_slot"} <= bound                             # and every documented key is bound
    text = tui.help_text()
    assert text.index("KEYS") < text.index("SESSION STATE") < text.index("RESTARTING THE BOARD")   # keys, legend, how-tos
    assert all(shown in text for _, shown, _ in tui.HELP_KEYS)


def test_the_key_bar_wraps_without_splitting_a_key_from_its_label():
    shown = [b for b in tui.CtxApp.BINDINGS if b.show]
    for width in (24, 40, 58, 200):
        lines = tui.key_bar(tui.CtxApp.BINDINGS, width).plain.splitlines()
        assert all(len(ln) <= width for ln in lines), width
        pairs = [f"{tui.KEY_NAMES.get(b.key, b.key)} {b.description}" for b in shown]
        assert all(any(pr in ln for ln in lines) for pr in pairs), width              # each pair whole, on one line
        assert " ".join(lines) == " ".join(pairs)                                       # in order, nothing else
    assert len(tui.key_bar(tui.CtxApp.BINDINGS, 200).plain.splitlines()) == 1


# -- one list, pinned order (no separate attention box) ----------------------------------------------------------
def _row(key, st="idle", **kw):
    return {"key": key, "live_status": st, **kw}


def test_a_session_keeps_its_place_until_one_above_it_leaves():
    b = SimpleNamespace(sessions=[_row("a", "busy"), _row("b"), _row("c")], show_ended=False, pins={}, next_pin=0)
    order = lambda: [s["key"] for s in tui.CtxApp._pin(b)]
    assert order() == ["a", "b", "c"]                                 # a first load keeps the hub's order
    b.sessions = [_row("c", "busy"), _row("b", "waiting"), _row("a")]          # the hub re-sorts as states change
    assert order() == ["a", "b", "c"]                                 # the list doesn't
    b.sessions = [_row("d", "busy"), *b.sessions]
    assert order() == ["a", "b", "c", "d"]                            # a newcomer joins at the end
    b.sessions = [_row("a"), _row("b", "ended", ended=True), _row("c"), _row("d")]
    assert order() == ["a", "c", "d"]                                 # b ended (hidden): the ones below it move up
    b.show_ended = True
    assert order() == ["a", "c", "d", "b"]                            # shown again: it rejoined, at the end
    b.sessions = [_row("c"), _row("d"), _row("b")]
    assert order() == ["c", "d", "b"] and "a" not in b.pins           # gone from the hub: forgotten


def test_a_waiting_row_says_what_it_waits_on():
    assert tui.waiting_on({"open_asks": [{"kind": "plain", "text": "Ship it?"}]}) == "Ship it?"
    assert tui.waiting_on({"open_asks": [{"kind": "permission", "text": "allow Bash: rm x"}]}) == "permission: allow Bash: rm x"
    assert tui.waiting_on({"open_asks": [], "live_status": "waiting"}) == "a dialog is open in it"
    assert tui.waiting_on({"open_asks": [], "live_status": "idle"}) is None
    assert tui.waiting_on({"open_asks": [{"kind": "plain", "text": "old?"}], "live_status": "ended", "ended": True}) is None   # stale
    rows = [_row("a", "busy"), _row("b", "waiting"), _row("c", open_asks=[{"kind": "plain", "text": "?"}]), _row("e", "ended", ended=True)]
    assert tui.summary_line(rows, "laptop").plain == "ctx · laptop · 3 live · 2 waiting on you"
    assert tui.summary_line(rows[:1], None).plain == "ctx · all · 1 live · nothing waiting"


# -- k ends a session; y/n takes one key ---------------------------------------------------------------------------
async def test_a_confirm_takes_one_key_and_only_y_says_yes():
    from textual.app import App
    got = []

    class A(App):
        BINDINGS = [("k", "fired", "")]

        def on_mount(self):
            self.push_screen(tui.Confirm("end it?"), got.append)

        def action_fired(self):
            got.append("board saw the key")
    for key, want in (("y", True), ("Y", True), ("n", False), ("escape", False), ("enter", False), ("k", False)):
        app = A()
        async with app.run_test() as pilot:
            await pilot.pause(0.1); await pilot.press(key); await pilot.pause(0.1)
            assert not isinstance(app.screen, tui.Confirm)            # gone after that one key
        assert got[-1] is want, key                                      # and the board never saw it


def test_a_no_runs_nothing():
    ran, said = [], []
    for ok in (False, True):
        b = SimpleNamespace(push_screen=lambda screen, cb, ok=ok: cb(ok), notify=lambda m, **k: said.append(m))
        tui.CtxApp.confirm(b, "sure?", lambda: ran.append(1))
    assert ran == [1] and said == ["cancelled"]


def _ender(monkeypatch, pane=None, reach="", status="idle"):
    s = {"key": LAP, "harness": "claude", "host_id": "laptop", "title": "tabs", "live_status": status}
    seen = []
    b = SimpleNamespace(sessions=[s], selected=LAP, reach={LAP: reach}, cfg=SimpleNamespace(ssh={}),
                        notify=lambda m, **k: seen.append(("notify", m)), confirm=lambda prompt, yes: seen.append(("confirm", prompt, yes)))
    b._selected_session = lambda: s
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: True)
    monkeypatch.setattr(tui.tmux, "agent_pane", lambda key: pane)
    return b, seen


def test_k_asks_then_ends_the_agent_or_says_why_it_cant(monkeypatch):
    ended = []
    monkeypatch.setattr(tui.tmux, "end_agent", lambda p: ended.append(p) or 1)
    b, seen = _ender(monkeypatch, pane="P", status="busy")
    tui.CtxApp.action_end_session(b)
    (_, prompt, yes), = seen
    assert prompt == "end tabs (cc·laptop) (busy: it's working)?" and ended == []          # nothing until y
    yes()
    assert ended == ["P"] and seen[-1] == ("notify", "ending tabs")
    for reach, why in (("foreign", "it runs in another terminal: quit it there"), ("resume", "it isn't running")):
        b, seen = _ender(monkeypatch, reach=reach)
        tui.CtxApp.action_end_session(b)
        assert seen == [("notify", f"can't end it from here: {why}")]
    b, seen = _ender(monkeypatch)
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: False)
    tui.CtxApp.action_end_session(b)
    assert seen[0][1].startswith("k ends sessions in ctx's tmux")


def test_Q_takes_its_own_one_key_choice_and_M_still_a_y_n(monkeypatch):
    """Q's screen answers n / p / Esc instead of the y/n it used to be; M is still the one-key confirm. The whole Q
    path runs here — the screen, its answer, the record, the kill — over a board with no hub and nothing drawn."""
    killed, sent, seen = [], [], []
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: True)
    monkeypatch.setattr(tui.tmux, "panes", list)
    monkeypatch.setattr(tui.tmux, "agent_panes", lambda ps: [SimpleNamespace(key="a"), SimpleNamespace(key="b")])
    monkeypatch.setattr(tui.tmux, "my_session", lambda ps: "ctx")
    monkeypatch.setattr(tui.tmux, "kill_all", lambda: killed.append(1))

    class Board(tui.CtxApp):
        def __init__(self):                             # no cfg, no hub: only action_kill_all runs on this one
            self.sessions = []

        def notify(self, *a, **k):
            pass

        def push_screen(self, screen, cb):
            seen.append((screen, cb))

        def _live_here(self):                           # nothing the board can see is live in this tmux
            return []

    b = Board()
    tui.CtxApp.action_kill_all(b)
    screen, answer = seen[-1]
    assert isinstance(screen, tui.QuitScreen) and killed == []
    assert "[n] now" in screen.body().plain and "[p] park" in screen.body().plain
    answer("now")
    assert killed == [1]                                                  # the answer quit, once
    assert json.loads(tui.LAST_QUIT_FILE.read_text())["sessions"] == []   # nothing live: an empty record
    s = {"key": LAP, "harness": "claude"}
    b = SimpleNamespace(confirm=lambda prompt, yes: seen.append((prompt, yes)), send_message=lambda k, body: sent.append((k, body)),
                        _selected_session=lambda: s, notify=lambda *a, **k: None)
    monkeypatch.setattr("subprocess.run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="line one\nline two"))
    tui.CtxApp.action_message_buffer(b)
    assert seen[-1][0] == 'send 2 line(s) "line one line two" to it?' and sent == []
    seen[-1][1](); assert sent == [(LAP, "line one\nline two")]


async def test_no_row_overflows_the_pane_so_none_is_hidden(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    ago = lambda m: (datetime.now(timezone.utc) - timedelta(minutes=m)).isoformat().replace("+00:00", "Z")
    store = Store(tmp_path / "hub.db")
    keys = [f"devbox/claude/long{i}" for i in range(5)]
    for k in keys:
        _session(store, k, branch_="feat/a-really-long-branch-name-here", when=ago(10))
        store.upsert_turns(k, [{"idx": 0, "started_at": ago(12), "ended_at": ago(10), "user_text": "go", "user_origin": "human",
                                "assistant_text": "Which one?", "tally": {}, "events": [], "complete": True, "offset_end": 1,
                                "asks": [{"ref": "0:plain", "kind": "plain", "text": "Which one of these options? " * 4, "answered": False}]}], None)
        store.mark_viewed(k, ago(60))                                 # +1 unseen as well as ◐ on every row
    _live(store, "devbox", *((k, "idle") for k in keys))
    store.db.execute("UPDATE sessions SET title=?", ("a title far too long for any narrow side pane, " * 3,))
    cfg = Config(); cfg.hub.token = "t"; cfg.collector.host_id = "laptop"
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: False)
    monkeypatch.setattr(tui.CtxApp, "listen_ws", lambda self: None)
    # the title keeps 8 columns; what gives way, in order: the repo, the host, +N, then the ◐ age. Each width is the
    # old one plus the 5 the seen column took out of the row's budget.
    keeps = {39: ("cc ", False, False, False), 45: ("cc ", False, True, True), 55: ("cc·devbox ", False, True, True),
             65: ("cc·devbox ", True, True, True), 95: ("cc·devbox ", True, True, True)}
    for width, (where, repo, unseen, asked) in keeps.items():
        app = tui.CtxApp(cfg, None)
        app.client._c = TestClient(Hub(store, token="t").app(), headers=H)
        async with app.run_test(size=(width, 50)) as pilot:
            await pilot.pause(1)
            t = app.query_one("#table")
            assert t.row_count == 5 and t.virtual_size.width <= t.size.width, (width, t.virtual_size, t.get_row_at(0)[4].plain)
            assert not t.show_horizontal_scrollbar and t.size.height == 10            # 5 rows + 5 ↳ lines, all shown
            row = t.get_row_at(0)[4].plain.split("\n")[0][2:]                         # after the reach glyph (⇢)
            assert row.startswith(where) and ("@feat" in row) is repo, (width, row)
            assert row.endswith(" +1") is unseen and (" ◐" in row) is asked, (width, row)
            assert "a title" in row and len(row) == app._label_width() - 2, (width, row)   # the title fills the rest
            assert t.get_row_at(0)[3].plain == "1h00 "                                 # its seen column, past an hour


# -- what the board is looking at (seen column, and keeping last_viewed_at current) -------------------------------
class _LookClient:
    """A hub that records what these tests ask it to mark viewed; the keys in ``raises`` refuse their first post."""

    def __init__(self, rows, raises=()):
        self.rows, self.raises = rows, set(raises)
        self.posted: list[tuple[str, str]] = []

    def viewed(self, key, at):
        if key in self.raises:
            self.raises.discard(key)
            raise RuntimeError("hub down")
        self.posted.append((key, at))

    def sessions(self, host=None, live_only=False):
        return {"sessions": [dict(s) for s in self.rows], "change": 1}

    def session(self, key, turns=50):
        return dict(next((s for s in self.rows if s["key"] == key), {"key": key}), turns=[], asks=[], ledger=[],
                    messages=[])

    def attention(self, host=None):
        return {"items": []}

    def hosts(self):
        return [{"host_id": "laptop"}]

    def spend(self, frm, to, host=None):
        return None

    def ws_url(self):
        return "ws://x/v1"


def _looker(rows, raises=()) -> tuple[tui.CtxApp, _LookClient]:
    """A board nothing else is touching: no mount, no refresh, just the looked-at tracking and the rows it feeds."""
    cfg = Config(); cfg.hub.token = "t"; cfg.collector.host_id = "laptop"
    app = tui.CtxApp(cfg, None)
    app.sessions = [dict(s) for s in rows]
    app.client = _LookClient(rows, raises)
    return app, app.client


_A, _B, _C = "laptop/claude/a", "laptop/claude/b", "laptop/claude/c"


async def test_a_refresh_tracks_what_the_board_can_see(tmp_path, monkeypatch):
    """The refresh worker is the only thing that knows the viewer pane and this window's rows, so it is what keeps
    last_viewed_at current — nothing has to remember to mark a session viewed."""
    cfg = Config(); cfg.hub.token = "t"; cfg.collector.host_id = "laptop"
    rows = [{"key": _A, "host_id": "laptop", "harness": "claude", "session_id": "a", "live_status": "idle",
             "last_activity": "2026-10-29T10:00:00Z", "turn_count": 1, "meta": {}, "open_asks": []},
            {"key": _B, "host_id": "laptop", "harness": "claude", "session_id": "b", "live_status": "idle",
             "last_activity": "2026-10-29T10:00:00Z", "turn_count": 1, "meta": {}, "open_asks": []}]
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: True)
    monkeypatch.setattr(tui.tmux, "reap_viewer", lambda *a, **k: None)
    monkeypatch.setattr(tui.tmux, "restore_viewer", lambda *a, **k: None)
    monkeypatch.setattr(tui.tmux, "panes", lambda *a, **k: [])
    monkeypatch.setattr(tui.tmux, "reach_all", lambda sessions, host=None, ssh=None: {})
    monkeypatch.setattr(tui.tmux, "visible_key", lambda ps=None, sessions=None: _A)
    monkeypatch.setattr(tui.tmux, "on_screen_keys", lambda ps=None, sessions=None: {_B})
    monkeypatch.setattr(tui.CtxApp, "listen_ws", lambda self: None)
    monkeypatch.setattr(tui.CtxApp, "join_tmux", lambda self: None)
    app = tui.CtxApp(cfg, None)
    app.client = _LookClient(rows)
    async with app.run_test(size=(60, 30)) as pilot:
        await pilot.pause(1)
        assert sorted(k for k, _ in app.client.posted) == [_A, _B]     # the viewer's row and this window's, at once
        assert app._looked == {_A, _B}
        app.client.posted.clear()
        app.refresh_data(); await pilot.pause(1)                       # still looking: nothing to say
        assert app.client.posted == []


def test_the_first_look_posts_its_viewed_once_and_then_only_every_minute():
    app, hub = _looker([{"key": _A}, {"key": _B}])
    app._track_looked({_A}, 1000.0)
    assert [k for k, _ in hub.posted] == [_A] and hub.posted[0][1].endswith("Z")
    app._track_looked({_A}, 1001.0)                                    # still looking at it a second later
    assert [k for k, _ in hub.posted] == [_A]
    app._track_looked({_A}, 1000.0 + tui.LOOK_REFRESH_S)               # a minute on: say so again
    assert [k for k, _ in hub.posted] == [_A, _A]
    app._track_looked({_A}, 1000.0 + tui.LOOK_REFRESH_S + 30)          # and not yet
    assert [k for k, _ in hub.posted] == [_A, _A]


def test_looking_away_posts_it_once_and_a_hub_that_refuses_is_not_the_board_problem():
    app, hub = _looker([{"key": _A}, {"key": _B}])
    posted = lambda: [k for k, _ in hub.posted]
    app._track_looked({_A, _B}, 1000.0)
    assert sorted(posted()) == sorted([_A, _B])                       # a set: either order
    hub.posted.clear()
    app._track_looked({_A}, 1010.0)                                    # B went off the screen: marked once, there
    assert posted() == [_B]
    hub.posted.clear()
    app._track_looked(set(), 1020.0)                                   # so did A
    assert posted() == [_A]
    hub.posted.clear()
    app._track_looked(set(), 1030.0)                                   # nothing on screen and nothing left: nothing
    assert posted() == []
    app._track_looked({_B}, 1040.0)                                    # back on: marked afresh
    assert posted() == [_B] and app._looked == {_B} and app._looked_posted[_B] == 1040.0
    app, hub = _looker([{"key": _A}, {"key": _B}], raises={_A})        # A's post raises
    app._track_looked({_A, _B}, 1000.0)
    assert posted() == [_B] and app._looked == {_A, _B}                # B was still marked, A's failed post isn't held
    app._track_looked({_A, _B}, 1001.0)
    assert posted() == [_B, _A]                                        # A asked again, B kept its minute


async def test_a_row_shows_now_an_age_or_a_dash_for_since_you_last_looked(tmp_path, monkeypatch):
    """The seen column: now for what the board has on its screen, an age for what it marked, and – for what it never
    opened. The rows stay inside the pane: a horizontal scrollbar would hide the last one."""
    from datetime import datetime, timedelta, timezone
    ago = lambda m: (datetime.now(timezone.utc) - timedelta(minutes=m)).isoformat().replace("+00:00", "Z")
    store = Store(tmp_path / "hub.db")
    NOW_, ON, OLD, NEVER = "laptop/claude/n", "laptop/claude/on", "laptop/claude/old", "laptop/claude/never"
    for k in (NOW_, ON, OLD, NEVER):
        _session(store, k, when=ago(10))
    store.mark_viewed(NOW_, ago(30)); store.mark_viewed(ON, ago(30))   # ON is on screen now, so its mark is current
    store.mark_viewed(OLD, ago(75))
    _live(store, "laptop", *((k, "idle") for k in (NOW_, ON, OLD, NEVER)))
    cfg = Config(); cfg.hub.token = "t"; cfg.collector.host_id = "laptop"
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: False)
    monkeypatch.setattr(tui.CtxApp, "listen_ws", lambda self: None)
    for width in (40, 60):
        app = tui.CtxApp(cfg, None)
        app.client._c = TestClient(Hub(store, token="t").app(), headers=H)
        async with app.run_test(size=(width, 30)) as pilot:
            await pilot.pause(1)
            app.visible_key, app.on_screen = NOW_, {ON}                # one in the viewer, one in this window
            app.render_table()
            t = app.query_one("#table")
            assert not t.show_horizontal_scrollbar and t.virtual_size.width <= t.size.width, (width, t.virtual_size)
            seen = {t.coordinate_to_cell_key((i, 0)).row_key.value: t.get_row_at(i)[3].plain.strip()
                    for i in range(t.row_count)}                        # the column pads what it holds to 4
            assert seen[NOW_] == "now" and seen[ON] == "now", (width, seen)   # the viewer's row and this window's
            assert seen[OLD] == "1h15", (width, seen)
            assert seen[NEVER] == "–", (width, seen)


async def test_a_row_the_board_is_looked_at_says_so_in_its_detail(tmp_path, monkeypatch):
    store = Store(tmp_path / "hub.db")
    _session(store, LAP, when="2026-10-29T10:00:00Z")
    store.mark_viewed(LAP, "2026-10-29T09:00:00Z")
    cfg = Config(); cfg.hub.token = "t"; cfg.collector.host_id = "laptop"
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: False)
    monkeypatch.setattr(tui.CtxApp, "listen_ws", lambda self: None)
    app = tui.CtxApp(cfg, None)
    app.client._c = TestClient(Hub(store, token="t").app(), headers=H)
    async with app.run_test(size=(60, 30)) as pilot:
        await pilot.pause(1)
        assert " · seen " in app.query_one("#detail_text").render().plain
        app.on_screen = {LAP}                                          # it came onto the screen: the mark is moot
        app.render_detail(store.session(LAP))
        t = app.query_one("#detail_text").render().plain
        assert " · on screen now" in t and " · seen " not in t


def test_the_tracker_llm_is_set_by_env_without_a_config_file(monkeypatch):
    from ctxswitch.common.config import SeatConfig
    for v in ("CTXSWITCH_SEAT_URL", "CTXSWITCH_SEAT_MODEL", "CTXSWITCH_SEAT_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    s = SeatConfig()
    assert (s.url, s.model, s.api_key) == ("http://127.0.0.1:4000/v1", "saint-local-text", "local")
    monkeypatch.setenv("CTXSWITCH_SEAT_URL", "http://llm:8000/v1"); monkeypatch.setenv("CTXSWITCH_SEAT_MODEL", "qwen3-30b")
    monkeypatch.setenv("CTXSWITCH_SEAT_API_KEY", "k")
    s = SeatConfig()
    assert (s.url, s.model, s.api_key) == ("http://llm:8000/v1", "qwen3-30b", "k")
    monkeypatch.setenv("CTXSWITCH_SEAT_MODEL", "")                     # compose passes unset ones as ""
    assert SeatConfig().model == "saint-local-text"


def test_the_suite_never_writes_the_real_popup_log_or_sees_the_real_tmux():
    import os
    from pathlib import Path
    from ctxswitch.client import notify
    assert notify.LOG != Path.home() / ".local/state/ctxswitch/popup.log"
    assert "TMUX" not in os.environ and "TMUX_PANE" not in os.environ
