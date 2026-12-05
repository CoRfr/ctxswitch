"""The board's control socket: a unix socket another program drives `ctx tui` through.

The owner's Stream Deck daemon is the client (the whole wire contract is in docs/board-control.md). It can't see the
board's row numbers or which session sits in the main pane — only this process knows `slots` and `visible_key` — so
the endpoint lives here, and every command runs a board action on the app's own event loop (an asyncio server on that
loop, so no `call_from_thread` anywhere).

The socket is 0600 under `~/.local/state/ctxswitch/board.sock` (env `CTXSWITCH_BOARD_SOCK`). A board that can't bind
one — a sandbox that refuses unix sockets, a directory it can't write — logs it and carries on: the board works, it
just can't be driven.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ctxswitch.client import fmt
from ctxswitch.common import deck_settings

if TYPE_CHECKING:                                        # only for the annotations: no cycle at runtime
    from ctxswitch.client.tui.app import CtxApp

PROTO = 1
COALESCE_S = 0.1                                         # one pushed state per this much, however many renders
PUSH_S = 30.0                                            # a subscriber that can't read this long is dropped
HOME_PATH = Path.home() / ".local/state/ctxswitch/board.sock"   # the operator's own board, when nothing redirects it
SOCK_FILE = Path(os.environ.get("CTXSWITCH_BOARD_SOCK") or HOME_PATH)


def under_test() -> bool:
    """Whether a test harness is running this board. The suite mounts the app by the hundred, and one binding the
    operator's own path would take the control endpoint off the board they are actually driving."""
    return "pytest" in sys.modules and not os.environ.get("CTXSWITCH_BOARD_SOCK")


def top_modal(app: "CtxApp"):
    """The screen on top, when it's one the control protocol can answer: the Picker, the Start screen or the y/n.
    The board pushes others (help, the host picker) and those are nobody's to drive from outside — except the Spend
    screen and the Stream Deck's settings screen, which answer `cancel` (their own Esc) without becoming anybody's
    option list."""
    from ctxswitch.client.tui.app import Confirm, DeckSettingsScreen, Picker, SpendScreen, StartScreen
    top = app.screen_stack[-1] if len(app.screen_stack) > 1 else None
    return top if isinstance(top, (Picker, StartScreen, Confirm, SpendScreen, DeckSettingsScreen)) else None


def input_focused(app: "CtxApp") -> bool:
    """Whether the board's text Input has focus with something to type into it: that's state's `"input"` modal.
    Hidden (its mode back to "filter" and nothing typed) it sits in the layout unfocused, which is not a modal."""
    try:
        box = app.query_one("#filter")
    except Exception:                                    # noqa: BLE001 - not composed yet
        return False
    return bool(box.display and box.has_focus) or app.input_mode != "filter"


def input_of(app: "CtxApp"):
    """The board's text Input, or None on a board that hasn't composed one yet."""
    try:
        return app.query_one("#filter")
    except Exception:                                    # noqa: BLE001 - not composed yet
        return None


def submit_input(app: "CtxApp") -> bool:
    """Enter, pressed in the board's text Input: the same message the keyboard posts, with the text it holds now.
    Only when that Input is what is on top (state's `"input"` modal) — a screen above it answers its own keys.
    False when none is open, which is what the `submit` command says rather than doing nothing."""
    if modal_of(app) != "input":
        return False
    box = input_of(app)
    if box is None:
        return False
    app.on_input_submitted(type(box).Submitted(box, box.value))
    return True


def input_text_of(app: "CtxApp"):
    """What `submit` would send: the Input's text while one is open, null otherwise. Both it and
    ``input_prompt_of`` are null exactly when `submit` would say "no input open", so a client can show what it would
    accept and know when it can't."""
    return input_of(app).value if modal_of(app) == "input" else None


def input_prompt_of(app: "CtxApp"):
    """What the open Input asks for, as it says in its own placeholder (null with none, or with no Input open): what
    a client shows beside the text so the operator knows what Enter would accept."""
    box = input_of(app)
    return None if (box is None or not input_focused(app)) else (str(box.placeholder or "") or None)


def modal_of(app: "CtxApp") -> str | None:
    """What's on top of the screen stack, as state names it: picker / start / confirm / spend / deck_settings /
    input, or None."""
    top = top_modal(app)
    if top is not None:
        from ctxswitch.client.tui.app import Confirm, DeckSettingsScreen, Picker, SpendScreen
        if isinstance(top, SpendScreen):
            return "spend"
        if isinstance(top, DeckSettingsScreen):
            return "deck_settings"
        if isinstance(top, Picker):
            return "picker"
        return "start" if not isinstance(top, Confirm) else "confirm"
    return "input" if input_focused(app) else None


def options_of(app: "CtxApp") -> list[dict]:
    """The numbered choices a `pick` accepts right now: the Picker's options, or the Start screen's profile keys (the
    ones its digit keys start). [] for anything else."""
    from ctxswitch.client.tui.app import Picker, StartScreen
    top = top_modal(app)
    opts = top.options if isinstance(top, Picker) else top._opts() if isinstance(top, StartScreen) else []
    return [{"n": n, "label": str(label)} for n, (label, _, _) in enumerate(opts, 1)]


START_RECENTS = 20                                        # a Start screen's rows a client can be shown, newest first


def start_of(app: "CtxApp") -> dict | None:
    """The Start screen's own state while it is on top — where its cursor is, how many rows it has marked, and its
    recent rows in screen order — so a client can drive it without the screen. Null with no Start screen up. Its
    profile choices are `options`, not here."""
    from ctxswitch.client.tui.app import StartScreen
    top = top_modal(app)
    if not isinstance(top, StartScreen):
        return None
    marked = set(top.marked)
    return {"cursor": top.cursor, "marked": len(marked),
            "recents": [{"key": str(s.get("key") or ""), "title": fmt.display_title(s),
                         "marked": s.get("key") in marked} for s in list(top.recents)[:START_RECENTS]]}


def move_highlight_or_cursor(app: "CtxApp", delta: int) -> bool:
    """One ▲▼ (or k/j) press, whichever of the two it is: while a Start screen is on top it moves that screen's
    cursor over the sessions to resume; otherwise it moves the board's highlight. True when there was a row to move
    onto — one of the screen's recents, or one of the board's slots — which is when `move` says it moved."""
    from ctxswitch.client.tui.app import StartScreen
    top = top_modal(app)
    if isinstance(top, StartScreen):
        top.move_cursor(delta)
        return bool(top.recents)
    return app.move_selection(delta)


def prompt_of(app: "CtxApp") -> str:
    """The y/n's question, "" for anything else."""
    from ctxswitch.client.tui.app import Confirm
    top = top_modal(app)
    return str(getattr(top, "prompt", "") or "") if isinstance(top, Confirm) else ""


# cmd -> the board's own action method, named after the key's action (the `action_` prefix dropped), so the second
# table in docs/board-control.md is the keyboard read another way: every Binding in CtxApp.BINDINGS has its line
# here. `new`, `start` and `end` are served in dispatch() itself, where they can carry the fresh state back with
# them; their binding names are here too, so the whole keyboard is answered from one place.
ACTIONS = {
    "resume": "action_resume", "message": "action_message", "reply": "action_reply",
    "message_buffer": "action_message_buffer", "message_work": "action_message_work",
    "misplace_move": "action_misplace_move", "misplace_keep": "action_misplace_keep",
    "misplace_drop": "action_misplace_drop", "detach": "action_detach", "kill_all": "action_kill_all",
    "cycle_host": "action_cycle_host", "filter": "action_filter", "toggle_ended": "action_toggle_ended",
    "mark_viewed": "action_mark_viewed", "toggle_ws": "action_toggle_ws", "refresh": "action_refresh",
    "toggle_popups": "action_toggle_popups", "retire": "action_retire", "help": "action_help",
    "metrics_host": "action_metrics_host", "pool_panel": "action_pool_panel", "pool_review": "action_pool_review",
    "pool_reviewer": "action_pool_reviewer", "pool_rounds_up": "action_pool_rounds_up",
    "pool_rounds_down": "action_pool_rounds_down", "wider": "action_wider", "narrower": "action_narrower",
    "list_shorter": "action_list_shorter", "list_taller": "action_list_taller", "list_auto": "action_list_auto",
    "clear_filter": "action_clear_filter", "metrics": "action_metrics", "exchange": "action_exchange",
    "spend": "action_spend",                                   # $ toggles: served in dispatch(), which can close
    "deck_settings": "action_deck_settings",                   # D likewise, and `deck_set` writes what it shows
    "new_session": "action_new_session", "end_session": "action_end_session", "start": "action_start",
    # the two names this protocol answered before the whole keyboard was wired up, kept for its first client
    "new": "action_new_session", "end": "action_end_session",
}
# two of them under the name the deck's middle row gives them, because that row says what they are for
ALIASES = {"gpu": "action_metrics", "pool": "action_pool_panel"}
# an action that does something to the session under the highlight, so with nothing highlighted it can only say no
NEEDS_SELECTION = frozenset({"resume", "message", "reply", "message_buffer", "message_work", "misplace_move",
                             "misplace_keep", "misplace_drop", "mark_viewed", "retire", "exchange"})
# the two of those that answer from a workstream header as well, the way `m` and `W` do on the keyboard
WORKSTREAM_OK = frozenset({"message", "message_work"})


def has_target(app: "CtxApp", cmd: str) -> bool:
    """Whether a command that acts on the highlighted row has one to act on. The actions' own guard is
    `_selected_session`, which sees only sessions. `m` and `W` widen it themselves to a workstream header (a `w`
    group's line) — that is what those two keys act on when the highlight sits there — so a header counts for them
    and for nobody else."""
    return (app._selected_session() is not None
            or (cmd in WORKSTREAM_OK and str(app.selected or "").startswith("ws:")))


def panels_of(app: "CtxApp") -> dict:
    """The two panels a key shows and hides: what the deck lights up to say which way they are set."""
    return {"gpu": bool(getattr(app, "metrics_on", False)), "pool": bool(getattr(app, "pool_on", False))}


def board_state(app: "CtxApp") -> dict:
    """The board as state: every real session as a row, in board order, with which one is in the main pane, which is
    highlighted, what modal is up and the choices it offers. A pool-job child isn't a row: it counts in its parent's
    `pool_jobs`, the same nesting `render_table` draws (through `_nest`, so the two can't drift apart).

    `n` is the row's position, past the nine the board draws a number for: a client that pages its own keys needs
    every row, and `slot` / `select` take any position listed here."""
    slots = list(app.slots)
    visible = {s["key"]: s for s in app._visible()}
    order, nested = app._nest(list(visible.values()))
    kids: dict[str, int] = {}
    for s in order:
        if s["key"] in nested:
            kids[fmt.link(s, "parent_key")] = kids.get(fmt.link(s, "parent_key"), 0) + 1
    by_key = {s["key"]: s for s in app.sessions}
    rows = []
    for n, key in enumerate(slots, 1):
        s = by_key.get(key) or {"key": key}
        rows.append({"n": n, "key": key, "title": fmt.display_title(s), "host": s.get("host_id") or "",
                     "harness": fmt.harness_label(s, getattr(app.cfg, "claude_profiles", None)),
                     "state": fmt.session_state(s), "visible": key == app.visible_key,
                     "selected": key == app.selected, "pool_jobs": kids.get(key, 0)})
    out = {"proto": PROTO, "rows": rows, "slots": slots, "visible_key": app.visible_key,
           "selected_key": app.selected, "modal": modal_of(app), "options": options_of(app),
           "start": start_of(app), "panels": panels_of(app),
           "settings": deck_settings.load_settings(deck_settings.FILE),
           "input_text": input_text_of(app), "input_prompt": input_prompt_of(app)}
    if out["modal"] == "confirm":
        out["prompt"] = prompt_of(app)
    return out


class ControlServer:
    """The NDJSON endpoint: one object per line each way, several clients at once, state pushed to whoever subscribes."""

    def __init__(self, app: "CtxApp", path: Path | None = None):
        self.app = app
        # the environment read here rather than as the default's value, which would freeze it at import: a test, or
        # a second board pointed at its own socket, sets it after the module was already loaded
        self.path = Path(path) if path is not None else Path(os.environ.get("CTXSWITCH_BOARD_SOCK") or HOME_PATH)
        self.subs: list = []                             # each: {"writer":…, "pending":bool, "last":float, "slow":bool}
        self._server = None
        self._timer = None
        self._pending = False

    def _said(self, why: str) -> None:
        """Why this board has no endpoint, on the app's log. A board that never got as far as having a log — a stub
        in a test — has nothing to say it on."""
        log = getattr(self.app, "log", None)
        if log is not None:
            log.warning(f"board control socket {self.path}: {why}")

    async def start(self) -> None:
        """Bind it. A board that can't — a sandbox that refuses unix sockets, a state directory it can't write —
        says so on its own log and runs without the endpoint, and so does one that finds another board already
        answering that path: the socket belongs to whichever board is really running."""
        if under_test() and self.path == HOME_PATH:
            self._said("a test board binds no control socket")   # the suite runs boards by the hundred: they must
            return                                              # never take over the one someone is driving
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if await self._live():
                self._server = None
                self._said("another board is already answering it")
                return
            self.path.unlink(missing_ok=True)            # a stale file from a board that died
            self._server = await asyncio.start_unix_server(self.handle, path=str(self.path))
            os.chmod(self.path, 0o600)
        except Exception as e:                           # noqa: BLE001 - the board must still run
            self._server = None
            self._said(f"{e.__class__.__name__}: {e}")

    async def _live(self) -> bool:
        """Whether something answers on this path already: a stale file refuses the connection, a live board takes
        the handshake, and that's the difference between unlinking it and leaving another board's endpoint alone."""
        try:
            _r, writer = await asyncio.wait_for(asyncio.open_unix_connection(path=str(self.path)), timeout=0.5)
        except Exception:                                # noqa: BLE001 - refused or absent: nobody is there
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:                                # noqa: BLE001
            pass
        return True

    async def stop(self) -> None:
        """Close the listener and take the file away, so a client connecting later gets "no such file" rather than
        hanging on a socket nothing listens on."""
        for sub in list(self.subs):
            try:
                sub["writer"].close()
            except Exception:                            # noqa: BLE001
                pass
        self.subs.clear()
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        self._pending = False
        srv, self._server = self._server, None
        if srv is not None:
            srv.close()
            try:
                await srv.wait_closed()
            except Exception:                            # noqa: BLE001 - the app is going down
                pass
        if srv is None:                                  # never bound — a test board, or one that found another board
            return                                       # answering: the file is that board's, not ours to take away
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def push_state(self) -> None:
        """Note that the board changed. The push itself goes out at most once per COALESCE_S, so a burst of re-renders
        costs one line per subscriber, not one per render."""
        if not self.subs:
            return
        self._pending = True
        if self._timer is None:
            self._timer = self.app.set_timer(COALESCE_S, self._flush)

    async def _flush(self) -> None:
        self._timer = None
        if not self._pending:
            return
        self._pending = False
        if not self.subs:
            return
        line = (json.dumps({"event": "state", "state": board_state(self.app)}) + "\n").encode()
        now = asyncio.get_running_loop().time()
        for sub in list(self.subs):
            if sub["pending"]:                           # it hasn't taken the last line yet
                if now - sub["last"] > PUSH_S:
                    self._drop(sub)                      # a client that stopped reading: stop writing to it
                    continue
                sub["slow"] = True                       # it gets the newest state instead of this one
                self._pending = True
                continue
            sub["pending"] = True
            try:
                sub["writer"].write(line)
                await sub["writer"].drain()
                sub["pending"] = False
            except Exception:                            # noqa: BLE001 - a client that died mid-write
                self._drop(sub)
        if self._pending and self.subs:                  # a back-pressure push, so it can't cascade
            self._timer = self.app.set_timer(COALESCE_S, self._flush)

    def _drop(self, sub: dict) -> None:
        if sub in self.subs:
            self.subs.remove(sub)
        try:
            sub["writer"].close()
        except Exception:                                # noqa: BLE001
            pass

    def dispatch(self, req: dict) -> dict:
        """Run one request on the app's loop and say what came of it. The reply is sent after the action ran."""
        app = self.app
        cmd = req.get("cmd")
        from ctxswitch.client.tui.app import DeckSettingsScreen, SpendScreen, StartScreen
        # the first two are modals with no cancel() of their own; the third answers move / submit / mark itself
        if cmd == "hello":
            return {"ok": True, "proto": PROTO, "state": board_state(app)}
        if cmd == "state":
            return {"ok": True, "state": board_state(app)}
        if cmd == "subscribe":
            return {"ok": True, "state": board_state(app)}
        if cmd in ("slot", "select"):
            n = req.get("n")
            if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= len(app.slots):
                return {"ok": False, "error": "no such slot"}
            if cmd == "slot":
                app.open_key(app.slots[n - 1])
            else:
                app.select_key(app.slots[n - 1])
            return {"ok": True, "state": board_state(app)}
        if cmd == "move":
            delta = req.get("delta")
            if not isinstance(delta, int) or isinstance(delta, bool) or delta not in (-1, 1):
                return {"ok": False, "error": "bad request"}
            # a Start screen on top owns the cursor: its ▲▼ walk the sessions to resume, not the board's rows
            return ({"ok": True, "state": board_state(app)} if move_highlight_or_cursor(app, delta)
                    else {"ok": False, "error": "no such slot"})
        if cmd in ("new", "start", "end"):
            {"new": app.action_new_session, "start": app.action_start, "end": app.action_end_session}[cmd]()
            return {"ok": True, "state": board_state(app)}
        if cmd == "pick":
            n = req.get("n")
            top = top_modal(app)
            if not isinstance(n, int) or isinstance(n, bool) or n < 1:
                return {"ok": False, "error": "bad request"}
            from ctxswitch.client.tui.app import Confirm
            if top is None or isinstance(top, Confirm):
                return {"ok": False, "error": "no picker open"}
            return ({"ok": True, "state": board_state(app)} if top.choose(n)
                    else {"ok": False, "error": "no such option", "state": board_state(app)})
        if cmd == "confirm":
            top = top_modal(app)
            from ctxswitch.client.tui.app import Confirm
            if not isinstance(top, Confirm):
                return {"ok": False, "error": "no confirm open"}
            top.answer(bool(req.get("yes")))
            return {"ok": True, "state": board_state(app)}
        if cmd == "submit":
            top = top_modal(app)
            if isinstance(top, StartScreen):           # Enter on the Start screen: resume what it has marked
                return ({"ok": True, "state": board_state(app)} if top.accept()
                        else {"ok": False, "error": "nothing to resume"})
            return ({"ok": True, "state": board_state(app)} if submit_input(app)   # Enter inside the board's Input
                    else {"ok": False, "error": "no input open"})
        if cmd == "mark":                              # Space on the Start screen: mark the row its cursor is on
            top = top_modal(app)
            if not isinstance(top, StartScreen):
                return {"ok": False, "error": "no start screen open"}
            return ({"ok": True, "state": board_state(app)} if top.toggle_mark()
                    else {"ok": False, "error": "nothing to resume"})
        if cmd == "cancel":
            if modal_of(app) == "input":               # Esc out of the box: what the Esc binding itself does
                app.action_clear_filter()
                return {"ok": True, "state": board_state(app)}
            top = top_modal(app)
            if isinstance(top, (SpendScreen, DeckSettingsScreen)):   # their own Esc — neither has a cancel of its own
                app.pop_screen()
            elif top is not None:
                top.cancel()
            return {"ok": True, "state": board_state(app)}
        if cmd == "spend":                             # $'s own toggle: the screen answers to itself, not to us
            if isinstance(app.screen, SpendScreen):
                app.pop_screen()
            else:
                app.action_spend()
            return {"ok": True, "state": board_state(app)}
        if cmd == "deck_settings":                     # D's own toggle, same as $'s
            if isinstance(app.screen, DeckSettingsScreen):
                app.pop_screen()
            else:
                app.action_deck_settings()
            return {"ok": True, "state": board_state(app)}
        if cmd == "deck_set":                          # the deck's settings, with or without the screen up
            changes, bad = {}, False
            for key in ("top_row", "brightness", "animations"):
                if key not in req:
                    continue
                value = deck_settings._valid(key, req[key])
                if value is None:
                    bad = True
                else:
                    changes[key] = value
            if bad:
                return {"ok": False, "error": "bad setting"}
            if changes:                              # nothing to change is no change: say what stands
                deck_settings.save_settings(deck_settings.FILE, changes)
                self.push_state()                    # subscribers mirror the settings, so say they changed
                top = app.screen_stack[-1] if len(app.screen_stack) > 1 else None
                if isinstance(top, DeckSettingsScreen):
                    top.settings = deck_settings.load_settings(deck_settings.FILE)   # the screen shows the file
                    top.refresh_body()
            return {"ok": True, "settings": deck_settings.load_settings(deck_settings.FILE),
                    "state": board_state(app)}
        action = ALIASES.get(cmd) or ACTIONS.get(cmd)
        if action is not None:
            if cmd in NEEDS_SELECTION and not has_target(app, cmd):
                return {"ok": False, "error": "nothing selected"}
            getattr(app, action)()
            return {"ok": True, "state": board_state(app)}
        return {"ok": False, "error": "unknown cmd"}

    async def handle(self, reader, writer) -> None:
        """One client: a line in, a reply out, until it hangs up or stops reading."""
        sub = {"writer": writer, "pending": False, "last": 0.0, "slow": False}
        try:
            while True:
                try:
                    raw = await reader.readline()
                except (asyncio.IncompleteReadError, ConnectionError, ValueError):
                    return               # ValueError: a line past the reader's own limit
                if not raw:
                    return
                try:
                    req = json.loads(raw.decode("utf-8", "replace"))
                except (ValueError, UnicodeDecodeError):
                    req = None
                if not isinstance(req, dict):
                    reply = {"ok": False, "error": "bad request"}     # the connection stays open
                elif req.get("cmd") == "subscribe":
                    if sub not in self.subs:
                        self.subs.append(sub)
                    reply = self.dispatch(req)
                    sub["last"], sub["pending"] = asyncio.get_running_loop().time(), False
                else:
                    try:
                        reply = self.dispatch(req)
                    except Exception as e:               # noqa: BLE001 - a board action must not kill the client's line
                        reply = {"ok": False, "error": f"board: {e.__class__.__name__}"}
                rid = req.get("id") if isinstance(req, dict) else None
                if rid is not None:
                    reply["id"] = rid
                try:
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
                except Exception:                        # noqa: BLE001 - it went away mid-reply
                    break
                if reply.get("ok") and req.get("cmd") == "subscribe":
                    sub["last"] = asyncio.get_running_loop().time()
                    sub["pending"] = False
        finally:
            self._drop(sub)
            try:
                writer.close()
            except Exception:                            # noqa: BLE001
                pass
