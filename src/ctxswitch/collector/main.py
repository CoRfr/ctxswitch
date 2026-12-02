"""ctx-collector entry point: index transcripts, poll liveness, push to the hub (outbound only).

Loop: initial scan -> watch transcript roots (watchfiles) + liveness poll every 5 s -> every event lands in the
local outbox -> a pusher drains the outbox to POST /v1/ingest with retry/backoff. The hub being down just grows
the outbox.
Messages: an inbox loop long-polls the hub for messages queued to this host's live sessions and writes each to the
session's own socket (collector/deliver.py), but only a session this collector's registry read says is live: the
hub names what is waiting, never where to write. Off with ``[collector] accept_messages = false``.
Windows-native Claude roots (read from WSL under /mnt/c) are polled every WIN_POLL_S instead: inotify does not fire
for writes made by Windows processes, and tasklist.exe (their liveness) costs ~1.5 s a call.
Metrics: every ``metrics_every`` seconds this host's CPU and GPUs are sampled and POSTed to the hub's /v1/metrics
(collector/metrics.py) — past the outbox, because a sample is worth seconds, not because it must arrive.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from watchfiles import Change, awatch


def ensure_shell_roots(roots) -> None:
    """Create the `ctx shell` transcript directories (0700) before watching: only directories that exist when the
    watch starts are watched, and the first shell on a host is what would otherwise create it."""
    for r, h in roots:
        if h == "shell":
            try:
                r.mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError:
                pass

from ctxswitch.collector.deliver import deliver, deliver_agy
from ctxswitch.collector.indexer import Indexer
from ctxswitch.collector import spool
from ctxswitch.collector.liveness import (fill_tmux_at, read_agy_presence, read_claude_registry, read_claude_win_registry,
                                          read_pi_registry, read_shell_registry, runtime_dir, tmux_panes)
from ctxswitch.common.wsl import windows_pids
from ctxswitch.collector.state import CollectorState
from ctxswitch.collector.metrics import LlmSampler, Sampler
from ctxswitch.common.config import Config, data_dir, load

log = logging.getLogger("ctxswitch.collector")
WIN_POLL_S = 30
POOL_POLL_S = 60                           # how often this host's saint-pool switch is read
POOL_HEARTBEAT_S = 600                     # ... and how often it is pushed even when it hasn't moved
POOL_TIMEOUT_S = 5                         # per health request: SAINT has been seen taking 3.3 s
POOL_TRIES = 2                             # requests before a host's pool is called unreachable
METRICS_TIMEOUT_S = 2                      # a sample is 2 s stale the moment it's posted; a slow POST isn't worth waiting on
_metrics_warned: set[str] = set()          # one WARNING per distinct way the metrics POST is failing, not one a sample
_budget_warned: set[str] = set()           # one WARNING per distinct way the budget command is failing, not one a poll


def read_budget(cmd: str, account: str, run=subprocess.run) -> dict[str, Any] | None:
    """This month's Bedrock budget as ``bedrock-spend`` says it: the bill and the limit, what's left, how far in.

    The hub can't ask the ccwb spend API itself (no token in that container), so the host that has one answers and
    pushes the answer. Two calls: ``<cmd> /quota/current-month --json`` for the limit, ``<cmd> --json`` for the bill.
    Never opens a browser (``BEDROCK_SPEND_BROWSER=none``): a cached token means it shouldn't need one, and a poll
    that opened a window on someone's desktop would be worse than no number.
    """
    env = {**os.environ, "BEDROCK_SPEND_BROWSER": "none"}
    docs: list[dict[str, Any]] = []
    for what, argv in (("quota", [cmd, "/quota/current-month", "--json"]), ("bill", [cmd, "--json"])):
        try:
            p = run(argv, capture_output=True, text=True, timeout=60, env=env)
        except Exception as e:                          # noqa: BLE001 - a missing tool, a timeout, anything
            _budget_once(f"{what}: {e.__class__.__name__}"); return None
        code = p if isinstance(p, int) else int(getattr(p, "returncode", 0) or 0)
        if code:
            _budget_once(f"{what}: exit {code}"); return None
        out = "" if isinstance(p, int) else (getattr(p, "stdout", "") or "")
        try:
            d = json.loads(out.decode() if isinstance(out, bytes) else out)
        except (ValueError, TypeError):
            _budget_once(f"{what}: not JSON"); return None
        if not isinstance(d, dict):
            _budget_once(f"{what}: not a JSON object"); return None
        docs.append(d)
    quota, bill = docs
    if not isinstance(bill.get("cost_usd"), (int, float)) or "monthly_cost_limit_usd" not in quota:
        _budget_once("no cost_usd / monthly_cost_limit_usd in its output")
        return None
    # a null limit is a real answer (no monthly cap set): the month's bill still shows, with nothing to compare it to
    lim = quota["monthly_cost_limit_usd"]
    limit = float(lim) if isinstance(lim, (int, float)) else None
    spent = float(bill["cost_usd"])
    return {"account": account, "month": bill.get("month") or "", "limit_usd": limit, "spent_usd": spent,
            "remaining_usd": round(max(0.0, limit - spent), 6) if limit else None,
            "pct_used": round(spent / limit * 100, 1) if limit else None,
            "enforcement": quota.get("enforcement_mode") or "",
            "expires_at": quota.get("expires_at") or "",
            "currency": bill.get("currency") or quota.get("currency") or "USD",
            "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "source": "bedrock-spend"}


def find_budget_cmd(cmd: str) -> str | None:
    """Where the budget command is: on PATH, else in ~/bin or ~/.local/bin, which a systemd --user unit's PATH
    leaves out (that's where `bedrock-spend` lives on the laptop, and without this the poll was silently off)."""
    if not cmd:
        return None
    home = Path.home()
    return shutil.which(cmd) or shutil.which(cmd, path=os.pathsep.join([str(home / "bin"), str(home / ".local" / "bin")]))


def _budget_once(why: str) -> None:
    if why not in _budget_warned:
        _budget_warned.add(why)
        log.warning("budget: %s", why)


def _metrics_once(why: str) -> None:
    if why not in _metrics_warned:
        _metrics_warned.add(why)
        log.warning("metrics: %s", why)


def read_pool(path: str, get=httpx.get) -> dict[str, Any] | None:
    """This host's local-pool switch: whether construction goes to the Qwen box, and whether that box answers.

    ``~/.claude/saint-pool`` is the whole state (present and non-empty = ON, its first line = the SAINT URL), so the
    file answers "off" and "on", and only a request to ``<url>/health`` tells on from unreachable. A collector with
    ``pool_file = ""`` reports nothing: the hub then keeps whatever it was told and the board calls no session stale.
    """
    if not path:
        return None
    p = Path(os.path.expanduser(path))
    try:
        url = p.read_text().split("\n", 1)[0].strip()
    except OSError:
        url = ""
    if not url:
        state = "off"
    else:
        state = "unreachable"
        for _ in range(POOL_TRIES):        # SAINT's /health can take >3 s to answer once (then ~10 ms): one slow
            try:                           # answer mustn't flag every session on the host as stale
                if get(url.rstrip("/") + "/health", timeout=POOL_TIMEOUT_S).status_code == 200:
                    state = "on"; break
            except Exception:              # noqa: BLE001 - down, unresolvable, timed out: try once more, then say so
                pass
    return {"host_id": "", "state": state, "url": url,
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


class Collector:
    def __init__(self, cfg: Config, once: bool = False):
        self.cfg, self.once = cfg, once
        self.host_id = cfg.host_id
        self.state = CollectorState(cfg.collector.queue_path or data_dir() / "collector-queue.db")
        self.ix = Indexer(cfg.collector, self.host_id, self.state, self._emit, cfg.claude_profiles)
        self._dirty = asyncio.Event()
        self._last_liveness: str | None = None
        self.spool = spool.spool_dir(cfg.collector.spool_dir)
        self.win_live: dict = {}                       # last Windows registry read (refreshed every WIN_POLL_S)
        self.live: dict = {}                           # key -> Liveness from the last registry read
        base = cfg.hub.url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {cfg.hub.token}"} if cfg.hub.token else {}
        self.urls = {"ingest": base + "/v1/ingest", "outbox": base + "/v1/outbox", "messages": base + "/v1/messages",
                     "metrics": base + "/v1/metrics"}
        c = cfg.collector
        self.sampler = Sampler(llm=LlmSampler(c.llm_seats, c.llm_window_s,
                                              duty_window_s=c.llm_duty_window_s) if c.llm_seats else None,
                               calls=self.ix.drain_calls)
        # this host's CPU/GPU, its vLLM seats when configured, and the agent API replies the indexer read since the
        # last sample (collector/metrics.py)

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        self.state.enqueue(kind, payload)
        self._dirty.set()

    # -- liveness -------------------------------------------------------------------------------------------------
    def poll_liveness(self) -> None:
        live: dict = {}
        for d in self.cfg.claude_sessions_dirs():
            live |= read_claude_registry(d, self.host_id)
        live |= read_pi_registry(runtime_dir(), self.host_id)
        live |= read_shell_registry(runtime_dir(), self.host_id)
        for r, h in self.ix.roots:
            if h == "agy" and r.is_dir():
                live |= read_agy_presence(r, self.host_id)
        live |= self.win_live
        # where each one runs in a tmux on this host: a registry entry that names its own "tmux" already answered, and
        # a Windows pid is from the other OS's process table, so it can never be one of this host's pane pids (they
        # are small integers too — a match there would be a coincidence worth not reporting). The panes are listed
        # only when something on this host still needs them; no tmux server just means no tmux_at.
        need = [l for l in live.values() if l.pid and not l.tmux_at and l.key.split("/")[1] != "claude-win"]
        if need:
            fill_tmux_at(need, tmux_panes())
        self.live = live
        self.ix.live_keys = set(live)
        snap = {"host_id": self.host_id, "sessions": [l.to_dict() for l in live.values()]}
        fp = json.dumps(snap, sort_keys=True)
        if fp != self._last_liveness:
            self._last_liveness = fp
            self._emit("liveness", snap)

    def win_sessions_dirs(self) -> list[Path]:
        """<windows home>/.claude/sessions for each <windows home>/.claude/projects root."""
        return [r.parent / "sessions" for r, h in self.ix.roots if h == "claude-win"]

    def read_windows_liveness(self) -> dict | None:
        """Blocking (tasklist.exe) but touches no collector state, so it can run in a thread. None = unknown."""
        live: dict = {}
        for d in self.win_sessions_dirs():
            got = read_claude_win_registry(d, self.host_id, windows_pids)
            if got is None:
                return None
            live |= got
        return live

    def poll_windows(self, live: dict | None) -> None:
        if live is not None:                           # interop unavailable: keep the last answer rather than end them all
            self.win_live = live
        self.poll_liveness()                           # first: poll() decides "ended" from live_keys
        self.ix.poll("claude-win")

    def drain_spool(self) -> int:
        n = spool.drain(self.spool, self._emit)
        if n:
            self.poll_liveness()                       # a hook event usually means a status change too
        return n

    # -- pusher ---------------------------------------------------------------------------------------------------
    async def push_loop(self) -> None:
        url, headers = self.urls["ingest"], self.headers
        info = {"collector": "0.0.1", "platform": platform.platform(), "python": platform.python_version()}
        backoff = 1.0
        async with httpx.AsyncClient(timeout=20) as client:
            while True:
                batch = self.state.pending(200)
                if not batch:
                    if self.once:
                        return
                    self._dirty.clear()
                    try:
                        await asyncio.wait_for(self._dirty.wait(), timeout=30)
                    except asyncio.TimeoutError:
                        pass
                    continue
                body = {"host_id": self.host_id, "info": info,
                        "events": [{"seq": s, "kind": k, "payload": p} for s, k, p in batch]}
                try:
                    r = await client.post(url, json=body, headers=headers)
                    r.raise_for_status()
                    acked = r.json().get("acked")
                    if acked is not None:
                        self.state.ack(int(acked))
                    backoff = 1.0
                    log.debug("pushed %d events (pending %d)", len(batch), self.state.pending_count())
                except (httpx.HTTPError, ValueError) as e:
                    log.warning("hub unreachable (%s); %d events queued, retry in %.0fs", e.__class__.__name__, self.state.pending_count(), backoff)
                    if self.once:
                        return
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)

    # -- messages -------------------------------------------------------------------------------------------------
    async def deliver_one(self, client: httpx.AsyncClient, m: dict[str, Any]) -> bool:
        """Deliver one queued message (at most once) and report it. False = not live here yet, or the report failed."""
        mid, key = int(m["id"]), m["key"]
        live = self.live.get(key)
        harness = key.split("/", 2)[1]
        if live is None or harness not in ("claude", "pi", "agy") or (harness != "agy" and not live.socket):
            return False                               # agy needs no socket: its pane, else the inbox it hooks
        done = self.state.get(f"msg:{mid}")
        if done is None:                               # never write the same message twice, even if the report is lost
            sid = key.split("/", 2)[2]
            kw = {"from_key": m.get("from_key"), "from_title": m.get("from_title"), "origin": m.get("origin")}
            err = (await deliver_agy(live, sid, m["body"], mid, **kw) if harness == "agy"
                   else await deliver(live.socket, harness, sid, m["body"], mid, **kw))
            done = err or ""
            self.state.set(f"msg:{mid}", done)
            log.info("message %d -> %s: %s", mid, key, done or "sent")
        try:
            r = await client.post(f"{self.urls['messages']}/{mid}/status", headers=self.headers,
                                  json={"host_id": self.host_id, "status": "failed" if done else "sent", "error": done or None})
            return r.status_code in (200, 409)         # 409: already reported
        except httpx.HTTPError:
            return False

    async def inbox_loop(self) -> None:
        if not self.cfg.collector.accept_messages:
            return
        async with httpx.AsyncClient(timeout=40) as client:
            while True:
                try:
                    r = await client.get(self.urls["outbox"], params={"host": self.host_id, "wait": 25, "agents": 1}, headers=self.headers)
                    r.raise_for_status()
                    msgs = r.json().get("messages") or []
                except (httpx.HTTPError, ValueError):
                    await asyncio.sleep(10); continue
                done = 0
                for m in msgs:
                    try:
                        done += await self.deliver_one(client, m)
                    except Exception:                  # noqa: BLE001
                        log.exception("message %s", m.get("id"))
                if msgs and not done:                  # the hub thinks it's live; our registry doesn't (yet)
                    await asyncio.sleep(5)

    # -- watchers -------------------------------------------------------------------------------------------------
    async def watch_loop(self) -> None:
        ensure_shell_roots(self.ix.roots)
        roots = [str(r) for r, h in self.ix.roots if r.is_dir() and h != "claude-win"]
        if not roots:
            log.warning("no transcript roots exist: %s", [str(r) for r, _ in self.ix.roots]); return
        async for changes in awatch(*roots, step=300):
            for change, path in changes:
                if change == Change.deleted or "/subagents/" in path:
                    continue
                if path.endswith(".db-wal") or path.endswith(".db"):            # an agy conversation (WAL mode)
                    path = path[:-4] if path.endswith(".db-wal") else path
                elif not path.endswith(".jsonl"):
                    continue
                try:
                    self.ix.process(Path(path))
                except Exception:                      # noqa: BLE001
                    log.exception("processing %s", path)

    async def spool_loop(self) -> None:
        """Hook events matter most when they are fresh (a permission prompt is waiting), so watch the spool."""
        self.spool.mkdir(parents=True, exist_ok=True)
        async for _ in awatch(str(self.spool), step=100, recursive=False):
            try:
                self.drain_spool()
            except Exception:                          # noqa: BLE001
                log.exception("spool drain")

    async def liveness_loop(self) -> None:
        beat = time.time()
        while True:
            try:
                if time.time() - beat >= 60:          # heartbeat: an unchanged snapshot still refreshes last_seen
                    beat, self._last_liveness = time.time(), None
                self.poll_liveness()
                self.drain_spool()                     # backstop for a missed watch event
            except Exception:                          # noqa: BLE001
                log.exception("liveness poll")
            await asyncio.sleep(5)

    async def windows_loop(self) -> None:
        if not self.win_sessions_dirs():
            return
        while True:
            try:
                self.poll_windows(await asyncio.to_thread(self.read_windows_liveness))
            except Exception:                          # noqa: BLE001
                log.exception("windows poll")
            await asyncio.sleep(WIN_POLL_S)

    async def budget_loop(self) -> None:
        """The monthly budget, from the one host that has a ccwb token. A host without `bedrock-spend` runs no loop
        at all: the hub keeps whatever the host that has it last pushed."""
        cmd = find_budget_cmd(self.cfg.collector.budget_cmd)
        if not cmd:
            log.info("budget: off (budget_cmd %r not found)", self.cfg.collector.budget_cmd) if self.cfg.collector.budget_cmd else None
            return
        log.info("budget: polling %s", cmd)
        every = max(60, int(self.cfg.collector.budget_every or 0) or 900)
        while True:
            try:
                d = await asyncio.to_thread(read_budget, cmd, self.cfg.collector.budget_account)
                if d:
                    self._emit("budget", d)
            except Exception:                          # noqa: BLE001
                log.exception("budget poll")
            await asyncio.sleep(every)

    async def pool_loop(self) -> None:
        """This host's saint-pool switch, so a board can tell a session that was told "the pool is on" from one
        whose host has since toggled it. Off with ``pool_file = ""``; the health probe runs in a thread."""
        path = os.path.expanduser(self.cfg.collector.pool_file or "")
        if not path:
            return
        beat, sent = time.time(), None
        while True:
            try:
                if time.time() - beat >= POOL_HEARTBEAT_S:   # an unchanged switch still refreshes checked_at
                    beat, sent = time.time(), None
                d = await asyncio.to_thread(read_pool, path)
                if d and (sent is None or (d["state"], d["url"]) != sent):
                    sent = (d["state"], d["url"])
                    self._emit("pool", {**d, "host_id": self.host_id})
            except Exception:                              # noqa: BLE001
                log.exception("pool poll")
            await asyncio.sleep(POOL_POLL_S)

    async def _post_metrics(self, client: httpx.AsyncClient, d: dict[str, Any]) -> None:
        r = await client.post(self.urls["metrics"], json=d, headers=self.headers)
        r.raise_for_status()

    async def metrics_loop(self, sampler=None, post=None) -> None:
        """This host's CPU and GPUs, posted straight to the hub every ``metrics_every`` seconds, along with the agent
        API replies the indexer read since the last sample — so with ``metrics_every = 0`` the hub gets no call
        records at all, and no agent rows.

        Deliberately not through the outbox: a sample is worth seconds, so a hub that's down loses samples rather
        than collecting a backlog of stale ones — and one slow sample must never hold up a session event. The read
        runs in a thread (sysfs, nvidia-smi); a failure is warned once and dropped, the same way the budget poll's is.
        """
        every = float(self.cfg.collector.metrics_every or 0)
        if every <= 0:
            return
        read, send = sampler or self.sampler.sample, post or self._post_metrics
        async with httpx.AsyncClient(timeout=METRICS_TIMEOUT_S) as client:
            while True:
                try:
                    await send(client, await asyncio.to_thread(read, self.host_id))
                except asyncio.CancelledError:
                    raise
                except Exception as e:                 # noqa: BLE001 - an unreachable hub, a sensor that vanished
                    _metrics_once(f"{e.__class__.__name__}: {e}")
                await asyncio.sleep(every)

    async def sweep_loop(self) -> None:
        """Re-process everything every 10 min so sessions age into 'ended' without a file change."""
        while True:
            await asyncio.sleep(600)
            try:
                self.ix.scan_all()
            except Exception:                          # noqa: BLE001
                log.exception("sweep")

    async def run(self) -> None:
        t0 = time.time()
        self.poll_liveness()
        n = self.ix.scan_all()
        self.drain_spool()
        log.info("initial scan: %d transcripts in %.1fs, %d events queued, %d live", n, time.time() - t0,
                 self.state.pending_count(), len(self.ix.live_keys))
        if self.once:
            await self.push_loop(); return
        await asyncio.gather(self.push_loop(), self.watch_loop(), self.liveness_loop(), self.sweep_loop(),
                             self.spool_loop(), self.windows_loop(), self.inbox_loop(), self.budget_loop(),
                             self.pool_loop(), self.metrics_loop())


def main() -> None:
    ap = argparse.ArgumentParser(prog="ctx-collector")
    ap.add_argument("--once", action="store_true", help="scan, push, exit")
    ap.add_argument("--hub", help="override hub url")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    cfg = load()
    if a.hub:
        cfg.hub.url = a.hub
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)       # one INFO line per push otherwise
    asyncio.run(Collector(cfg, once=a.once).run())


if __name__ == "__main__":
    main()
