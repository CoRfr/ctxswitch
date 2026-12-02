import json
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest


def installed(bins: dict[str, str], real=shutil.which) -> callable:
    """A ``shutil.which`` for monkeypatch: ``bins`` (name → its bin file) answers for those names and the machine
    answers for everything else. The other way round — saying what's *absent* — would have to name every binary
    the host has, which is why the autouse fixture below adds rather than subtracts."""
    def which(cmd, path=None, **kw):
        return bins.get(cmd) or (real(cmd, path=path, **kw) if path is not None else real(cmd, **kw))
    return which


def unix_sockets_ok() -> bool:
    """Whether this machine lets a test bind a unix socket, which collector delivery and every tmux server need.
    Some sandboxes refuse it outright (EPERM on socket/bind), the way they refuse tmux; a capability the kernel won't
    do is skipped the way a missing binary is, and the test still runs on a normal host."""
    p = Path(tempfile.gettempdir()) / f"ctxswitch-probe-{os.getpid()}.sock"
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError:
        return False
    try:
        s.bind(str(p))
    except OSError:
        return False
    finally:
        s.close()
        p.unlink(missing_ok=True)
    return True


@pytest.fixture(autouse=True)
def _private_shells(tmp_path_factory, monkeypatch):
    """No test reads or writes the real ~/.local/state/ctxswitch/shells: real `ctx shell` transcripts there would
    leak into every collector a test builds with the default config."""
    if "CTXSWITCH_SHELLS" not in __import__("os").environ:
        monkeypatch.setenv("CTXSWITCH_SHELLS", str(tmp_path_factory.mktemp("shells")))


@pytest.fixture(autouse=True)
def _no_real_tmux_or_popup_log(tmp_path, monkeypatch):
    """No test writes the operator's ~/.local/state/ctxswitch/popup.log, and none can reach their tmux server: the
    suite is often run from a pane of it, and TMUX would point a real display-popup or display-message at their
    screen. A test that wants tmux patches the calls it expects."""
    from ctxswitch.client import notify
    monkeypatch.setattr(notify, "LOG", tmp_path / "popup.log")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("CTXSWITCH_NO_SOUND", "1")             # and never plays a sound on their speakers


@pytest.fixture(autouse=True)
def _no_real_board_state(tmp_path, monkeypatch):
    """No test reads or writes the operator's own board state: a [ ] list cap they set on their board (list-rows)
    made a row-overflow test see 5 rows where it expected 10. A test that wants a cap writes its own."""
    from ctxswitch.client.tui import app as tui
    monkeypatch.setattr(tui, "LIST_FILE", tmp_path / "list-rows")
    # and Q's record of what it quit: the real one would make every Start screen test open with an offer to reopen
    # someone's last session, and the park tests would write into the operator's state directory
    monkeypatch.setattr(tui, "LAST_QUIT_FILE", tmp_path / "last-quit.json")
    # and P's pool panel: the real ~/.local/state file once said "on" (Rick opened the panel live) and every board
    # test then started with the pool panel up, pushing g's panel off the key bar; the P tests wrote to it too
    monkeypatch.setattr(tui, "POOL_PANEL_FILE", tmp_path / "pool-panel")


# what ctxswitch looks up on the machine to decide what it can start: every harness and the `ctx` wrapper an agent
# hands its pane to. A test that wants one missing says so itself — put `installed` on the module that checks, the
# way tests/test_install.py does, or put a bin dir of its own first on PATH.
HARNESS_BINS = ("claude", "pi", "agy", "ctx")


@pytest.fixture(autouse=True)
def _every_harness_present(tmp_path, monkeypatch):
    """n's picker and `ctx tmux new` ask the machine what's installed, so a clean container with none of them on PATH
    answered "claude is not installed on this host" where the laptop opens a window, and n offered the shell alone.
    Here they are always there: stub executables in the test's own dir, so the check sees a real file and a test that
    runs one gets a shell script that exits 0 rather than a file that doesn't exist. A test wanting a real agent
    puts its own bin dir first on PATH, which this doesn't shadow, or names `_ctx_bin` itself."""
    d = tmp_path / "harness-bins"          # not tmp_path itself: a test makes a tmp_path/"claude" dir of its own
    d.mkdir()
    bins = {}
    for name in HARNESS_BINS:
        p = d / name
        p.write_text('#!/bin/sh\nexit 0    # present for the install checks; a test that runs it wants nothing\n')
        p.chmod(0o755)
        bins[name] = str(p)
    monkeypatch.setattr(shutil, "which", installed(bins))


@pytest.fixture(autouse=True)
def _this_host_is_laptop(monkeypatch):
    """And no test asks the machine what this host is called. `tmux._this_host` reads it through config.load — the
    operator's config.toml, else the hostname — so the key a new shell session gets, and every session said to live
    here, came out as the container's node name in a suite written around "laptop". The same pin a test that names a
    session already sets on its own Config (cfg.collector.host_id = "laptop"); this is that one for the code that
    reads the config instead of being handed one. A test wanting another name patches tmux._this_host itself."""
    from ctxswitch.common import config
    real = config.load

    def load(*a, **kw):
        cfg = real(*a, **kw)
        cfg.collector.host_id = cfg.collector.host_id or "laptop"     # a test's own name always wins
        return cfg
    monkeypatch.setattr(config, "load", load)


@pytest.fixture
def jsonl(tmp_path: Path):
    """Write dict rows as a JSONL file; returns (path, offsets-after-each-line)."""
    def _w(rows, name="t.jsonl", trailing_partial: str | None = None):
        p = tmp_path / name
        offs = []
        with open(p, "wb") as f:
            for r in rows:
                f.write((json.dumps(r) + "\n").encode()); offs.append(f.tell())
            if trailing_partial is not None:
                f.write(trailing_partial.encode())
        return p, offs
    return _w


def feed_all(parser, rows):
    """Feed dict rows to a parser with synthetic offsets, then drain."""
    for i, r in enumerate(rows):
        parser.feed(r, (i + 1) * 100)
    return parser
