"""`ctx tmux` as root: which login the board switches to, how it is re-executed, and that the switch happens before
anything touches tmux. The board was started once from a root shell whose HOME was still the operator's: every agent
pane it spawned inherited root, so ssh read /root/.ssh (the operator's host aliases and keys invisible: git push and
fetch failing), files came out root-owned and user systemd units misbehaved. Nothing in `ctx` noticed.

Pure: no privilege change, no tmux server, and no /etc/passwd — the uid→name lookup is a parameter.

Mutant proof: delete the ``board_user`` call at the top of ``bootstrap`` and
``test_ctx_tmux_as_root_re_executes_before_touching_tmux`` fails (nothing execs, so the run reaches the tmux stubs,
which raise). Hard-code ``as_root=False`` in that call and
``test_ctx_tmux_as_root_with_as_root_runs_the_board_as_root_after_all`` fails the same way."""
import os
import re
import shutil
import types

import pytest

from ctxswitch.client import cli, tmux

REAL_STAT = os.stat        # the real ones, captured before any test stubs them: the stubs delegate to these
REAL_EXPANDUSER = os.path.expanduser


class Executed(Exception):
    """Raised by the stubbed ``os.execvpe`` instead of replacing the process; ``.a`` carries (file, argv, env)."""

    def __init__(self, args):
        super().__init__("execvpe was called")
        self.a = args


def home_owned_by(monkeypatch, tmp_path, uid):
    """``$HOME`` owned by ``uid``, answered for exactly that one path: everything else — pytest's own bookkeeping
    included — goes to the real ``os.stat``, so a stub here can't outlive the assertion that needed it."""
    home = tmp_path / "operator-home"
    monkeypatch.setattr(tmux.os.path, "expanduser",
                        lambda p: str(home) if p == "~" else REAL_EXPANDUSER(p))
    monkeypatch.setattr(tmux.os, "stat",
                        lambda p, *a, **k: types.SimpleNamespace(st_uid=uid) if str(p) == str(home) else REAL_STAT(p, *a, **k))
    return home


def as_root(monkeypatch, tmp_path, pw_name="alice", sudo_user="alice"):
    """This process as root: geteuid 0, SUDO_USER set, $HOME owned by ``pw_name`` at uid 1000. ``runuser`` is
    answered for either way, so the argv a test expects is the same on a box that has it or hasn't, and no stub
    below can reach the real /etc/passwd."""
    monkeypatch.setattr(tmux.os, "geteuid", lambda: 0)
    if sudo_user:
        monkeypatch.setenv("SUDO_USER", sudo_user)
    else:
        monkeypatch.delenv("SUDO_USER", raising=False)
    home_owned_by(monkeypatch, tmp_path, 1000)
    monkeypatch.setattr(tmux.pwd, "getpwnam",
                        lambda name: types.SimpleNamespace(pw_name=name, pw_dir=f"/home/{name}"))
    monkeypatch.setattr(tmux.pwd, "getpwuid",
                        lambda uid: types.SimpleNamespace(pw_name=pw_name, pw_dir=f"/home/{pw_name}"))
    monkeypatch.setattr(shutil, "which", lambda cmd, *a, **k: "/usr/sbin/runuser" if cmd == "runuser" else None)


def no_tmux_at_all(monkeypatch, tmux):
    """Any tmux call fails the test: the switch has to happen before the board so much as asks what's running."""
    def gone(*a, **k):
        raise AssertionError(f"asked tmux before switching to the operator: {' '.join(str(x) for x in a)}")
    monkeypatch.setattr(tmux, "_run", gone)
    monkeypatch.setattr(tmux.subprocess, "run", gone)


def board_stubbed(monkeypatch, tmux):
    """The board's own tmux calls answered without a server, recording them — the way the board tests stub them, so
    a test can see that a run got as far as building the layout. No ctx session yet, so it takes the new one.
    Returns what it recorded."""
    calls = []
    def run(args, **k):
        calls.append(tuple(args))
        return types.SimpleNamespace(returncode=1 if args[1:2] == ["has-session"] else 0, stdout="ctx\n", stderr="")
    monkeypatch.setattr(tmux, "_run", lambda *a, **k: calls.append(a) or "")
    monkeypatch.setattr(tmux.subprocess, "run", run)
    monkeypatch.setattr(tmux.os, "execvp", lambda f, argv: calls.append(("attach", f, list(argv))))
    monkeypatch.setattr(tmux, "restore_viewer", lambda *a, **k: None)    # the layout itself: tests/test_tmux.py
    return calls


# -- board_user ------------------------------------------------------------------------------------------------------

def test_a_board_started_by_an_ordinary_user_has_nothing_to_switch():
    assert tmux.board_user(1000, {"SUDO_USER": "alice"}, 1000, False) is None
    assert tmux.board_user(1000, {}, 0, False) is None           # a root-owned home too: still not root running it


def test_as_root_leaves_root_alone():
    assert tmux.board_user(0, {"SUDO_USER": "alice"}, 1000, True) is None


def test_a_home_that_wont_answer_is_read_as_nobody_and_not_as_a_crash(monkeypatch, tmp_path):
    """The owner of $HOME is asked for on every `ctx tmux`, so one that won't stat — HOME unset, or a home this
    login can't enter — must cost nothing to an ordinary run and read as no operator to a root one."""
    monkeypatch.setattr(tmux.os.path, "expanduser", lambda p: str(tmp_path / "no-such-home"))
    assert tmux._home_owner_uid() == 0
    monkeypatch.setenv("HOME", "")                               # expanduser("~") then falls to pwd, which answers
    assert tmux._home_owner_uid() == os.getuid()


def test_the_login_sudo_came_from_is_the_one_the_board_switches_to():
    assert tmux.board_user(0, {"SUDO_USER": "alice"}, 1000, False) == "alice"


def test_a_root_shell_that_was_never_sudoed_takes_the_owner_of_home():
    seen = []
    assert tmux.board_user(0, {}, 1000, False, uid_name=lambda u: seen.append(u) or "alice") == "alice"
    assert seen == [1000]                                        # asked about that uid, and only that one
    assert tmux.board_user(0, {"SUDO_USER": "root"}, 1000, False, uid_name=lambda u: "alice") == "alice"


def test_root_with_no_operator_to_switch_to_refuses_and_says_how_to_insist():
    with pytest.raises(SystemExit) as e:
        tmux.board_user(0, {}, 0, False)
    assert "--as-root" in str(e.value) and "running as root" in str(e.value)


# -- reexec_argv -----------------------------------------------------------------------------------------------------

def test_the_switch_prefers_runuser_and_keeps_the_tmux_options_in_order():
    argv = tmux.reexec_argv("alice", "/usr/bin/ctx", ["--width", "40", "--restart"], which=lambda c: "/usr/sbin/runuser")
    assert argv[:5] == ["runuser", "-u", "alice", "--", "/usr/bin/ctx"]
    assert argv[5:] == ["tmux", "--width", "40", "--restart"]


def test_without_runuser_the_switch_goes_through_sudo_with_a_home_of_theirs():
    argv = tmux.reexec_argv("alice", "/usr/bin/ctx", ["--restart"], which=lambda c: None)
    assert argv == ["sudo", "-u", "alice", "-H", "--", "/usr/bin/ctx", "tmux", "--restart"]


def test_the_options_are_handed_over_in_the_order_they_were_typed():
    assert tmux.reexec_args(["--width", "40", "--restart"]) == ["--width", "40", "--restart"]
    assert tmux.reexec_args(["--restart", "--width=18%"]) == ["--restart", "--width", "18%"]
    assert tmux.reexec_args([]) == []


def test_an_option_this_version_doesnt_know_is_refused_not_dropped():
    with pytest.raises(SystemExit) as e:
        tmux.reexec_args(["--somewhen"])
    assert "--somewhen" in str(e.value)


# -- bootstrap -------------------------------------------------------------------------------------------------------

def test_ctx_tmux_as_root_re_executes_before_touching_tmux(monkeypatch, tmp_path):
    ctx = tmp_path / "ctx"; ctx.write_text("#!/bin/sh\nexec ctxswitch \"$@\"\n"); ctx.chmod(0o755)
    monkeypatch.setattr(tmux.os.sys, "argv", [str(ctx), "tmux", "--width", "40", "--restart"])
    monkeypatch.setenv("HOME", "/root")                          # root's own shell: the home the switch leaves
    monkeypatch.setenv("TMUX", "/tmp/tmux-0/1,1")               # root's server, which the operator's board is not on
    monkeypatch.setenv("TMUX_PANE", "%7")
    monkeypatch.setattr(tmux.os.path, "abspath", lambda p: p)   # the stub ctx path is already absolute
    as_root(monkeypatch, tmp_path)
    no_tmux_at_all(monkeypatch, tmux)
    monkeypatch.setattr(tmux.os, "execvpe", lambda f, argv, env: (_ for _ in ()).throw(Executed((f, argv, env))))

    with pytest.raises(Executed) as e:
        tmux.bootstrap("40", restart=True)

    file, argv, env = e.value.a
    assert file == "runuser" and argv[0] == "runuser"
    assert argv == ["runuser", "-u", "alice", "--", str(ctx), "tmux", "--width", "40", "--restart"]
    assert env["HOME"] == "/home/alice" and env["USER"] == env["LOGNAME"] == "alice"
    assert "TMUX" not in env and "TMUX_PANE" not in env
    assert env.get("SUDO_USER") == "alice"                       # everything else carries over


def test_a_sudo_user_the_host_has_no_account_for_refuses_instead_of_tracebacking(monkeypatch, tmp_path, capsys):
    """SUDO_USER is just an environment variable: it can name an account that was removed, or one this box never
    had (a container's build sets it). That must read as a refusal with a way out, not a KeyError from pwd."""
    ctx = tmp_path / "ctx"; ctx.write_text("#!/bin/sh\nexit 0\n"); ctx.chmod(0o755)
    monkeypatch.setattr(tmux.os.sys, "argv", [str(ctx), "tmux"])
    monkeypatch.setattr(tmux.os.path, "abspath", lambda p: p)
    as_root(monkeypatch, tmp_path, sudo_user="ghost")
    monkeypatch.setattr(tmux.pwd, "getpwnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
    no_tmux_at_all(monkeypatch, tmux)
    monkeypatch.setattr(tmux.os, "execvpe",
                        lambda f, argv, env: (_ for _ in ()).throw(AssertionError(f"executed {argv} for no account")))
    with pytest.raises(SystemExit) as e:
        tmux.bootstrap("40")
    assert "ghost is not a user on this host" in str(e.value) and "--as-root" in str(e.value)
    assert "switching to ghost" not in capsys.readouterr().err     # nothing announced before we know it can work


def test_the_switch_says_so_on_stderr_before_it_execs(monkeypatch, tmp_path, capsys):
    ctx = tmp_path / "ctx"; ctx.write_text("#!/bin/sh\nexit 0\n"); ctx.chmod(0o755)
    monkeypatch.setattr(tmux.os.sys, "argv", [str(ctx), "tmux"])
    monkeypatch.setattr(tmux.os.path, "abspath", lambda p: p)
    as_root(monkeypatch, tmp_path)
    no_tmux_at_all(monkeypatch, tmux)
    monkeypatch.setattr(tmux.os, "execvpe", lambda f, argv, env: (_ for _ in ()).throw(Executed((f, argv, env))))
    with pytest.raises(Executed):
        tmux.bootstrap()
    err = capsys.readouterr().err
    assert "running as root" in err and "switching to alice" in err and "the operator" in err


def test_ctx_tmux_as_root_with_as_root_runs_the_board_as_root_after_all(monkeypatch, tmp_path):
    ctx = tmp_path / "ctx"; ctx.write_text("#!/bin/sh\nexit 0\n"); ctx.chmod(0o755)
    monkeypatch.setattr(tmux.os.sys, "argv", [str(ctx), "tmux", "--as-root"])
    monkeypatch.setattr(tmux, "WIDTH_FILE", tmp_path / "w")      # the remembered width, not the operator's real one
    monkeypatch.setattr(tmux.os, "execvpe",
                        lambda f, argv, env: (_ for _ in ()).throw(AssertionError(f"executed {argv} under --as-root")))
    as_root(monkeypatch, tmp_path)                          # root, with an operator there to switch to
    calls = board_stubbed(monkeypatch, tmux)

    assert tmux.bootstrap("40", as_root=True) == ""
    assert calls[0] == ("tmux", "has-session", "-t", "ctx")             # it went on to the existing path
    assert ("new-session", "-d", "-s", "ctx", "-n", "mgr", "-c", tmux.os.path.expanduser("~")) in calls
    assert ("attach", tmux.TMUX, ["tmux", "attach-session", "-t", "ctx"]) in calls


def test_as_root_still_refuses_when_there_is_no_operator_to_switch_to(monkeypatch, tmp_path):
    """The refusal is the way out when there's no operator to switch to at all, which is exactly when running the
    board as root is a choice rather than an accident — so ``--as-root`` has to be honoured there too."""
    monkeypatch.setattr(tmux.os, "geteuid", lambda: 0)
    monkeypatch.delenv("SUDO_USER", raising=False)
    home_owned_by(monkeypatch, tmp_path, 0)                       # a root-owned home: no operator to read it from
    monkeypatch.setattr(tmux, "WIDTH_FILE", tmp_path / "w")      # the remembered width, not the operator's real one
    monkeypatch.setattr(tmux.os, "execvpe",
                        lambda f, argv, env: (_ for _ in ()).throw(AssertionError(f"executed {argv} with no operator")))
    no_tmux_at_all(monkeypatch, tmux)
    with pytest.raises(SystemExit) as e:
        tmux.bootstrap("40")
    assert "--as-root" in str(e.value)

    calls = board_stubbed(monkeypatch, tmux)                     # with --as-root there's no refusal
    assert tmux.bootstrap("40", as_root=True) == ""
    assert calls[0] == ("tmux", "has-session", "-t", "ctx")


# -- the switch belongs to `ctx tmux`, not to the agent-exit wrapper ---------------------------------------------------

def test_the_switch_option_is_on_ctx_tmux_and_nowhere_else(capsys):
    """Of every subcommand the CLI has, only ``tmux`` declares ``--as-root``. ``tmux-exit`` in particular runs
    inside an agent pane and must never re-exec: that would run the exit handler as someone else, against another
    tmux server."""
    names = [n.strip() for n in
             re.search(r"\{\s*[a-z][a-z0-9,\s-]*\}", _help(capsys, ["--help"])).group(0).strip("{} ").split(",")]
    assert len(names) > 10
    with_flag = [n for n in names if "--as-root" in _help(capsys, [n, "--help"])]
    assert with_flag == ["tmux"]


def test_ctx_tmux_passes_what_the_operator_needs_through_to_bootstrap(monkeypatch):
    seen = []
    monkeypatch.setattr(tmux, "bootstrap", lambda *a, **k: seen.append(a) or "")
    _run_cli(["tmux", "--width", "18%", "--restart", "--as-root"])
    assert seen == [("18%", True, True)]
    _run_cli(["tmux"])
    assert seen[-1] == (None, False, False)


def _help(capsys, argv) -> str:
    """A command's own ``--help`` text on one line (argparse wraps the usage): it prints it and exits, which is how
    the CLI ends every run too."""
    with pytest.raises(SystemExit):
        cli.main(argv)
    return " ".join(capsys.readouterr().out.split())


def _run_cli(argv) -> None:
    with pytest.raises(SystemExit):                     # cli.main exits with the subcommand's return code
        cli.main(argv)
