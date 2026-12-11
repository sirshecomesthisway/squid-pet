"""
Squid Pet Watcher — observes Claude Code / Codex activity and emits state.

State model:
  - idle         : nothing happening
  - thinking     : Claude Code / Codex transcript written recently (streaming)
  - working      : Claude Code / Codex has a live shell child, or a project
                   file was just written
  - celebrating  : Claude wrote the explicit task-complete marker
                   (scripts/squid_task_complete.py), Codex's own busy->idle
                   edge, or GitDetector saw a new commit on the checked-out
                   branch (sticky window)
  - grooving     : Claude Code's Stop hook fired and nothing resumed since
                   -- the lighter per-turn "still making progress" beat
  - sleeping     : no agent activity for > 5 min (NOT user presence --
                   see the sleeping branch in _compute_inner)
  - approval_needed : Claude Code's Notification hook (scripts/
                   claude_pet_hook.py) reports a session is waiting on you
  - concerned    : Claude Code's StopFailure hook or Codex's failed turn
                   record reports that the turn ended
                   on an API error (usage/rate limit, overload, auth,
                   billing, ...). Driven by that explicit hook signal,
                   never inferred from a stalled/silent turn -- see
                   claude_freshest_failure(), codex_freshest_failure(),
                   and _apply_failure_override().

  Pink-2026-08-27: the legacy agent (a third-party CLI coding agent
  this project originally watched) has been fully removed, including the
  approval-needed/flag-wave mechanism it drove (a PID-keyed flag
  directory plus a CPU-idle fallback). It was never actually
  installed/run on this machine, and the Claude-Code-native replacement
  (an official Notification hook) has been live and tested since
  2026-08-26. "grooving" now has a real
  Claude Code path (Stop hook, no resumed work yet -- see
  claude_grooving_now below) and other-detector paths (e.g. IDE).
  Pink-2026-09-16: "concerned" now has a real Claude Code path too --
  the StopFailure hook (turn ended on an API error) -- so it is no
  longer force_state-only. Codex uses a read-only SQLite adapter for
  explicit failed turns; validated with CLI/app-server 0.153.4. No
  transcript or free-text error fields are returned by the adapter.
  Still settable via the ~/.squid-pet/force_state debug override too.

State is written to ~/.squid-pet/state.json every 1s, frontend polls it.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import sqlite3
import stat as stat_module
import subprocess
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

import psutil

log = logging.getLogger(__name__)

# ────────────────────────────────────────────────────────────────────────
# Configuration
# ────────────────────────────────────────────────────────────────────────
STATE_DIR = Path.home() / ".squid-pet"
STATE_FILE = STATE_DIR / "state.json"

# Canonical set of states the backend can emit (see the module docstring for
# what each means). Single source of truth on the Python side: the frontend
# (frontend/index.html's spriteUrl) must resolve every one of these to a real
# sprite, and tests/test_frontend_state_contract.py pins that the two sides
# agree and that each state's PNG actually exists.
STATES: frozenset[str] = frozenset({
    "idle", "thinking", "working", "celebrating",
    "grooving", "sleeping", "approval_needed", "concerned",
})

POLL_INTERVAL_SEC = 1.0
IDLE_THRESHOLD_SEC = 315           # 5m15s with no agent activity → sleeping
# 315, not 300, on purpose: the frontend stages drowsy at 300s (a slump
# animation) and only advances that stage while the BACKEND still says
# idle. At 300 the backend would report sleeping first and the slump
# would be unreachable. 15s of dozing, then out -- Pink-2026-09-04.
# tests/test_window_constants_agree.py pins both halves.
# Names of CLI tools that can indicate active tool use. Shared by both agents.
# Runtime hosts/wrappers also match, but known persistent agent support and
# Squid's own processes are filtered by _is_support_command below.
# post-e2e-polish 2026-06-27 Fix 8: widened from a narrow CLI whitelist
# (which missed bash/python/node etc.) to ALSO include the bash/sh wrapper
# and common language interpreters used in agentic tool calls. Without
# this, `python -m my_tool` or `npm test` running under the agent looks
# like nothing is happening and Squid drops to "thinking" mid-tool.
SHELL_CHILD_NAMES = (
    # search/file CLIs
    "rg", "grep", "find", "sed", "awk", "diff", "jq", "fd", "ag",
    "ripgrep", "ls", "cat", "tail", "head", "sort", "uniq", "wc",
    # net/git/cloud tooling
    "git", "gh", "curl", "wget", "ssh", "scp", "rsync", "kubectl",
    "gcloud", "aws", "az", "docker", "helm", "terraform",
    # build tooling
    "make", "cmake", "pytest", "uv", "pip", "cargo", "go", "mvn", "gradle",
    # language interpreters (most agentic tool calls run these)
    "python", "python3", "node", "npm", "npx", "ruby", "deno", "bun",
    # the shell wrapper itself -- if bash is alive under the agent, a tool is running
    "bash", "sh", "zsh", "fish",
    # misc
    "sleep", "tee", "xargs", "env",
)

# Pink-2026-08-27k: subset of SHELL_CHILD_NAMES that are wrapper shells,
# not the meaningful command -- Claude Code's actual Bash-tool invocation
# is `zsh -c 'source <shell-snapshot> ... && eval "<real command>" ...'`,
# so the FIRST shell-child match found is almost always this wrapper
# itself, whose cmdline is a huge, useless snapshot-sourcing preamble
# (confirmed live). has_active_shell_children() still counts these
# (a wrapper being alive IS evidence a tool is running underneath), but
# latest_shell_child_cmdline() below skips them and keeps walking for an
# actual reportable command instead of returning "running zsh".
SHELL_WRAPPER_NAMES = frozenset({"bash", "sh", "zsh", "fish"})


# ────────────────────────────────────────────────────────────────────────
# State dataclass
# ────────────────────────────────────────────────────────────────────────
@dataclass
class PetState:
    state: str = "idle"
    sub_state: str = ""          # optional flavor text
    idle_seconds: float = 0.0          # macOS HID idle (kbd/mouse system-wide)
    # Seconds since the state machine last left an "active" state.
    # Load-bearing: written to state.json and read by the frontend's
    # drowsy-entry logic every tick, so producers and consumers must be
    # renamed together. Carried a legacy-agent prefix until 2026-09-04.
    agent_idle_seconds: float = 0.0
    claude_code_running: bool = False
    codex_running: bool = False
    timestamp: float = 0.0
    work_seconds: float = 0.0  # accumulated agent-work wall-clock seconds
    message: str = ""             # short caption shown under the pet
    concern_reason: str = ""      # short headline of why concerned (for tooltip)
    concern_severity: str = ""    # "transient" (network) or "hard" (code crash)
    # Short bubble text naming the failing agent and category, e.g.
    # "Claude: usage limit hit". Empty when not concerned. concern_reason
    # (the longer, agent-neutral tooltip headline) is unchanged.
    concern_bubble: str = ""
    # Fix C (2026-06-28): short human-readable explanation of WHY this
    # state fired this tick. Surfaced in `squid why` + optionally used
    # as the bubble.
    state_reason: str = ""
    focus_target: dict | None = None  # provenance of this snapshot, never a guessed workspace
    # 2026-10-12: session_id -> the surface that Claude Code session runs on
    # ("cli", "local-agent" = desktop app Code tab, "sdk-cli" = `claude -p`,
    # or "unknown"), from the hook-written claude_session_surface/ dir. Lets
    # state.json and `squid why` say WHERE a session is, and focus.py raise the
    # desktop app for a desktop session. Diagnostic for the frontend (unread).
    claude_surfaces: dict[str, str] = field(default_factory=dict)


# ────────────────────────────────────────────────────────────────────────
# macOS idle time
# ────────────────────────────────────────────────────────────────────────
# CPU fix 6 (2026-09-03): this used to fork `ioreg -c IOHIDSystem` every
# second and scan 96KB of text for one number. Measured inside the real
# daemon, that fork cost 134ms of CPU per tick -- half of Squid's entire
# tick, and four times what a small test harness suggested, because the
# process being forked carries Cocoa, WebKit and 11 threads.
#
# CoreGraphics already tracks the same number and hands it over for
# 0.0014ms. Checked side by side against ioreg: the two agree to within
# the time ioreg itself takes to run, against a 5-minute threshold.
# ioreg stays as the fallback for a machine without the bindings.
_QUARTZ_IDLE_FN: Callable[[], float] | Literal[False] | None = None  # resolved on first use; False once known missing


def _quartz_idle_seconds() -> float | None:
    """Seconds since the last system-wide keyboard/mouse event, straight
    from CoreGraphics. None when unavailable, so the caller can fall
    back rather than guess."""
    global _QUARTZ_IDLE_FN
    if _QUARTZ_IDLE_FN is None:
        try:
            from Quartz import (
                CGEventSourceSecondsSinceLastEventType,
                kCGAnyInputEventType,
                kCGEventSourceStateHIDSystemState,
            )
        except Exception:
            # Remembered, so a machine without pyobjc-framework-Quartz
            # does not pay an ImportError once a second forever.
            _QUARTZ_IDLE_FN = False
        else:
            _QUARTZ_IDLE_FN = lambda: CGEventSourceSecondsSinceLastEventType(
                kCGEventSourceStateHIDSystemState, kCGAnyInputEventType
            )
    if _QUARTZ_IDLE_FN is False:
        return None
    try:
        return float(_QUARTZ_IDLE_FN())
    except Exception:
        return None


def _ioreg_idle_seconds() -> float:
    """Fallback: system idle time in seconds via ioreg."""
    try:
        result = subprocess.run(
            ["ioreg", "-c", "IOHIDSystem"],
            capture_output=True, text=True, timeout=2
        )
        for line in result.stdout.splitlines():
            if "HIDIdleTime" in line:
                # value is in nanoseconds
                ns = int(line.split("=")[-1].strip())
                return ns / 1_000_000_000.0
    except Exception:
        pass
    return 0.0


def macos_idle_seconds() -> float:
    """Return system idle time in seconds.

    0.0 on total failure -- best-effort by design: a failed read must
    read as "the user is right here", never put her to sleep.
    """
    secs = _quartz_idle_seconds()
    if secs is not None:
        return secs
    return _ioreg_idle_seconds()


# CPU fix 3 (2026-09-03): per-pid cmdline cache.
#
# _find_processes_by_argv0_basename has to read cmdline() for EVERY
# process to find the two or three agent binaries (Process.name() lies
# about `claude` -- see the docstring below), which measured ~35ms
# across 520 processes, paid once per agent per 1Hz tick.
#
# A process's argv is fixed once it has exec'd, so last tick's answer is
# still correct -- provided it is still the same process. Identity is
# (pid, create_time); create_time costs nothing here because psutil
# already fetched it when it built the Process object (measured: an
# iteration reading create_time on all 520 runs in 7ms, the same as a
# bare iteration; reading cmdline on all 520 takes 42ms).
#
# Denials are cached too: 202 of 520 processes refuse cmdline access at
# ~6ms a pass, and a refusal is as fixed as the argv for a given
# process instance.
_CMDLINE_CACHE: dict[int, tuple[float, list[str] | None]] = {}

# A child between fork() and exec() still carries its PARENT's argv, and
# exec() does not change create_time -- so caching that snapshot would
# leave Squid permanently blind to, say, a `claude` that we happened to
# glimpse while it was still `zsh`. Processes younger than this are read
# fresh every tick instead; only 3 of 520 are ever that young.
_CMDLINE_SETTLE_SEC = 5.0


def _cmdline_cached(p, now: float) -> list[str] | None:
    """cmdline for ``p``, reusing the previous answer when it is provably
    the same, settled process. None when unavailable (dead, denied,
    kernel thread) -- callers already treat missing and empty alike.
    """
    try:
        created = p.create_time()
    except Exception:
        # Identity unprovable (exotic psutil failure, or a test double
        # without create_time) -> read fresh, cache nothing.
        created = None
    if created is not None:
        hit = _CMDLINE_CACHE.get(p.pid)
        if hit is not None and hit[0] == created:
            return hit[1]
    try:
        cmdline = p.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied, SystemError):
        cmdline = None
    if created is not None and (now - created) >= _CMDLINE_SETTLE_SEC:
        _CMDLINE_CACHE[p.pid] = (created, cmdline)
    return cmdline


def iter_processes():
    """psutil.process_iter(), guarded so a C-layer failure costs the rest
    of ONE scan instead of the whole tick.

    Seen live at startup: psutil raises

        SystemError: <built-in function proc_cmdline> returned a result
        with an exception set

    out of macOS's KERN_PROCARGS2 path -- and it comes out of the
    GENERATOR, so it lands outside the per-process try/except that every
    scan loop already has. It escaped compute(), and the watcher
    thread's blanket handler dropped the whole tick: no state computed,
    no state.json written, Squid frozen for that second.

    A generator cannot be resumed once an exception has left its frame,
    so this ends the scan early and the next tick starts over. Fetching
    is separated from yielding on purpose: with `yield next(it)` inside
    the try, an exception raised by the CALLER while we are suspended at
    the yield would be thrown back into this frame and swallowed here.
    """
    it = psutil.process_iter()
    while True:
        try:
            proc = next(it)
        except StopIteration:
            return
        except Exception:
            return
        yield proc


def _find_processes_by_argv0_basename(names: frozenset[str]) -> list[psutil.Process]:
    """Return processes whose cmdline()[0] basename is in ``names``.

    Shared by find_claude_code_processes and find_codex_processes.
    NOTE: psutil's Process.name() is NOT reliable for these binaries on
    macOS -- empirically verified (2026-08-14) that it returns the
    versioned install path's basename for the `claude` CLI (e.g.
    "2.1.227", from ~/.local/share/claude/versions/2.1.227), not
    "claude" itself. `ps aux`'s `comm` column resolves this differently
    and shows the real name, which is what led to the wrong assumption
    during initial development that a name-match would work.
    `cmdline()[0]` is reliable, so matching goes through it instead --
    cmdline is fetched per-process (not via process_iter's bulk prefetch)
    because psutil can raise an uncaught SystemError from KERN_PROCARGS2
    during that bulk prefetch on macOS; the per-process try/except in
    _cmdline_cached isolates the failure to one process instead of the
    whole scan.
    """
    matches = []
    now = time.time()
    live = set()
    # No attrs: psutil's prefetch runs as_dict()+oneshot() per process
    # (7.76ms across 520 here) to hand back `pid`, which is a plain
    # attribute on the object anyway. A bare iteration is 0.995ms.
    for p in iter_processes():
        live.add(p.pid)
        cmdline = _cmdline_cached(p, now)
        if not cmdline:
            continue
        exe = cmdline[0].rsplit("/", 1)[-1]
        if exe in names:
            matches.append(p)
    # Drop processes that have exited, so the cache tracks the process
    # table rather than growing for the life of the daemon.
    for pid in [pid for pid in _CMDLINE_CACHE if pid not in live]:
        del _CMDLINE_CACHE[pid]
    return matches


def find_claude_code_processes() -> list[psutil.Process]:
    """Return all running Claude Code CLI processes (the `claude` binary)."""
    return _find_processes_by_argv0_basename(frozenset({"claude"}))


CODEX_HEADLESS_SUBCOMMANDS = frozenset({
    "app-server", "exec", "exec-server", "mcp", "mcp-server",
})


def find_codex_processes() -> list[psutil.Process]:
    """Return all running *interactive* Codex CLI processes.

    Codex's npm distribution ships a JS shim (bin/codex.js under node)
    that resolves and spawns the platform-native Rust binary as a child
    process; the shim itself doesn't implement any business logic. We
    match the native binary's own argv[0] (codex-rs produces both a
    `codex` CLI binary and a `codex-tui` TUI binary), not the node
    wrapper -- consistent with how find_claude_code_processes matches
    the real binary rather than a name-unreliable proxy.

    Excludes headless/server-mode invocations: `codex app-server`
    (JSON-RPC/stdio server for other programs to drive Codex
    programmatically -- used by IDE extensions and remote/automation
    tooling) and `codex exec`/`exec-server`/`mcp`/`mcp-server` (one-shot
    or embedded automation, no human watching a terminal). Empirically
    motivated (2026-08-15): a third-party tool on the
    dev machine runs a vendored `codex app-server --listen stdio://` as
    a background component, which would otherwise make Squid look
    "aware" of Codex activity that has nothing to do with the user
    typing into Codex CLI themselves.
    """
    matches = _find_processes_by_argv0_basename(frozenset({"codex", "codex-tui"}))
    interactive = []
    now = time.time()
    for p in matches:
        cmdline = _cmdline_cached(p, now)
        if not cmdline:
            continue
        if len(cmdline) > 1 and cmdline[1] in CODEX_HEADLESS_SUBCOMMANDS:
            continue
        interactive.append(p)
    return interactive


# Pink-2026-08-27: bundle IDs for the terminal-notifier -activate flag,
# so a clicked approval-needed notification brings the actual app hosting
# Claude Code to the front instead of a generic/unhelpful target (see
# find_terminal_app_bundle_for_claude_code's docstring for why this
# exists: plain `osascript -e 'display notification'` has no click-
# action support at all -- clicking "Show" just foregrounds whatever
# process ran the script, which macOS attributes to Script Editor,
# opening an empty window).
_TERMINAL_APP_BUNDLE_IDS = {
    "Terminal": "com.apple.Terminal",
    "iTerm2": "com.googlecode.iterm2",
    "iTerm": "com.googlecode.iterm2",
    "WezTerm": "com.github.wez.wezterm",
    "Alacritty": "org.alacritty",
    "kitty": "net.kovidgoyal.kitty",
    "Warp": "dev.warp.Warp-Stable",
    "Code": "com.microsoft.VSCode",
    "Code Helper": "com.microsoft.VSCode",
    # Cursor (VS Code fork). Like VS Code it has no AppleScript-addressable
    # terminal tab, so focus.py can only app-activate it ("app-only") -- but
    # that still brings the work window forward, which returning None did not.
    "Cursor": "com.todesktop.230313mzl4w4u92",
    "Cursor Helper": "com.todesktop.230313mzl4w4u92",
}


def _bundle_id_from_exe_path(exe: str | None) -> str | None:
    """CFBundleIdentifier of the OUTERMOST ``.app`` enclosing ``exe``, or
    None if ``exe`` is not inside an app bundle (a bare CLI, a shell) or the
    Info.plist can't be read.

    A helper process's executable lives in a nested ``*.app`` under the real
    app (e.g. ``Cursor.app/Contents/Frameworks/Cursor Helper.app/...``), so
    the FIRST ``.app`` scanning left-to-right is the outer, user-facing app
    -- which is what "activate the app hosting Claude" wants.
    """
    if not exe:
        return None
    acc: list[str] = []
    app_path: str | None = None
    for part in exe.split("/"):
        acc.append(part)
        if part.endswith(".app"):
            app_path = "/".join(acc)
            break
    if not app_path:
        return None
    import plistlib
    try:
        with open(os.path.join(app_path, "Contents", "Info.plist"), "rb") as f:
            data = plistlib.load(f)
    except Exception:
        return None
    bid = data.get("CFBundleIdentifier")
    return bid if isinstance(bid, str) and bid else None


def find_terminal_app_bundle_for_claude_code() -> str | None:
    """Walk the parent-process chain of any running `claude` process to
    find which terminal emulator (or IDE-integrated terminal) is hosting
    it, so a notification click / "take me there" can activate THAT app --
    wherever Claude is running (Terminal, iTerm, Cursor, VS Code, JetBrains,
    Zed, ...).

    Two-tier per ancestor: a name in _TERMINAL_APP_BUNDLE_IDS is a fast,
    exact answer (and the only way to recognize Terminal.app for its exact-
    tab focus path); otherwise the ancestor's real CFBundleIdentifier is
    read from its enclosing .app, so ANY host app is focusable without a
    hardcoded entry and without ever guessing a bundle id. The shell/login
    ancestors have no .app and resolve to None; the first ancestor that
    does resolve is the hosting app.

    Best-effort and coarse: if multiple Claude Code sessions are running in
    different apps, this returns whichever is found first -- the hook
    payload carries no PID to disambiguate. Returns None if no claude
    process is found or its ancestry hits no app within a few hops.

    When the caller knows WHICH session it means (a session-id-keyed flag
    dir named it), focus._focus_claude_state resolves that session's process
    (claude_session_proc) once and derives both its tab and its app from it
    via _terminal_app_bundle_for_proc, which is what makes "take me there"
    land in the right app when sessions run in different hosts.
    """
    for proc in find_claude_code_processes():
        bundle = _terminal_app_bundle_for_proc(proc)
        if bundle:
            return bundle
    return None


def _terminal_app_bundle_for_proc(proc: "psutil.Process | None") -> str | None:
    """Walk one process's parent chain to the terminal/IDE app hosting it.

    The per-process half of find_terminal_app_bundle_for_claude_code, split
    out so a specific session's process can be resolved to its own host app
    rather than whichever claude process happens to be found first.
    """
    if proc is None:
        return None
    try:
        cur = proc
        depth = 0
        while cur is not None and depth < 10:
            name = cur.name()
            if name in _TERMINAL_APP_BUNDLE_IDS:
                return _TERMINAL_APP_BUNDLE_IDS[name]
            try:
                exe = cur.exe()
            except Exception:
                exe = None
            bid = _bundle_id_from_exe_path(exe)
            # 2026-10-12: the desktop app's Code tab runs its own bundled CLI,
            # itself packaged as a claude.app. That is the claude process, not
            # a window host -- keep walking to the desktop app that spawned it.
            if bid and bid != CLAUDE_DESKTOP_CLI_BUNDLE_ID:
                return bid
            cur = cur.parent()
            depth += 1
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None
    return None


def aggregate_cpu(procs: list[psutil.Process]) -> float:
    """Sum CPU% across given processes (single sample, non-blocking)."""
    total = 0.0
    for p in procs:
        try:
            # cpu_percent(None) returns since-last-call; first call returns 0.
            total += p.cpu_percent(interval=None)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return total


# ────────────────────────────────────────────────────────────────────────
# Claude Code direct-signal approval detection (Notification hook)
# ────────────────────────────────────────────────────────────────────────
# Pink-2026-08-27: this used to run alongside a parallel mechanism for the
# legacy agent (a PID-keyed flag directory with a CPU-heuristic fallback)
# -- fully removed. That agent was never actually installed/run on this
# machine, and this Claude-Code-native signal (fed by an official hook,
# not a monkeypatch) has been live and tested since 2026-08-26.
# fed by an official Claude Code hook (scripts/claude_pet_hook.py, wired
# into ~/.claude/settings.json under hooks.Notification/UserPromptSubmit/
# SessionEnd) instead of a private sitecustomize.py patch. Key difference:
# hook payloads carry a session_id, never a PID, so liveness can't be
# checked via psutil.pid_exists() -- cleanup instead relies on the hook
# itself deleting the flag on UserPromptSubmit/SessionEnd, with a
# time-based staleness prune here as a belt-and-braces fallback for a
# session that dies without firing either (e.g. a force-killed terminal).
#
# No engagement gate is needed here: a Notification event only ever
# fires mid- or post-turn, never for a freshly-opened session that has
# never done anything, so there's no "fresh session, never engaged"
# false-positive class to filter out.
CLAUDE_AWAITING_INPUT_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_awaiting_input"
)
CLAUDE_AWAITING_INPUT_STALE_SEC = 7200.0  # 2h -- crashed-session disk cleanup only
_CLAUDE_SESSION_SNOOZE_SEC = 120.0  # once seen & deferred this long, quiet down until it re-arms
# Pink-2026-08-31: minimum flag age before self-heal (below) may reap it.
# Real bug caught live during a demo: a flag written THIS tick (e.g. from
# a permission_prompt Notification) could be self-healed away on the SAME
# tick if the underlying cascade state already read working/thinking --
# e.g. Claude Code still visibly streaming/active right as the prompt is
# raised. Result: approval_needed never fired even once, not even for a
# single tick -- the "your turn" wave and OS notification silently never
# happened for a genuinely-pending, freshly-raised prompt. Self-heal's
# actual job is clearing a flag that's been stuck while Pink is ACTIVELY
# WATCHING ongoing work resume -- not reaping something raised a moment
# ago -- so it must not act until a flag has survived a few real poll
# ticks (POLL_INTERVAL_SEC == 1.0) untouched.
SELF_HEAL_MIN_FLAG_AGE_SEC = 3.0
# 2026-09-30: self-heal's evidence (claude_newest_tool_shell_start, a full
# process-table read on macOS) is re-read at most this often while a flag
# stays pending -- which, now that background work no longer heals it, can be
# the whole time a prompt waits for an answer. Worst case a heal lands this
# much later; an approved short command's own PostToolUse clears it first.
SELF_HEAL_EVIDENCE_REFRESH_SEC = 3.0
# 2026-09-30 round 2: a helper (subagent) whose transcript was written since
# (flag mtime - this) may own the new Bash call self-heal would cite, so the
# flag is kept. A helper writes its tool_use entry BEFORE that Bash starts;
# the gap is PreToolUse hooks plus auto mode's classifier (measured 1.37 s
# live, Claude Code 2.1.284) -- this bounds it generously. A helper's own
# permission wait is unbounded, but that prompt lands as an `agent:<id>`
# owner line, so the single-owner guard keeps the flag, not this window.
SELF_HEAL_HELPER_QUIET_SEC = 60.0
_CLAUDE_SESSION_FLAG_FIRST_SEEN: dict[str, float] = {}
# Round 3 (review #3): the highest flag mtime seen per session. The hook's flag
# is an owner set -- a second prompt in a session that is already waving adds
# an owner line instead of making the file vanish and reappear, and it
# ADVANCES the mtime (a clear never does). filter_eligible_claude_sessions
# re-arms the snooze, and StateMachine the one-shot OS alert, on an advance.
_CLAUDE_SESSION_FLAG_MTIME: dict[str, float] = {}
# The hook's flock over the awaiting-input dir (scripts/claude_pet_hook.py
# _FLAG_LOCK_NAME). Self-heal takes it before deleting a flag.
_CLAUDE_AWAITING_LOCK_NAME = ".lock"


def _scan_session_flag_dir(
    dir_path: str, stale_sec: float, fresh_sec: float | None = None,
    *, lock_name: str | None = None, now: float | None = None,
) -> list[str]:
    """Shared scan/prune logic for the session-id-keyed flag directories
    (claude_awaiting_input/, claude_finished/): list entries, skip
    dotfiles, evict (delete) anything older than stale_sec as crash-safety
    disk cleanup, and -- when fresh_sec is given -- additionally exclude
    (without deleting) entries older than fresh_sec from the returned
    list, for signals whose "still counts" window is narrower than their
    crash-safety cleanup window (e.g. claude_finished's celebrate_hold_sec
    vs its much larger stale threshold).

    Returns sorted list (deterministic for tests). Missing dir or any OS
    error -> [] (signal is best-effort; never crash the tick) -- listdir's
    own FileNotFoundError is an OSError, so a missing dir needs no
    separate pre-check.

    lock_name (round 4): the writer's flock file in dir_path. When given, a
    stale entry is only deleted under that lock -- see
    _evict_stale_flag_under_lock. The lock is touched only when an entry is
    actually stale (rare), never on the ordinary per-tick path."""
    if now is None:
        now = time.time()
    live: list[str] = []
    try:
        names = os.listdir(dir_path)
    except OSError:
        return []
    for name in names:
        if name.startswith("."):
            continue
        path = os.path.join(dir_path, name)
        try:
            metadata = os.stat(path)
            if not stat_module.S_ISREG(metadata.st_mode):
                continue
            age = now - metadata.st_mtime
        except OSError:
            continue
        if age < 0:
            continue
        if age > stale_sec:
            if lock_name is None:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                continue
            kept_age = _evict_stale_flag_under_lock(
                path, os.path.join(dir_path, lock_name), stale_sec)
            if kept_age is None:
                continue
            age = kept_age
        if fresh_sec is not None and age > fresh_sec:
            continue
        live.append(name)
    return sorted(live)


def _evict_stale_flag_under_lock(
    path: str, lock_path: str, stale_sec: float,
) -> float | None:
    """Round 4 (Codex #5): delete a stale awaiting-input flag only under the
    hook's own flock, re-checking once it is held -- the hook re-raises a flag
    with a locked read-modify-write, and an unlocked unlink here could delete
    a wave it had just re-raised. Mirrors _self_heal_unlink_single_owner_flag:
    the lock is tried NON-blocking, and if a hook holds it this tick skips
    the entry (not deleted, not reported; the next tick retries) rather than
    stall the 1 Hz loop.

    Under the lock the entry is kept if its mtime is fresh again OR any owner
    line carries an add time within stale_sec (the hook stamps the mtime from
    its newest owner, so this is belt and braces). Returns the kept entry's
    age (so the caller reports it), or None if it was deleted / skipped."""
    try:
        with open(lock_path, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return None
            try:
                now = time.time()
                age = now - os.stat(path).st_mtime
                if age <= stale_sec:
                    return age
                with open(path, errors="replace") as f:
                    owner_lines = f.read().splitlines()[1:]
                for line in owner_lines:
                    parts = line.split()
                    try:
                        added = float(parts[1]) if len(parts) == 2 else None
                    except ValueError:
                        added = None
                    if added is not None and now - added <= stale_sec:
                        return max(0.0, now - added)
                os.unlink(path)
                return None
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        return None


# Round 4: scripts/claude_pet_hook.py's PermissionRequest attribution hints
# (PENDING_DIR there). NOT waves -- nothing here is ever reported; this module
# only sweeps it. A hint is useful for 10s (the hook's TTL); a file untouched
# for 5 minutes belongs to a session that crashed or ended without SessionEnd.
CLAUDE_PERMISSION_PENDING_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_permission_pending"
)
CLAUDE_PERMISSION_PENDING_STALE_SEC = 300.0
# The sweep piggybacks on the 1 Hz awaiting-input scan, but at most this
# often -- a second listdir every tick would be pure overhead for a dir that
# is almost always empty.
_CLAUDE_PENDING_SWEEP_INTERVAL_SEC = 60.0
_CLAUDE_PENDING_LAST_SWEEP = 0.0


def sweep_claude_permission_pending(now: float | None = None) -> int | None:
    """Delete every entry in CLAUDE_PERMISSION_PENDING_DIR -- dotfile tmps
    included, so a hook killed mid-write leaks nothing either -- untouched
    for CLAUDE_PERMISSION_PENDING_STALE_SEC. Runs under the hook's flock
    (the awaiting-input dir's lock, which guards the pending store too),
    tried non-blocking: if a hook holds it, sweep nothing this pass. Returns
    how many were removed (0 also when there is no dir or nothing in it),
    or None when the pass did NOT run -- the lock was busy or could not be
    opened -- so the caller retries on its next tick instead of waiting out
    a full throttle interval. Best-effort: never raises."""
    if now is None:
        now = time.time()
    try:
        names = os.listdir(CLAUDE_PERMISSION_PENDING_DIR)
    except OSError:
        return 0
    if not names:
        return 0
    removed = 0
    ran = False
    lock_path = os.path.join(CLAUDE_AWAITING_INPUT_DIR, _CLAUDE_AWAITING_LOCK_NAME)
    try:
        with open(lock_path, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return None
            try:
                for name in names:
                    path = os.path.join(CLAUDE_PERMISSION_PENDING_DIR, name)
                    try:
                        if now - os.stat(path).st_mtime > CLAUDE_PERMISSION_PENDING_STALE_SEC:
                            os.unlink(path)
                            removed += 1
                    except OSError:
                        continue
                ran = True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        pass
    # Not ran = the lock file could not be opened, or flock was busy.
    return removed if ran else None


def _maybe_sweep_claude_permission_pending(now: float | None = None) -> None:
    """Round 5 (Codex round 4 P3): the throttle is stamped only after a pass
    that actually RAN. Stamping before the lock attempt let a pass skipped
    for a busy lock defer the next try a full interval, so sustained
    contention could push cleanup past the ~5x margin under the 300s stale
    bound. A skipped pass is retried on the next 1 Hz tick -- a listdir plus
    a non-blocking flock, only while the dir holds files and the lock is
    busy, so no per-tick cost in the common (empty or uncontended) case."""
    global _CLAUDE_PENDING_LAST_SWEEP
    if now is None:
        now = time.time()
    if now - _CLAUDE_PENDING_LAST_SWEEP < _CLAUDE_PENDING_SWEEP_INTERVAL_SEC:
        return
    if sweep_claude_permission_pending(now) is not None:
        _CLAUDE_PENDING_LAST_SWEEP = now


def claude_sessions_awaiting_input() -> list[str]:
    """Return session_ids of Claude Code sessions currently awaiting input.

    scripts/claude_pet_hook.py writes `<dir>/<session_id>` on a
    Notification event (permission_prompt) and removes it
    on UserPromptSubmit/SessionEnd. Entries older than
    CLAUDE_AWAITING_INPUT_STALE_SEC are evicted here as a safety net for a
    session that died without either firing (crash, force-kill) -- under the
    hook's lock (round 4). Also drives the throttled pending-hint sweep.
    """
    _maybe_sweep_claude_permission_pending()
    return _scan_session_flag_dir(
        CLAUDE_AWAITING_INPUT_DIR, CLAUDE_AWAITING_INPUT_STALE_SEC,
        lock_name=_CLAUDE_AWAITING_LOCK_NAME)


CODEX_AWAITING_INPUT_DIR = os.path.expanduser("~/.squid-pet/codex_awaiting_input")
_CODEX_SESSION_FLAG_FIRST_SEEN: dict[str, float] = {}
_DIRECT_SIGNAL_VERSIONS: dict[tuple[str, str], tuple[int, int]] = {}


def codex_requests_awaiting_input() -> list[str]:
    """Opaque per-request markers from Codex's advisory lifecycle hooks."""
    from pathlib import Path

    from .codex_approvals import filter_resolved_requests
    names = _scan_session_flag_dir(
        CODEX_AWAITING_INPUT_DIR, CLAUDE_AWAITING_INPUT_STALE_SEC)
    return filter_resolved_requests(Path(CODEX_AWAITING_INPUT_DIR), names)


def filter_eligible_codex_requests(request_ids: list[str]) -> list[str]:
    return _filter_eligible_direct_signals(
        request_ids, _CODEX_SESSION_FLAG_FIRST_SEEN, CODEX_AWAITING_INPUT_DIR)


# ── "just finished" flag (Pink-2026-08-27f: real Stop-hook signal) ─────
# Replaces the old busy->idle heuristic edge (ClaudeCodeDetector watching
# shell/file/transcript-mtime activity drop) as the celebrate trigger for
# Claude Code. That heuristic fired on any >20s gap with no tool call --
# a normal reasoning stretch mid-task, not a real completion -- confirmed
# live as a false "finished with claude!" bubble while still working.
# scripts/claude_pet_hook.py writes <dir>/<session_id> on the official
# Stop hook (fires exactly when Claude finishes responding and hands
# control back). Unlike claude_awaiting_input, nothing ever explicitly
# REMOVES this flag -- there's no natural "un-finished" event to hang a
# removal on -- so freshness is entirely age-based: an entry only counts
# as "just finished, worth celebrating now" within CLAUDE_FINISHED_FRESH_SEC
# of being written. Older entries are simply excluded from the live list
# (not deleted) until they cross CLAUDE_AWAITING_INPUT-style
# CLAUDE_FINISHED_STALE_SEC, at which point they're pruned as disk
# cleanup, same crash-safety pattern as the awaiting-input dir.
CLAUDE_FINISHED_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_finished"
)
CLAUDE_FINISHED_STALE_SEC = 7200.0  # 2h -- crashed-session disk cleanup only
CLAUDE_FINISHED_FRESH_SEC_DEFAULT = 20.0  # shared default with celebrate_hold_sec config


def claude_sessions_just_finished() -> list[str]:
    """Return session_ids of Claude Code sessions whose Stop hook fired
    within the last celebrate_hold_sec seconds (hot-reloadable config,
    same knob that controls how long the celebrating sprite-state holds
    visually -- see StateMachine._compute_inner's CELEBRATING branch).
    """
    try:
        from . import config as _cfg
        fresh_sec = float(_cfg.get("celebrate_hold_sec", CLAUDE_FINISHED_FRESH_SEC_DEFAULT))
    except Exception:
        fresh_sec = CLAUDE_FINISHED_FRESH_SEC_DEFAULT
    return _scan_session_flag_dir(CLAUDE_FINISHED_DIR, CLAUDE_FINISHED_STALE_SEC, fresh_sec)


def claude_finished_freshest_age(now: float | None = None) -> float | None:
    """Seconds since the most recently written Stop-hook flag among
    currently-fresh sessions (see claude_sessions_just_finished), or None
    if none are fresh right now.

    Pink-2026-08-30: lets StateMachine._compute_inner tell "just stopped"
    (age near 0) apart from "stopped a while ago and nothing since" (age
    approaching celebrate_hold_sec) -- the age is what distinguishes the
    GROOVING beat from the CELEBRATING beat, since Stop itself fires
    identically for both a mid-task turn and the final one.
    """
    if now is None:
        now = time.time()
    session_ids = claude_sessions_just_finished()
    if not session_ids:
        return None
    ages = []
    for sid in session_ids:
        path = os.path.join(CLAUDE_FINISHED_DIR, sid)
        try:
            ages.append(now - os.stat(path).st_mtime)
        except OSError:
            continue
    return min(ages) if ages else None


# ── "recapping" flag (Pink-2026-08-30) ──────────────────────────────────
# scripts/claude_pet_hook.py writes <dir>/<session_id> on the official
# PreCompact hook (fires right before Claude Code summarizes/compacts its
# context, whether from /compact or an automatic low-context trigger) and
# removes it on PostCompact. Pink noticed Squid flashing to a generic,
# unexplained "thinking" during a compaction and asked for it called out
# explicitly -- unlike the busy signals above, a compaction is pure
# summarization (no tool calls, no file writes), so it needs its own
# signal rather than piggybacking on shell/file/transcript activity.
CLAUDE_RECAPPING_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_recapping"
)
CLAUDE_RECAPPING_STALE_SEC = 7200.0  # 2h -- crash-safety disk cleanup only
# PostCompact should clear this within seconds under normal operation;
# this is only a ceiling in case it never fires (older Claude Code build,
# hook failure) so a stuck flag can't wave "recapping" forever.
CLAUDE_RECAPPING_FRESH_SEC = 120.0


def claude_sessions_recapping() -> list[str]:
    """Return session_ids of Claude Code sessions currently compacting
    (recapping) their context. See the module comment above this
    function for the PreCompact/PostCompact protocol.
    """
    return _scan_session_flag_dir(
        CLAUDE_RECAPPING_DIR, CLAUDE_RECAPPING_STALE_SEC, CLAUDE_RECAPPING_FRESH_SEC
    )


# ── "turn failed" flag → concerned (Pink-2026-09-16) ────────────────────
# Claude Code fires the StopFailure hook (NOT Stop) when a turn ends because
# of an API error, carrying a machine-readable error_type (rate_limit,
# overloaded, authentication_failed, billing_error, ...). scripts/
# claude_pet_hook.py writes <dir>/<session_id> holding just that error_type
# CATEGORY. This is the ONLY inference-free signal that Squid is BLOCKED by
# an error rather than merely quiet -- Pink explicitly rejected inferring
# "concerned" from a stalled/silent turn, since a false worried face is
# worse than none. Cleared by the hook on UserPromptSubmit (retry) or
# SessionEnd; the fresh window below bounds how long a failure shows even if
# neither fires. Unlike the awaiting/finished dirs' mtime-only readers, this
# one reads the flag's CONTENT -- but that content is a bounded error
# CATEGORY, never message text, so it holds the same privacy line.
CLAUDE_FAILED_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_failed"
)
CLAUDE_FAILED_STALE_SEC = 7200.0  # 2h -- crashed-session disk cleanup only
# How long a StopFailure keeps her concerned when nothing clears it sooner.
# Long enough that a real usage-limit block stays visible while Pink is away,
# short enough that a flag orphaned by a missed clear-event can't sulk
# forever (the 2h stale sweep is only disk cleanup, far too long for a mood).
CLAUDE_FAILED_FRESH_SEC = 300.0

# error_type category -> (human reason headline, severity). "transient" marks
# a self-resolving network/server condition (the frontend tooltip tints these
# differently); "hard" marks anything that needs Pink to actually do
# something -- sign in, fix billing, wait out a quota. Values are Claude
# Code's StopFailure error_type set (see its hooks reference); an
# unrecognized value falls back to the generic "hard" entry so a newly-added
# error type still surfaces rather than silently vanishing.
_CONCERN_BY_ERROR_TYPE: dict[str, tuple[str, str]] = {
    "rate_limit": ("Usage limit reached", "transient"),
    "overloaded": ("Claude's servers are overloaded", "transient"),
    "server_error": ("Claude's servers hit an error", "transient"),
    "authentication_failed": ("Sign-in expired — re-authenticate", "hard"),
    "oauth_org_not_allowed": ("Your org isn't allowed here", "hard"),
    "account_on_hold": ("Account is on hold", "hard"),
    "billing_error": ("Billing needs attention", "hard"),
    "invalid_request": ("The request was rejected", "hard"),
    "model_not_found": ("That model isn't available", "hard"),
    "max_output_tokens": ("Hit the max response length", "hard"),
    "cloud_credential_error": ("Cloud credentials failed", "hard"),
    "unknown": ("Something went wrong", "hard"),
    "usage_limited": ("Usage limit reached", "hard"),
    "codex_overloaded": ("Codex servers are overloaded", "transient"),
    "codex_server_error": ("Codex servers hit an error", "transient"),
    "codex_connection_error": ("Codex connection failed", "transient"),
}
_CONCERN_FALLBACK: tuple[str, str] = ("Something went wrong", "hard")

# error_type -> agent-neutral label (<= 24 chars) for the concerned bubble,
# which is prefixed "Claude: " / "Codex: " and must fit observer's
# MAX_BUBBLE_CHARS (32). A test pins that every key above has an entry.
_CONCERN_SHORT_BY_ERROR_TYPE: dict[str, str] = {
    "rate_limit": "usage limit hit",
    "overloaded": "servers overloaded",
    "server_error": "server error",
    "authentication_failed": "sign-in expired",
    "oauth_org_not_allowed": "org not allowed",
    "account_on_hold": "account on hold",
    "billing_error": "billing issue",
    "invalid_request": "request rejected",
    "model_not_found": "model unavailable",
    "max_output_tokens": "max response length",
    "cloud_credential_error": "credentials failed",
    "unknown": "a request failed",
    "usage_limited": "usage limit hit",
    "codex_overloaded": "servers overloaded",
    "codex_server_error": "server error",
    "codex_connection_error": "connection failed",
}
_CONCERN_SHORT_FALLBACK = "a request failed"


def concern_for_error_type(error_type: str) -> tuple[str, str]:
    """Map a Claude or normalized Codex error category to (reason headline, severity).
    Unrecognized categories fall back to a generic hard error."""
    return _CONCERN_BY_ERROR_TYPE.get(error_type, _CONCERN_FALLBACK)


# ── "I saw the error" dismiss (Pink-2026-09-16) ─────────────────────────
# A dblclick while she's showing concerned calms the worried face (see
# window.PetApi.acknowledge_concern), mirroring acknowledge_approval. Like
# that path, it does NOT delete the underlying failed flag -- the SAME
# gesture's take_me_there still needs it to resolve the errored session --
# it snoozes the concerned override instead. The window equals the flag's
# fresh window, so a Claude flag goes stale before the snooze lifts and
# won't re-assert; a Codex-sourced concern (no flag to delete) is covered by
# the same snooze. Trade-off: a genuinely NEW failure within the window is
# suppressed too -- acceptable, since you just acknowledged an error and a
# fast retry that fails again is the same story, not news.
CONCERN_DISMISS_SEC = CLAUDE_FAILED_FRESH_SEC
_concern_dismissed_until: float = 0.0


def dismiss_concern(now: float | None = None) -> None:
    """Snooze the concerned override for CONCERN_DISMISS_SEC from now."""
    global _concern_dismissed_until
    if now is None:
        now = time.time()
    _concern_dismissed_until = now + CONCERN_DISMISS_SEC


def claude_freshest_failure_with_session(
    now: float | None = None,
) -> tuple[str, str] | None:
    """(error_type, session_id) of the most-recently-written, still-fresh
    StopFailure flag, or None if no Claude Code session failed within
    CLAUDE_FAILED_FRESH_SEC.

    Pink-2026-09-24: returns the sid too, so _apply_failure_override can pin
    take-me-there to the EXACT session that failed. Without it, a second
    session failing before the double-click would move the freshest flag and
    send you to the wrong window.

    Reads the freshest flag's content (an error CATEGORY, not message text).
    """
    if now is None:
        now = time.time()
    session_ids = _scan_session_flag_dir(
        CLAUDE_FAILED_DIR, CLAUDE_FAILED_STALE_SEC, CLAUDE_FAILED_FRESH_SEC,
        now=now,
    )
    if not session_ids:
        return None
    freshest_sid: str | None = None
    freshest_age: float | None = None
    for sid in session_ids:
        try:
            age = now - os.stat(os.path.join(CLAUDE_FAILED_DIR, sid)).st_mtime
        except OSError:
            continue
        if freshest_age is None or age < freshest_age:
            freshest_age = age
            freshest_sid = sid
    if freshest_sid is None:
        return None
    try:
        with open(os.path.join(CLAUDE_FAILED_DIR, freshest_sid)) as f:
            return (f.read().strip() or "unknown", freshest_sid)
    except OSError:
        return None


def claude_freshest_failure(now: float | None = None) -> str | None:
    """error_type of the most-recently-written, still-fresh StopFailure flag,
    or None if no Claude Code session failed within CLAUDE_FAILED_FRESH_SEC.

    Reads the freshest flag's content (an error CATEGORY, not message text).
    """
    hit = claude_freshest_failure_with_session(now)
    return hit[0] if hit else None


# Versioned internal schema, verified against installed codex-cli 0.153.4.
CODEX_THREAD_HISTORY_DB = Path(
    os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
) / "thread_history_1.sqlite"
CODEX_FAILED_FRESH_SEC = 300.0


def codex_freshest_failure(now: float | None = None) -> str | None:
    """Return only a bounded category from the freshest unresolved failed turn.

    Validated 2026-09-16 with genuine failed turns from both `codex exec`
    and `codex app-server` 0.153.4 in a throwaway CODEX_HOME: an invalid
    provider URL produced status='failed', codexErrorInfo='other', and
    Unix-second started_at/completed_at. The real ~/.codex schema matched.
    App-server coverage applies to IDEs using this same local history DB;
    remote/ephemeral sessions and other versions are not guaranteed.

    SQLite projects allowlisted constants from error_json.codexErrorInfo
    (string enum or tagged object). Never SELECT error_json itself, message,
    additionalDetails, thread_items, or transcripts. Unknown categories on
    explicit failures become 'unknown'; so does a failed row with missing or
    malformed error_json (Pink-2026-09-24: an ELSE-less outer CASE projected
    NULL there, so a malformed NEWEST row hid every older fresh failure under
    ORDER BY completed_at DESC LIMIT 1). A newer turn in the same thread
    suppresses its previous failure; ties conservatively suppress it too.
    Silence never creates a failure.

    mode=ro preserves WAL visibility (immutable=1 would miss live WAL rows).
    No writes, migrations, explicit locks, or busy waits; the short SQLite
    read transaction closes each tick. Missing schema/JSON support, locks,
    corruption, or any other exception must never break the watcher.
    """
    try:
        if now is None:
            now = time.time()
        uri = Path(CODEX_THREAD_HISTORY_DB).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
            # Bound work on unexpectedly large/internal-schema databases.
            conn.set_progress_handler(lambda: 1, 2_000_000)
            row = conn.execute(
                """
                SELECT CASE WHEN json_valid(f.error_json) THEN
                    CASE json_extract(f.error_json, '$.codexErrorInfo')
                        WHEN 'usageLimitExceeded' THEN 'usage_limited'
                        WHEN 'rateLimitExceeded' THEN 'rate_limit'
                        WHEN 'badRequest' THEN 'invalid_request'
                        WHEN 'unauthorized' THEN 'authentication_failed'
                        WHEN 'serverOverloaded' THEN 'codex_overloaded'
                        WHEN 'internalServerError' THEN 'codex_server_error'
                        ELSE CASE WHEN
                            json_type(f.error_json,
                                '$.codexErrorInfo.httpConnectionFailed') = 'object'
                            OR json_type(f.error_json,
                                '$.codexErrorInfo.responseStreamConnectionFailed') = 'object'
                            OR json_type(f.error_json,
                                '$.codexErrorInfo.responseStreamDisconnected') = 'object'
                            OR json_type(f.error_json,
                                '$.codexErrorInfo.responseTooManyFailedAttempts') = 'object'
                            THEN 'codex_connection_error' ELSE 'unknown' END
                    END
                ELSE 'unknown' END
                FROM thread_turns AS f
                WHERE f.status = 'failed'
                  AND typeof(f.completed_at) = 'integer'
                  AND typeof(f.started_at) = 'integer'
                  AND f.started_at <= f.completed_at
                  AND f.completed_at BETWEEN ? AND ?
                  AND NOT EXISTS (
                      SELECT 1 FROM thread_turns AS newer
                      WHERE newer.thread_id = f.thread_id
                        AND newer.turn_id != f.turn_id
                        AND (newer.started_at >= f.started_at
                             OR newer.started_at IS NULL)
                  )
                ORDER BY f.completed_at DESC, f.thread_id, f.turn_id
                LIMIT 1
                """,
                (now - CODEX_FAILED_FRESH_SEC, now),
            ).fetchone()
            return str(row[0]) if row and row[0] is not None else None
    except Exception:
        return None


# ── "task complete" flag (Pink-2026-08-30) ──────────────────────────────
# Unlike every other flag above (all driven by claude_pet_hook.py off a
# real Claude Code hook event), this one is written by scripts/
# squid_task_complete.py -- invoked DELIBERATELY by Claude itself via a
# shell command when it judges the whole task (not just the turn that
# just ended) genuinely done. Root cause this replaces: the Stop hook
# fires identically on every turn, mid-task or final, so no amount of
# elapsed-silence heuristics on it can tell the two apart (ordinary reply
# latency -- reading, thinking, typing -- covers both). Only Claude
# itself actually knows which one just happened; this is that explicit
# signal, same tier as Git's fresh-commit celebrate or Codex's own edge.
# No message/transcript content involved, consistent with this project's
# privacy stance.
CLAUDE_TASK_COMPLETE_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_task_complete"
)
CLAUDE_TASK_COMPLETE_STALE_SEC = 7200.0  # 2h -- crash-safety disk cleanup only
CLAUDE_TASK_COMPLETE_FRESH_SEC_DEFAULT = 20.0  # shared default with celebrate_hold_sec config


# ── TURN IN FLIGHT ──────────────────────────────────────────────────────
# Pink-2026-09-01: ClaudeCodeDetector infers "thinking" from transcript
# mtime (STREAMING_STALE_SEC), but Claude Code writes a transcript entry
# only when a block COMPLETES. An extended thinking stretch writes
# nothing, so past the staleness window Squid showed IDLE while the UI
# said "thinking some more" -- measured on this machine at up to 29s of
# wrongly-idle inside a single stretch, 54s across one session.
#
# UserPromptSubmit opens this flag and Stop closes it (claude_pet_hook.py),
# so it brackets a turn exactly, with nothing inferred and no transcript
# content read. It is a BACKSTOP, not a promotion: real working evidence
# still outranks it (branch 4a), and it only decides the case that used to
# fall all the way through to idle.
#
# It also supplies the turn boundary that branches 2 and 3 need to stop
# celebrating ahead of the answer and grooving after the celebration.
CLAUDE_TURN_ACTIVE_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_turn_active"
)
# Generous: a long agentic turn can legitimately run for many minutes, and
# the cost of over-holding is she stays "thinking" a while after a crash,
# not a wrong state during normal use. SessionEnd clears it on a clean
# exit; this is only for a kill -9.
CLAUDE_TURN_ACTIVE_STALE_SEC = 3600.0

# How long a turn may stay open with a SILENT transcript before the cascade
# stops reading it as "thinking" (branch 4c) and lets her fall through to idle.
# A usage-limit block (Claude Code halts without firing Stop) keeps the turn
# bracket open for minutes-to-hours; a genuine silent thinking stretch is much
# shorter (typically <~60s, but a 5-minute gap was observed live while Claude
# kept working -- the 180s default showed idle mid-work). 600s covers that gap
# and still clears a usage-limit block within ten minutes. Hot-reloadable via
# config.get("turn_stall_sec").
TURN_STALL_SEC_DEFAULT = 600.0


# ── WHICH session is waving? (Pink-2026-09-01) ─────────────────────────
# The flag directory says how many sessions are waiting, but its filenames
# are uuids -- useless to a person, and with two sessions waiting "your
# turn" does not tell you whose.
#
# The project is already derivable from disk. Claude Code writes a
# session's transcript to ~/.claude/projects/<encoded-cwd>/<id>.jsonl, so
# the id leads to a directory name, and that name is the cwd with slashes
# turned into dashes. Nothing new is stored and no transcript is opened --
# path names only, the same access ClaudeCodeDetector already takes when it
# globs those files for mtimes.
#
# We ENCODE rather than decode: "-Users-p-squid-pet" cannot be decoded back
# unambiguously (a directory name may contain a dash of its own), but
# encoding a known cwd the same way and comparing strings is exact. That is
# also what lets a waiting session be matched to a live process, and so to
# its tty and its terminal tab -- see focus.py.
CLAUDE_PROJECTS_DIR = os.path.join(os.path.expanduser("~"), ".claude", "projects")

# Past this many waiting at once, listing names blows past MAX_BUBBLE_CHARS,
# so the bubble counts instead.
MAX_LISTED_WAITING = 2


def encode_project_dir(cwd: str) -> str:
    """Encode a cwd the way Claude Code names its projects directory."""
    return cwd.replace("/", "-")


def claude_session_project_dir(session_id: str) -> str | None:
    """The encoded project-directory name owning this session, or None."""
    import glob as _glob
    if not session_id:
        return None
    try:
        hits = _glob.glob(os.path.join(
            CLAUDE_PROJECTS_DIR, "*", session_id + ".jsonl"))
    except Exception:
        return None
    if not hits:
        return None
    return os.path.basename(os.path.dirname(hits[0]))


def claude_session_label(session_id: str) -> str | None:
    """Short human name for a session, e.g. "squid-pet".

    Resolved from the LIVE PROCESS's real cwd wherever possible, because
    the encoded directory name alone is ambiguous: "-Users-p-Projects-
    squid-pet" could be .../squid-pet or .../squid/pet, and splitting on
    dashes would answer "pet". A session that is waiting on you always has
    a process alive, so this is the normal path, not the lucky one.

    Falls back to the text after the last dash only when no process
    matches -- approximate by construction, and better than nothing.
    """
    enc = claude_session_project_dir(session_id)
    if not enc:
        return None
    for proc in find_claude_code_processes():
        try:
            cwd = proc.cwd()
            if encode_project_dir(cwd) == enc:
                return os.path.basename(cwd.rstrip("/")) or None
        except Exception:
            continue
    tail = enc.rstrip("-").split("-")[-1]
    return tail or None


CLAUDE_SESSION_TTY_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_session_tty"
)
CLAUDE_SESSION_TTY_STALE_SEC = 7200.0  # 2h -- crashed-session disk cleanup only


def sweep_stale_session_ttys(now: float | None = None) -> None:
    """Evict tty entries a crashed/killed session left behind.

    Pink-2026-09-24: unlike every other flag dir, claude_session_tty/ is only
    ever read by exact session_id (claude_session_recorded_tty), never listed,
    so nothing pruned it -- SessionEnd was its ONLY removal path. A session
    that died without firing SessionEnd leaked its entry forever, and because
    /dev/ttysNNN numbers are reused, that stale tty could later match an
    UNRELATED live process and send take-me-there to the wrong window (the very
    class of bug this registry exists to prevent). Evict entries past the same
    2h crash-safety window the other flag dirs use (_scan_session_flag_dir); a
    live session re-stamps its entry on its next turn (_record_session_tty) or
    touches it on any other event (claude_pet_hook._touch_session_tty), so the
    only cost of an over-eager prune is one turn of cwd-guess fallback.
    """
    if now is None:
        now = time.time()
    try:
        names = os.listdir(CLAUDE_SESSION_TTY_DIR)
    except OSError:
        return
    for name in names:
        if name.startswith("."):
            continue
        path = os.path.join(CLAUDE_SESSION_TTY_DIR, name)
        try:
            if now - os.stat(path).st_mtime > CLAUDE_SESSION_TTY_STALE_SEC:
                # Re-stat immediately before unlink: a hook may have re-stamped
                # (os.replace / _touch_session_tty) this entry since the listing
                # above. Skip if it is fresh again, so we never delete a just-
                # refreshed entry. A microsecond residual race remains (a
                # re-stamp between this stat and the unlink); its only cost is
                # one turn of cwd-guess fallback, so it is accepted.
                if now - os.stat(path).st_mtime <= CLAUDE_SESSION_TTY_STALE_SEC:
                    continue
                os.unlink(path)
        except OSError:
            pass


def claude_session_recorded_tty(session_id: str) -> str | None:
    """The controlling tty the hook recorded for this session, or None.

    Authoritative: the hook that writes it is a child of the exact session
    process, so it shares that session's controlling terminal. This is what
    disambiguates two sessions sharing a cwd (one in Terminal, one in
    Cursor) that the cwd match below cannot. Best-effort -- a session
    whose tty was never recorded (older session, detached spawn) just
    returns None and the caller falls back to the cwd match."""
    if not session_id:
        return None
    try:
        with open(os.path.join(CLAUDE_SESSION_TTY_DIR, session_id)) as f:
            return f.read().strip() or None
    except OSError:
        return None


# 2026-10-12: which SURFACE each Claude Code session runs on, written by
# scripts/claude_pet_hook.py (_record_session_surface) from the top-level
# `entrypoint` metadata field of the session's own transcript. One small file
# per session holding the surface string; removed on SessionEnd, touched by
# every later event, and swept after the same 2h crash-safety window as the
# sibling flag dirs so a session that died without SessionEnd cannot leak one.
CLAUDE_SESSION_SURFACE_DIR = os.path.join(
    os.path.expanduser("~"), ".squid-pet", "claude_session_surface"
)
CLAUDE_SESSION_SURFACE_STALE_SEC = 7200.0  # 2h -- crashed-session disk cleanup only
CLAUDE_SURFACE_CLI = "cli"
CLAUDE_SURFACE_DESKTOP = "local-agent"  # the desktop app's Code tab
CLAUDE_SURFACE_SDK = "sdk-cli"          # headless `claude -p`
CLAUDE_SURFACE_UNKNOWN = "unknown"
_CLAUDE_KNOWN_SURFACES = frozenset({
    CLAUDE_SURFACE_CLI, CLAUDE_SURFACE_DESKTOP, CLAUDE_SURFACE_SDK,
    CLAUDE_SURFACE_UNKNOWN,
})
# The Claude desktop app, and the CLI it bundles and spawns for its Code tab
# (~/Library/Application Support/Claude/claude-code/<ver>/claude.app). The
# bundled CLI's own .app is never a window host -- see
# _terminal_app_bundle_for_proc.
CLAUDE_DESKTOP_BUNDLE_ID = "com.anthropic.claudefordesktop"
CLAUDE_DESKTOP_CLI_BUNDLE_ID = "com.anthropic.claude-code"
# session_id -> (mtime_ns, surface): a file is re-read only when its mtime
# moves, so the 1 Hz tick costs one listdir + one stat per live session.
_CLAUDE_SURFACE_CACHE: dict[str, tuple[int, str]] = {}


def _normalize_surface(raw: str) -> str:
    """The hook writes only known values, but the file is outside our control:
    anything else reads as unknown (which every consumer treats as the CLI)."""
    value = raw.strip()
    return value if value in _CLAUDE_KNOWN_SURFACES else CLAUDE_SURFACE_UNKNOWN


def _read_surface_file(path: str) -> str | None:
    try:
        with open(path, errors="replace") as f:
            return _normalize_surface(f.read(64))
    except OSError:
        return None


def claude_session_surfaces(now: float | None = None, *,
                            sweep: bool = True) -> dict[str, str]:
    """{session_id: surface} for every session the hook has recorded.

    Per tick: one listdir of a small dir plus one stat per entry -- the same
    cost shape as _scan_session_flag_dir -- and a file read only when an
    entry's mtime changed (cached). Entries older than
    CLAUDE_SESSION_SURFACE_STALE_SEC are deleted when `sweep` (re-stat first,
    as sweep_stale_session_ttys does, so a just-touched entry survives);
    sweep=False is the read-only form for diagnostics. Dotfiles (the hook's
    atomic-write tmps) are never sessions. Any OS error -> best-effort {}."""
    if now is None:
        now = time.time()
    try:
        names = os.listdir(CLAUDE_SESSION_SURFACE_DIR)
    except OSError:
        _CLAUDE_SURFACE_CACHE.clear()
        return {}
    out: dict[str, str] = {}
    for name in names:
        if name.startswith("."):
            continue
        path = os.path.join(CLAUDE_SESSION_SURFACE_DIR, name)
        try:
            meta = os.stat(path)
            if not stat_module.S_ISREG(meta.st_mode):
                continue
            if now - meta.st_mtime > CLAUDE_SESSION_SURFACE_STALE_SEC:
                if not sweep:
                    continue
                meta = os.stat(path)
                if now - meta.st_mtime > CLAUDE_SESSION_SURFACE_STALE_SEC:
                    os.unlink(path)
                    continue
        except OSError:
            continue
        cached = _CLAUDE_SURFACE_CACHE.get(name)
        if cached is not None and cached[0] == meta.st_mtime_ns:
            out[name] = cached[1]
            continue
        surface = _read_surface_file(path)
        if surface is None:
            continue
        _CLAUDE_SURFACE_CACHE[name] = (meta.st_mtime_ns, surface)
        out[name] = surface
    for gone in set(_CLAUDE_SURFACE_CACHE) - set(out):
        del _CLAUDE_SURFACE_CACHE[gone]
    return out


def claude_session_surface(session_id: str) -> str | None:
    """The recorded surface of ONE session (exact key, one small read), or
    None when nothing is recorded. Read-only -- used by focus.py on a click."""
    if (not session_id or session_id.startswith(".")
            or os.sep in session_id or session_id in (".", "..")):
        return None
    return _read_surface_file(os.path.join(CLAUDE_SESSION_SURFACE_DIR, session_id))


def claude_session_proc(session_id: str) -> "psutil.Process | None":
    """The live claude process running this session.

    Two matches, strongest first, because "which process is this session"
    is the crux of taking you to the right window with several sessions
    running:

      1. RECORDED TTY (authoritative). The hook stamped this session's
         controlling terminal; the one live claude process on that tty IS
         this session. Exact even when two sessions share a directory --
         the Pink-2026-09-16 wrong-window bug (a failed Cursor turn's
         concerned double-click raised a same-cwd Terminal session).
      2. ENCODED CWD (fallback). No recorded tty (older/detached session):
         match the session's project directory. Correct whenever sessions
         live in distinct directories; ambiguous only in the same-cwd case
         (1) is there to resolve.

    Both the session's tty and the app hosting it are resolved through this
    one process, so they can never disagree about which session they mean.
    """
    procs = find_claude_code_processes()
    rec_tty = claude_session_recorded_tty(session_id)
    if rec_tty:
        for proc in procs:
            try:
                if proc.terminal() == rec_tty:
                    return proc
            except Exception:
                continue
    enc = claude_session_project_dir(session_id)
    if not enc:
        return None
    for proc in procs:
        try:
            if encode_project_dir(proc.cwd()) == enc:
                return proc
        except Exception:
            continue
    return None


def claude_session_tty(session_id: str) -> str | None:
    """Controlling terminal of the process running this session."""
    proc = claude_session_proc(session_id)
    if proc is None:
        return None
    try:
        return proc.terminal()
    except Exception:
        return None


def describe_waiting_sessions(session_ids: list[str]) -> str | None:
    """Human phrase naming who is waiting, sized for a bubble.

    One or two: their project names. More: a count, because four names do
    not fit. Unresolvable ids still contribute to the count -- "someone is
    waiting" stays true and useful even when we cannot say who.
    """
    if not session_ids:
        return None
    labels = [lbl for lbl in (claude_session_label(s) for s in session_ids) if lbl]
    n = len(session_ids)
    # Whole phrase, not just the names: "3 waiting" + " needs you" reads
    # wrong, and grammar belongs wherever the count is known.
    if n > MAX_LISTED_WAITING or not labels:
        return f"{n} sessions need you"
    if len(labels) < n:
        return f"{labels[0]} +{n - len(labels)} need you"
    if len(labels) == 1:
        return f"{labels[0]} needs you"
    return f"{' + '.join(labels)} need you"


def claude_turn_active_sessions(fresh_sec: float | None = None) -> list[str]:
    """Session ids between UserPromptSubmit and Stop whose turn flag is fresher
    than fresh_sec (default: the crash-safety stale window)."""
    return _scan_session_flag_dir(
        CLAUDE_TURN_ACTIVE_DIR,
        CLAUDE_TURN_ACTIVE_STALE_SEC,
        fresh_sec if fresh_sec is not None else CLAUDE_TURN_ACTIVE_STALE_SEC,
    )


def claude_turn_in_flight(now: float | None = None, *, fresh_sec: float | None = None) -> bool:
    """True iff any Claude Code session is between UserPromptSubmit and
    Stop -- i.e. actively working on a turn, whether or not it has written
    anything to disk yet."""
    return bool(claude_turn_active_sessions(fresh_sec))


def claude_task_marked_complete_recently(now: float | None = None) -> bool:
    """True iff any session has a fresh explicit task-complete marker
    (see the module comment above). Freshness window matches
    celebrate_hold_sec (hot-reloadable), same knob that controls how
    long the celebrating sprite-state holds visually.
    """
    if now is None:
        now = time.time()
    try:
        from . import config as _cfg
        fresh_sec = float(_cfg.get("celebrate_hold_sec", CLAUDE_TASK_COMPLETE_FRESH_SEC_DEFAULT))
    except Exception:
        fresh_sec = CLAUDE_TASK_COMPLETE_FRESH_SEC_DEFAULT
    session_ids = _scan_session_flag_dir(
        CLAUDE_TASK_COMPLETE_DIR, CLAUDE_TASK_COMPLETE_STALE_SEC, fresh_sec
    )
    return bool(session_ids)


def _self_heal_unlink_single_owner_flag(
    path: str, now: float, *, evidence_after: float, helper_write: float | None,
) -> bool:
    """Delete an awaiting-input flag for self-heal, but only if it holds at
    most ONE pending prompt (one owner line, or a legacy flag with none), and
    only under the hook's own flock -- re-checking the age once it is held,
    since a prompt added while we waited makes the flag fresh again. Several
    owner lines are several independent prompts (the parent's and helpers');
    "the session looks busy" cannot prove all of them resolved. The lock is
    tried NON-blocking: if a hook holds it, skip this tick (next one retries)
    rather than stall the 1 Hz loop. Returns True iff the flag was deleted.

    evidence_after (2026-09-30): the start time of the tool call self-heal
    cites as proof the prompt was answered. Re-checked under the lock too: a
    prompt (re-)raised after that tool call started is not answered by it.

    helper_write (round 2): the session's newest subagent-transcript write
    (claude_session_newest_helper_write), re-checked against the mtime held
    under the lock -- a partial resolve can LOWER the mtime in between."""
    lock_path = os.path.join(os.path.dirname(path), _CLAUDE_AWAITING_LOCK_NAME)
    try:
        with open(lock_path, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            try:
                mtime = os.stat(path).st_mtime
                if now - mtime < SELF_HEAL_MIN_FLAG_AGE_SEC:
                    return False
                if mtime >= evidence_after:
                    return False
                if (helper_write is not None
                        and helper_write >= mtime - SELF_HEAL_HELPER_QUIET_SEC):
                    return False
                with open(path, errors="replace") as f:
                    owner_lines = [ln for ln in f.read().splitlines()[1:] if ln.strip()]
                if len(owner_lines) > 1:
                    return False
                os.unlink(path)
                return True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        return False


def filter_eligible_claude_sessions(session_ids: list[str]) -> list[str]:
    """Filter direct-signal Claude Code session_ids down to those that
    deserve a flag-wave right now.

    Single gate: DIRECT-SIGNAL SNOOZE, same principle as
    filter_eligible_awaiting_pids -- once a session has been waving for
    _CLAUDE_SESSION_SNOOZE_SEC without the flag disappearing, the user
    has clearly seen it and consciously deferred. Quiet down until the
    flag disappears (they replied) and reappears (a fresh prompt/
    permission wait) with a new birth-time clock.

    Also maintains _CLAUDE_SESSION_FLAG_FIRST_SEEN: records birth time for
    any new flag, evicts entries whose flag has gone away.

    Round 3: also RE-ARMS (fresh birth time) a session whose flag mtime has
    advanced past the highest value seen -- a new prompt added to a flag that
    never went away. One stat per awaiting session per call (no fork; the
    list is almost always empty).
    """
    _note_claude_flag_mtimes(session_ids, rearm=True)
    return _filter_eligible_direct_signals(
        session_ids, _CLAUDE_SESSION_FLAG_FIRST_SEEN, CLAUDE_AWAITING_INPUT_DIR)


def _claude_flag_mtime(sid: str) -> float | None:
    try:
        return os.stat(os.path.join(CLAUDE_AWAITING_INPUT_DIR, sid)).st_mtime
    except OSError:
        return None


def _note_claude_flag_mtimes(session_ids: list[str], *, rearm: bool) -> None:
    """Record each live flag's mtime in _CLAUDE_SESSION_FLAG_MTIME (keeping the
    max: a partial clear can LOWER it, and must not look like a new add when
    it later reads the same again), evicting sessions whose flag is gone.
    With rearm=True, a session whose mtime advanced past the recorded max
    loses its first-seen time, so the snooze window restarts. A first sighting
    is not an advance (first-seen handles it)."""
    live = set(session_ids)
    for sid in [s for s in _CLAUDE_SESSION_FLAG_MTIME if s not in live]:
        del _CLAUDE_SESSION_FLAG_MTIME[sid]
    for sid in session_ids:
        mtime = _claude_flag_mtime(sid)
        if mtime is None:
            continue
        last = _CLAUDE_SESSION_FLAG_MTIME.get(sid)
        if last is None or mtime > last:
            if last is not None and rearm:
                _CLAUDE_SESSION_FLAG_FIRST_SEEN.pop(sid, None)
            _CLAUDE_SESSION_FLAG_MTIME[sid] = mtime


def _filter_eligible_direct_signals(
        session_ids, first_seen_times, directory: str) -> list[str]:
    now = time.time()
    live = set(session_ids)

    for sid in [s for s in first_seen_times.keys()
                if s not in live]:
        del first_seen_times[sid]

    for key in list(_DIRECT_SIGNAL_VERSIONS):
        if key[0] == directory and key[1] not in live:
            del _DIRECT_SIGNAL_VERSIONS[key]
    eligible: list[str] = []
    for sid in session_ids:
        try:
            metadata = os.stat(os.path.join(directory, sid))
        except OSError:
            pass  # callers may supply a snapshot whose file has since vanished
        else:
            key = (directory, sid)
            version = (metadata.st_ino, metadata.st_mtime_ns)
            previous = _DIRECT_SIGNAL_VERSIONS.get(key)
            if previous is None:
                _DIRECT_SIGNAL_VERSIONS[key] = version
            elif (metadata.st_ino != previous[0]
                  or metadata.st_mtime_ns > previous[1]):
                first_seen_times.pop(sid, None)
                _DIRECT_SIGNAL_VERSIONS[key] = version
        first_seen = first_seen_times.setdefault(sid, now)
        if now - first_seen > _CLAUDE_SESSION_SNOOZE_SEC:
            continue
        eligible.append(sid)

    return eligible


def snooze_all_awaiting_now() -> int:
    """Pink-2026-06-30 v3 / 2026-08-27: MANUAL "calm Squid" action for the
    right-click menu. Backdates every currently-tracked session's birth
    time past the snooze window so filter_eligible_claude_sessions will
    drop it on the next tick.

    The natural re-arm still works: when you reply (flag disappears) the
    entry is evicted, and when the session hits its next wait (flag
    reappears) the birth time is fresh -- so waves come back for
    genuinely new work.

    Also snoozes sessions whose flag we haven't yet recorded (rare edge
    case: menu clicked in the same tick as a new flag appearing).

    Returns the number of sessions snoozed, so the menu can show a hint.
    """
    now = time.time()
    claude_stale = now - _CLAUDE_SESSION_SNOOZE_SEC - 1.0

    # Also cover any live flag we might have missed observing yet (the
    # scan of the awaiting dir is cheap enough to do inline).
    live_sessions = set(claude_sessions_awaiting_input())
    # Record the current mtimes WITHOUT re-arming, so the snooze holds until
    # a genuinely new prompt advances one.
    _note_claude_flag_mtimes(sorted(live_sessions), rearm=False)
    for sid in live_sessions:
        _CLAUDE_SESSION_FLAG_FIRST_SEEN[sid] = claude_stale

    # Backdate everything we're already tracking (belt-and-braces).
    count = 0
    for sid in list(_CLAUDE_SESSION_FLAG_FIRST_SEEN.keys()):
        _CLAUDE_SESSION_FLAG_FIRST_SEEN[sid] = claude_stale
        count += 1
    for request in codex_requests_awaiting_input():
        _CODEX_SESSION_FLAG_FIRST_SEEN[request] = claude_stale
        count += 1
    return count


def count_currently_waving_sessions() -> int:
    """Menu helper: how many Claude sessions and Codex requests are waving
    right now (i.e. have a flag AND would pass the eligibility filter)?
    Used to enable/disable the 'Calm Squid' menu item."""
    try:
        raw_sessions = claude_sessions_awaiting_input()
    except Exception:
        raw_sessions = []
    return (len(filter_eligible_claude_sessions(raw_sessions))
            + len(filter_eligible_codex_requests(codex_requests_awaiting_input())))


# ────────────────────────────────────────────────────────────────────────
# State machine
# ────────────────────────────────────────────────────────────────────────

# ────────────────────────────────────────────────────────────────────────
# Live tool-activity detection
# ────────────────────────────────────────────────────────────────────────

def _is_support_command(cmd: list[str]) -> bool:
    """Known support runtimes are not proof of an in-flight tool call.

    Inspect only executable/script/module names, never embedded command bodies.
    Descendants remain eligible: a persistent REPL can launch a real tool.
    """
    if not cmd:
        return False
    executable = Path(cmd[0])
    if executable.name == "node" and executable.parts[-5:] == (
            "Contents", "Resources", "cua_node", "bin", "node"):
        # The app uses this runtime for its persistent MCP/REPL services.
        return True
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable.name):
        # Our daemon/diagnostics may themselves have been started by an agent.
        for i, arg in enumerate(cmd[1:], 1):
            if arg == "-m":
                return i + 1 < len(cmd) and cmd[i + 1] == "squid_pet"
            if arg == "-c" or not arg.startswith("-"):
                break
        return False
    if (executable.name in ("sh", "bash", "zsh", "dash") and len(cmd) > 4
            and cmd[1] == "-c" and cmd[3] == executable.name):
        # `sh -c '<script using "$@">' sh <payload...>`: a launcher shell that
        # runs argv[4:] as its payload. The script body is never read; the
        # wrapper is support exactly when its payload is.
        return _is_support_command(cmd[4:])
    if executable.name == "git":
        # `git fsmonitor--daemon run` is git's persistent file-watcher. An
        # agent's git calls spawn it and it then outlives them under the agent
        # tree, so it is not an in-flight tool call. Skip global options
        # (`-c key=val`, `--flag`) to find the subcommand; embedded values are
        # never parsed.
        args = iter(cmd[1:])
        for arg in args:
            if arg in ("-c", "-C"):
                next(args, None)
            elif not arg.startswith("-"):
                return arg == "fsmonitor--daemon"
        return False
    if executable.name == "squid":
        return True
    if executable.name in SHELL_WRAPPER_NAMES and len(cmd) > 1:
        script = Path(cmd[1])
        return script.name == "squid" and script.parent.name == "bin"
    return False


def shell_child_activity(procs, *, owner_out: dict | None = None) -> tuple[bool, list[str] | None]:
    """One descendant-tree walk yielding BOTH tool-activity signals:
    ``(shell_active, cmdline)``.

    CPU fix 2 (2026-09-03): has_active_shell_children() and
    latest_shell_child_cmdline() each walked every agent's whole process
    tree, and the second ran only to re-find the child the first had
    already seen and discarded -- four full walks a second with two
    agents live. Both are now thin wrappers over this.

    The two signals disagree about wrapper shells on purpose, so this
    keeps two accumulators:

    * ``active`` latches on ANY SHELL_CHILD_NAMES match, wrappers
      included, after filtering known support runtimes and Squid itself.
    * ``cmdline`` prefers a NON-wrapper match with a non-empty cmdline (the
      real tool caught alive as a grandchild). When only wrappers match, it
      falls back to the WRAPPER's own cmdline rather than None -- see
      SHELL_WRAPPER_NAMES: Claude Code's real Bash-tool invocation is
      ``zsh -c 'source <snapshot> ... && eval '<cmd>' < /dev/null ...'``, and
      that wrapper is a direct child of ``claude`` that lives for the whole
      command, so its cmdline is the reliable place to recover ``<cmd>`` from
      (observer._unwrap_eval_payload does the extraction). The grandchild is
      short-lived and usually raced away by scan time, so the wrapper is what
      we can actually report most of the time.

    recursive=True walks grandchildren too -- needed because bash is the
    immediate child and the tool is a grandchild. Best-effort throughout:
    any failure returns what was already proven rather than raising.
    """
    if owner_out is not None:
        owner_out.clear()

    def record_owner(proc) -> None:
        if owner_out is not None and proc is not None:
            try:
                owner_out.update(pid=proc.pid, created=proc.create_time())
            except Exception:
                owner_out.clear()

    if not procs:
        return False, None
    active = False
    any_owner = None
    wrapper_owner = None
    wrapper_cmdline = None  # fallback when no real tool grandchild is caught
    try:
        import psutil
        for p in procs:
            try:
                for ch in p.children(recursive=True):
                    name = ""
                    try:
                        name = (ch.name() or "").lower()
                        if re.fullmatch(r"python\d+(?:\.\d+)*", name):
                            name = "python"
                        if name not in SHELL_CHILD_NAMES:
                            continue
                        status = getattr(ch, "status", None)
                        if status is not None and status() == psutil.STATUS_ZOMBIE:
                            continue
                        # Do not latch work if argv proves the child has exited.
                        cmdline = ch.cmdline()
                        if _is_support_command(cmdline):
                            continue
                        if name in SHELL_WRAPPER_NAMES:
                            # Remember the wrapper's cmdline as a fallback,
                            # but keep walking in case the real tool child
                            # is also alive (a cleaner, bare cmdline).
                            active = True
                            any_owner = p
                            if cmdline:
                                wrapper_cmdline = cmdline
                                wrapper_owner = p
                            continue
                        active = True
                        any_owner = p
                        if cmdline:
                            record_owner(p)
                            return True, cmdline
                    except psutil.AccessDenied:
                        # A readable matching name still proves existence when
                        # only argv access is denied.
                        if name in SHELL_CHILD_NAMES:
                            active = True
                        continue
                    except (psutil.NoSuchProcess, SystemError):
                        # SystemError: psutil's macOS cmdline path can
                        # fail at the C layer -- that child is
                        # unreadable, the walk is not.
                        continue
            except (psutil.NoSuchProcess, psutil.AccessDenied, SystemError):
                continue
    except Exception:
        # Keep what we already proved -- the old bool function returned
        # True the instant it matched, so a broken process object later
        # in the list could never undo it.
        record_owner(wrapper_owner or any_owner)
        return active, wrapper_cmdline
    record_owner(wrapper_owner or any_owner)
    return active, wrapper_cmdline


def has_active_shell_children(procs) -> bool:
    """True if any of the given processes has an actively-running CLI
    tool underneath it (at ANY depth -- so we catch agent -> bash ->
    grep, not just direct children). Shared by ClaudeCodeDetector and
    CodexDetector for their shell_active signal.

    Strict exact-name match against SHELL_CHILD_NAMES (which excludes
    language runtimes -- they're the wrapper, not the tool).

    Kept as a named function because six test files inject it as a seam;
    production reads both signals from shell_child_activity() directly.
    """
    return shell_child_activity(procs)[0]


def latest_shell_child_cmdline(procs) -> list[str] | None:
    """Pink-2026-08-27k: cmdline of the first actively-running CLI tool
    found under any of the given processes, so a "still working"
    reannounce can say "running pytest" instead of staying silent.
    Skips wrapper shells -- see shell_child_activity().

    Kept as a named function for the same seam reason as its sibling.
    """
    return shell_child_activity(procs)[1]


# Claude Code's Bash tool runs each command in a wrapper shell that is a
# DIRECT child of `claude` and lives for the whole command (confirmed live):
#   <shell> -c 'source ~/.claude/shell-snapshots/snapshot-... && ...
#              && eval '<CMD>' < /dev/null && pwd -P >| ...'
# Either marker identifies it; see observer._EVAL_RE for the eval shape.
_CLAUDE_SHELL_SNAPSHOT_MARKER = "/shell-snapshots/snapshot-"
_CLAUDE_EVAL_MARKERS = ("eval '", "< /dev/null")


def _is_claude_bash_tool_wrapper(cmdline: list[str]) -> bool:
    script = " ".join(cmdline[1:])
    return (_CLAUDE_SHELL_SNAPSHOT_MARKER in script
            or all(m in script for m in _CLAUDE_EVAL_MARKERS))


def claude_newest_tool_shell_start(procs) -> float | None:
    """Start time of the newest Bash-tool call still running under the given
    `claude` processes, or None if there is none (or it cannot be read).

    Self-heal's evidence that a pending prompt was answered (2026-09-30): a
    tool call that STARTED after the prompt was raised -- Claude is blocked
    at the prompt until it is answered. Only direct-child wrapper shells
    carrying the Bash-tool signature count, which rules out everything that
    is merely new-looking: grandchildren of an older tool call (a background
    loop's `sleep`, a forked subshell -- which carries its parent's exact
    argv), periodically re-spawned helpers (caffeinate), MCP servers, and
    hooks run via `sh -c`.

    NOT attributable on its own: a subagent's Bash is ALSO a direct child of
    the parent `claude`, so self-heal vets this evidence against the
    session's helper activity (claude_session_newest_helper_write,
    SELF_HEAL_HELPER_QUIET_SEC) before citing it.

    Accepted limitation (round 2, 2026-09-30 review P1-1): only Bash leaves
    this evidence. An approved NON-Bash tool (an MCP call, Task/Agent,
    WebFetch) runs in-process: no wrapper shell, and no transcript entry
    until its result -- and no hook fires when a prompt is APPROVED, only
    when the tool finishes (PostToolUse / PostToolUseFailure) or is denied.
    So after approving one, the wave (approval_needed takes prime over the
    cascade) stays until that tool's PostToolUse, even if it runs for
    minutes; before 2026-09-30 working/thinking cleared it after
    SELF_HEAL_MIN_FLAG_AGE_SEC. Kept deliberately: every signal that could
    mark it (activity, streaming, input events) also occurs while Claude is
    blocked at the prompt -- the very bug this fixes -- and a stuck wave
    during a slow approved call is the safe direction.

    Cost: one non-recursive children() per process, plus name(), and
    cmdline() for wrapper shells only. psutil has no native ppid_map on
    macOS, so children() still reads every pid's ppid -- measured ~11 ms
    with ~470 processes, the same as the detector's per-tick tree walk.
    Self-heal therefore calls it only while a flag is pending past
    SELF_HEAL_MIN_FLAG_AGE_SEC during working/thinking with one `claude`
    alive, and then at most once per SELF_HEAL_EVIDENCE_REFRESH_SEC (see
    StateMachine._self_heal_tool_start) -- that window can last as long as
    the prompt stays unanswered. Reads the cmdline only to test for the two
    markers above; nothing is stored or logged. Best-effort: any failure
    means "no evidence" (never heal on a guess)."""
    newest: float | None = None
    for p in procs:
        try:
            children = p.children()
        except Exception:
            continue
        for ch in children:
            try:
                if (ch.name() or "").lower() not in SHELL_WRAPPER_NAMES:
                    continue
                if not _is_claude_bash_tool_wrapper(ch.cmdline()):
                    continue
                started = float(ch.create_time())
            except Exception:
                continue
            if newest is None or started > newest:
                newest = started
    return newest


def claude_session_newest_helper_write(session_id: str) -> float | None:
    """Newest mtime of this session's subagent transcripts
    (<CLAUDE_PROJECTS_DIR>/<enc>/<session_id>/subagents/agent-*.jsonl, the
    layout ClaudeCodeDetector globs), None if it has none, or +inf if they
    could not be read.

    Round 2 (2026-09-30 review P1-2): a helper writes its tool_use entry
    before its Bash starts, so a helper that owns a Bash call newer than a
    flag wrote its transcript no earlier than (tool start - the PreToolUse
    gap); see SELF_HEAL_HELPER_QUIET_SEC. Unlike the process evidence,
    failure here must BLOCK a heal ("could not tell" is not "no helper"):
    only a missing dir means no helpers. Assumes helpers keep that layout
    (confirmed live, 2.1.282-2.1.284); a helper transcript stored elsewhere
    would go unseen, as before round 2.

    Cost: one scandir of the projects root plus a failed scandir per project
    dir, and one stat per helper transcript of this session. Called only by
    self-heal once it already holds new-tool-call evidence, and throttled
    with it (StateMachine._self_heal_helper_write). Paths and mtimes only --
    no transcript is opened."""
    newest: float | None = None
    try:
        with os.scandir(CLAUDE_PROJECTS_DIR) as projects:
            for enc in projects:
                sub = os.path.join(enc.path, session_id, "subagents")
                try:
                    it = os.scandir(sub)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                with it:
                    for e in it:
                        if not (e.name.startswith("agent-")
                                and e.name.endswith(".jsonl")):
                            continue
                        try:
                            m = e.stat().st_mtime
                        except FileNotFoundError:
                            continue
                        newest = m if newest is None else max(newest, m)
    except FileNotFoundError:
        return newest
    except OSError:
        return float("inf")
    return newest


class StateMachine:
    """
    Computes the pet's emotional state each tick by querying a list of
    pluggable detectors (ClaudeCode, Codex, Git, Terminal, IDE -- see
    detectors.py).

    Priority cascade: sleeping > celebrating > grooving > working >
    thinking > idle. Claude Code / Codex are promoted into the rich
    working/thinking cascade; other detectors fire celebrating/grooving/
    thinking via the generic OR fallback at the bottom of the cascade.
    approval_needed (Claude Code's Notification hook) can override any
    of the above -- see that block below.
    """

    # Settings file path (centralised so tests can monkey-patch).
    _SETTINGS_FILE = STATE_DIR / "settings.json"

    def __init__(self, detectors: list | None = None, *,
                 idle_seconds_fn: Callable[[], float] | None = None) -> None:
        self._idle_seconds_fn = idle_seconds_fn
        # Track whether caller explicitly supplied detectors. If they did,
        # we never hot-reload (caller controls the list). If they didn't,
        # we own the list and pick up settings.json changes at runtime.
        self._owns_detectors = detectors is None
        self._settings_mtime: float = 0.0
        if detectors is None:
            settings = self._load_settings()
            from .detectors import build_detectors as _bd
            detectors = _bd(settings)
        self.detectors = list(detectors)
        self._refresh_detector_refs()

    # --- Settings load + hot-reload ----------------------------------
    def _load_settings(self) -> dict:
        """Read settings.json, update tracked mtime. Empty dict on error."""
        try:
            st = self._SETTINGS_FILE.stat()
            self._settings_mtime = st.st_mtime
            return json.loads(self._SETTINGS_FILE.read_text())
        except (OSError, ValueError):
            self._settings_mtime = 0.0
            return {}

    def _maybe_reload_settings(self) -> None:
        """Hot-reload detectors if settings.json mtime changed.

        Called at the top of compute() every tick (~800ms). Cheap: one
        stat() syscall. Only rebuilds if we own the detector list
        (i.e. caller didn't pass one explicitly -- test contexts and
        custom embeddings keep their immutable list)."""
        if not self._owns_detectors:
            return
        try:
            mtime = self._SETTINGS_FILE.stat().st_mtime
        except OSError:
            return
        if mtime == self._settings_mtime:
            return
        # Settings changed -- rebuild detectors.
        settings = self._load_settings()
        from .detectors import build_detectors as _bd
        new_detectors = _bd(settings)
        self.detectors = list(new_detectors)
        self._refresh_detector_refs()
        enabled_names = [d.name for d in self.detectors if d.enabled]
        log.info("settings.json changed -- detectors reloaded: %s", enabled_names)

    def _refresh_detector_refs(self) -> None:
        """Re-point the Claude-Code/Codex detector caches after a detector
        list swap. Both feed the same rich working/thinking cascade in
        _compute_inner (see claude-code-detector and codex-detector design
        docs), which reads them on every tick and should not have to walk
        self.detectors to find them.

        Pink-2026-09-04: a _git_detector ref was cached here too, solely so
        PetApi.update() could pass live git-activity into the LLM-bubble
        context. That enrichment layer is gone; the GitDetector itself still
        runs as a normal member of self.detectors."""
        self._claude_detector = next(
            (d for d in self.detectors if d.name == "claude_code"), None
        )
        self._codex_detector = next(
            (d for d in self.detectors if d.name == "codex"), None
        )
        # Sticky celebrate window (post-CPU-drop)
        self.celebrate_until = 0.0
        # Pink-2026-09-01, per-turn latches. See claude_turn_in_flight().
        # _turn_was_active gives the rising/falling edges of a turn;
        # _celebrated_this_turn stops branch 3 demoting a celebration to
        # grooving on the same turn's Stop; _pending_celebrate_name holds a
        # mid-turn git celebrate until the turn actually ends.
        self._turn_was_active: bool = False
        self._celebrated_this_turn: bool = False
        self._pending_celebrate_name: str | None = None
        self._celebrate_reason: str | None = None
        # post-e2e-polish 2026-06-27 Fix 7: sticky working window.
        # Hold "working" for working_hold_sec between tool calls
        # so Squid does not flicker to "thinking" in LLM-gen gaps.
        self.working_hold_until = 0.0
        # Keep the exact owner that caused the working stretch available
        # through the short hold after its shell child exits. Without this,
        # a double-click during that generation gap can lose provenance and
        # return no destination even though the agent is still active.
        self._working_focus_target: dict | None = None
        self._work_seconds: float = 0.0
        self._work_clock_last_at: float | None = None
        self._work_session_open: bool = False
        self._work_clock_billable: bool = False
        self._work_signal_agents: frozenset[str] = frozenset()
        self._approval_pending_agents: frozenset[str] = frozenset()
        # Pink-2026-09-04: awake hold. A wake -- poke, sprint, or the
        # 15-min periodic auto-wake -- used to live entirely in PetApi
        # (wake_trigger_seq + user_wake_until), which only the frontend
        # mood layer reads. The cascade below never heard about it, so it
        # kept answering "sleeping" right through the awake window: the JS
        # played stretch.png for 1.5s and then restored the sprite for the
        # CURRENT state, which was still sleeping. She stretched and went
        # straight back to sleep, and nothing that keys off state ran
        # either (RoutineController gates its walk/look lap on
        # state == "idle"). Suppressing the sleeping branch for the length
        # of the hold puts one clock in charge, so every layer agrees.
        self.awake_hold_until: float = 0.0
        # Agent-idle tracking: clock starts whenever state enters "idle".
        # Independent of macOS HID activity -- you can keep typing in Slack
        # and this clock still ticks up. Surfaced as
        # PetState.agent_idle_seconds.
        self._agent_idle_since: float = 0.0
        self._last_state: str = ""
        # v0.2.1 -- "your turn" alert latch. Fires once per approval_needed
        # episode (see the approval-needed block in compute()).
        self._approval_alert_fired: bool = False
        self._approval_alert_at: float = 0.0
        # Round 3: flag mtime per Claude session as of the last alert. An
        # advance past it (a new prompt added to a flag that never went away)
        # fires a fresh alert; see _CLAUDE_SESSION_FLAG_MTIME.
        self._approval_alert_mtimes: dict[str, float] = {}
        # 2026-09-30: (read_at, tool_start, {sid: newest helper write}) --
        # the throttled self-heal evidence; see SELF_HEAL_EVIDENCE_REFRESH_SEC.
        # The helper reads are dropped with the process read they vet.
        self._self_heal_evidence: tuple[
            float, float | None, dict[str, float | None]] | None = None


    _AGENT_ACTIVE_STATES = frozenset({
        "thinking", "working", "grooving", "celebrating", "concerned"
    })

    def hold_awake_until(self, timestamp: float) -> None:
        """Suppress the sleeping branch until `timestamp` (epoch seconds).

        Called by PetApi._wake(), the shared helper behind poke, sprint and
        the periodic auto-wake. Takes the LATER of the current hold and the
        new one so a 60s poke landing inside a 180s auto-wake window extends
        nothing and cuts nothing short.
        """
        self.awake_hold_until = max(self.awake_hold_until, timestamp)

    def compute(self, *, notify: bool = True,
                sweep_surfaces: bool = True) -> PetState:
        """Run the cascade, then layer in agent_idle_seconds tracking.

        Hot-reloads detectors from settings.json if the file changed
        since the last tick (only when this StateMachine owns its
        detector list -- explicit lists passed in stay immutable).

        notify=False skips firing the real OS approval notification --
        for read-only diagnostic callers (squid why) that need to call
        compute() to prime detector caches without causing side effects.

        sweep_surfaces=False is the same structural opt-out for the
        claude_session_surface/ stale sweep: the snapshot still reports only
        live entries, but nothing is unlinked. The daemon's own tick keeps the
        default and does the sweeping.
        """
        self._maybe_reload_settings()
        st = self._compute_inner()
        now = time.time()
        self._track_agent_idle(st, now)
        # Prune tty entries crashed sessions leaked -- this dir is read only by
        # exact key, never listed, so it has no read-time prune of its own.
        sweep_stale_session_ttys(now)
        # Which surface each Claude session is on (one listdir; reads only on
        # change), for state.json and `squid why`. Sweeps its own stale entries
        # unless a read-only caller opted out.
        st.claude_surfaces = claude_session_surfaces(now, sweep=sweep_surfaces)

        # Approval-needed is layered on AFTER the cascade, from Claude Code's
        # and Codex's own hook-written flag files. It OVERRIDES whatever the
        # cascade picked -- it is the only state that REQUIRES Pink to act.
        # Aggregate activity cannot prove which permission/question resolved.
        # Only the correlated hook lifecycle, snooze, or expiry may clear waits.
        awaiting_sessions_raw = claude_sessions_awaiting_input()
        awaiting_sessions_raw = self._self_heal_stale_claude_flags(
            st, now, awaiting_sessions_raw)
        self._apply_failure_override(st, now)
        self._apply_approval_override(
            st, now, awaiting_sessions_raw, notify=notify)
        self._apply_force_state_override(st)
        self._update_work_clock(st, now)
        return st

    # ── compute() helpers (extracted for readability + unit testing) ──
    def _track_agent_idle(self, st: PetState, now: float) -> None:
        """Maintain agent_idle_seconds -- seconds since the machine last left
        an active state, independent of macOS HID activity (the frontend's
        drowsy-entry logic reads it every tick).

        Also latches self._last_state to the CASCADE state -- deliberately
        here, before the approval override runs, so next tick's idle clock
        keys off real agent activity rather than the approval_needed override.
        """
        agent_active_now = st.state in self._AGENT_ACTIVE_STATES
        agent_active_prev = self._last_state in self._AGENT_ACTIVE_STATES
        if not agent_active_now:
            if agent_active_prev or self._agent_idle_since == 0.0:
                self._agent_idle_since = now
            st.agent_idle_seconds = round(now - self._agent_idle_since, 1)
        else:
            st.agent_idle_seconds = 0.0
            self._agent_idle_since = 0.0
        self._last_state = st.state

    def _update_work_clock(self, st: PetState, now: float) -> None:
        """Accumulate active Claude/Codex wall time, pausing for approval.

        The previous sample owns the interval that just elapsed. This avoids
        charging an approval wait when the next sample sees that approval has
        cleared, and also avoids losing the work interval when a wait starts.
        Raw pending approval markers pause only their own agent, so a second
        concurrent agent can continue contributing time.
        """
        previous = self._work_clock_last_at
        self._work_clock_last_at = now
        pending = self._approval_pending_agents
        billable = bool(self._work_signal_agents - pending)
        if previous is None:
            self._work_session_open = billable
            self._work_clock_billable = billable
            st.work_seconds = self._work_seconds
            return
        delta = max(0.0, now - previous)
        if self._work_clock_billable and self._work_session_open:
            self._work_seconds += delta
        if billable:
            self._work_session_open = True
        elif pending and self._work_session_open:
            # Preserve the accumulated session while an approval is pending,
            # even after its agent's active-turn signal goes quiet.
            pass
        else:
            self._work_session_open = False
            self._work_seconds = 0.0
        self._work_clock_billable = billable
        st.work_seconds = round(self._work_seconds, 3)

    def _self_heal_stale_claude_flags(
        self, st: PetState, now: float, awaiting_sessions_raw: list
    ) -> list:
        """Clear a Claude Code awaiting-input flag that a hook failed to clear,
        returning the (possibly re-scanned) awaiting list."""
        # ── STALE-FLAG SELF-HEAL ─────────────────────────────────────
        # Pink-2026-08-27, real bug caught via live use: Claude Code's
        # Notification hook fires permission_prompt and we
        # latch a flag file, but if Claude resumes work WITHOUT the user
        # submitting a fresh top-level prompt (approval granted some
        # other way, auto-mode proceeding on its own, a multi-step
        # agentic task continuing unattended), UserPromptSubmit/
        # SessionEnd never fires to clear it -- the flag (and the wave +
        # OS notification) stays stuck showing "your turn" even while
        # you're actively watching it work.
        #
        # Self-heal: our OWN independently-verified activity signal
        # (st.state == working/thinking -- nothing to do with the hook)
        # gates it. Coarse -- aggregate across all Claude Code processes,
        # not per-session, since the hook payload carries no PID to
        # disambiguate which session is the one now active -- but far
        # better than trusting a hook event that may simply never fire.
        #
        # Pink-2026-08-30: that coarseness has a real failure mode with
        # multiple concurrent Claude Code sessions -- caught live: session
        # A asked for a decision and was genuinely waiting, but session B
        # (a different window, actively being used) was "working", so
        # self-heal cleared session A's flag before approval_needed ever
        # got a chance to fire (attention_needed should take PRIME, not
        # get silently eaten). With 2+ processes alive there's no way to
        # tell whose activity resolved whose wait, so self-heal now only
        # runs when at most one Claude Code process is alive -- the exact
        # single-session case ("you're actively watching it work",
        # singular) it was designed for.
        #
        # 2026-09-30: "working/thinking" alone is NOT proof either --
        # caught live twice in one day. A long turn had earlier background
        # tool calls still running (detached test runs, `while kill -0 ...;
        # do sleep` wait loops); they kept the cascade on "working" ("shell
        # child active (claude_code)") while Claude sat blocked at a
        # permission prompt / AskUserQuestion, so the flag was deleted
        # SELF_HEAL_MIN_FLAG_AGE_SEC after it was raised: one OS alert,
        # then no wave (the hook log's next PostToolUse found "no flag"
        # although no hook had cleared it). Streaming is no better: a
        # background subagent keeps writing its transcript while the parent
        # is blocked. Evidence must be NEWER than the flag and imply the
        # wait ended: a Bash-tool call that STARTED after the flag's mtime
        # (claude_newest_tool_shell_start) -- Claude cannot start one while
        # blocked at the prompt. That still covers the case self-heal was
        # built for, an approved long-running command whose PostToolUse has
        # not fired yet; the hook's own PostToolUse / PostToolUseFailure /
        # PermissionDenied / Stop / UserPromptSubmit clears cover the rest.
        #
        # Round 2 (review P1-2): a helper's Bash is ALSO a direct child of
        # the parent `claude`, so a background subagent starting a command
        # after the parent's prompt looked like that proof. The evidence is
        # now discounted whenever one of the session's subagent transcripts
        # was written since flag mtime - SELF_HEAL_HELPER_QUIET_SEC (a
        # helper writes its tool_use before its Bash starts): a session with
        # a recently active helper gets no Bash self-heal, and its flag
        # waits for the hook's own clears -- the safe direction. Accepted
        # limitation (P1-1): an approved NON-Bash tool leaves no evidence;
        # see claude_newest_tool_shell_start.
        #
        # The evidence (a full process-table read on macOS, ~11 ms) is
        # fetched lazily, at most once a tick and once per
        # SELF_HEAL_EVIDENCE_REFRESH_SEC, and only when some flag is past
        # the too-fresh guard -- never on the common path (nothing
        # awaiting, or not working/thinking).
        if (st.state in ("working", "thinking") and awaiting_sessions_raw):
            procs = find_claude_code_processes()
            if len(procs) > 1:
                return awaiting_sessions_raw
            healed: set[str] = set()
            tool_start: float | None = None
            evidence_read = False
            try:
                for sid in awaiting_sessions_raw:
                    path = os.path.join(CLAUDE_AWAITING_INPUT_DIR, sid)
                    try:
                        mtime = os.stat(path).st_mtime
                    except OSError:
                        continue
                    if now - mtime < SELF_HEAL_MIN_FLAG_AGE_SEC:
                        continue  # too fresh -- let it be seen at least once
                    if not evidence_read:
                        tool_start = self._self_heal_tool_start(procs, now)
                        evidence_read = True
                    if tool_start is None or tool_start <= mtime:
                        continue  # nothing started since the prompt was raised
                    helper_write = self._self_heal_helper_write(sid)
                    if (helper_write is not None and helper_write
                            >= mtime - SELF_HEAL_HELPER_QUIET_SEC):
                        continue  # the new tool call may be a helper's
                    if _self_heal_unlink_single_owner_flag(
                            path, now, evidence_after=tool_start,
                            helper_write=helper_write):
                        _CLAUDE_SESSION_FLAG_FIRST_SEEN.pop(sid, None)
                        healed.add(sid)
            except Exception:
                pass
            if healed:
                awaiting_sessions_raw = [
                    s for s in awaiting_sessions_raw if s not in healed]
        return awaiting_sessions_raw

    def _self_heal_tool_start(self, procs, now: float) -> float | None:
        """claude_newest_tool_shell_start, re-read at most once per
        SELF_HEAL_EVIDENCE_REFRESH_SEC. A cached value can only be OLDER
        than the truth (a tool call started since is missed until the next
        read), so the worst case is a later heal, never a wrong one: it is
        still compared against each flag's current mtime, here and again
        under the hook's lock."""
        cached = self._self_heal_evidence
        if (cached is not None
                and 0.0 <= now - cached[0] < SELF_HEAL_EVIDENCE_REFRESH_SEC):
            return cached[1]
        tool_start = claude_newest_tool_shell_start(procs)
        self._self_heal_evidence = (now, tool_start, {})
        return tool_start

    def _self_heal_helper_write(self, sid: str) -> float | None:
        """claude_session_newest_helper_write for `sid`, cached alongside the
        CURRENT process read and read only after it (call
        _self_heal_tool_start first). That order is load-bearing: every Bash
        in the process snapshot had already written its tool_use when the
        snapshot was taken, so a helper read taken later sees it. A stale
        helper read is the UNSAFE direction (it can miss a helper), which is
        why it never outlives the process read it vets."""
        cached = self._self_heal_evidence
        if cached is None:
            return float("inf")  # no process read to vet: never heal
        helpers = cached[2]
        if sid not in helpers:
            helpers[sid] = claude_session_newest_helper_write(sid)
        return helpers[sid]

    def _claude_alert_rearmed(self, awaiting_sessions: list[str]) -> bool:
        """True if a Claude session already covered by the current alert has
        had its flag mtime advance since (a new prompt added). Sessions first
        seen while latched are recorded, not alerted (unchanged behaviour)."""
        rearmed = False
        for sid in awaiting_sessions:
            mtime = _CLAUDE_SESSION_FLAG_MTIME.get(sid)
            if mtime is None:
                continue
            seen = self._approval_alert_mtimes.get(sid)
            if seen is None:
                self._approval_alert_mtimes[sid] = mtime
            elif mtime > seen:
                rearmed = True
        return rearmed

    def _apply_approval_override(
        self, st: PetState, now: float, awaiting_sessions_raw: list,
        *, notify: bool,
    ) -> None:
        """Override the cascade with approval_needed when a Claude Code or
        Codex session is awaiting input (from the hook-written flag files),
        firing the OS notification once per episode. approval_needed wins over
        whatever the cascade picked because it is the only state that REQUIRES
        Pink to act."""
        # ── APPROVAL-NEEDED ALERT ──────────────────────────────────
        # DIRECT signal: Claude Code's own Notification hook (scripts/
        # claude_pet_hook.py) writes ~/.squid-pet/claude_awaiting_input/
        # <session_id> when a session is asking for input RIGHT NOW.
        # Codex lifecycle hooks contribute independent request markers below.
        # No CPU guessing; other sessions working cannot clear these waits.
        try:
            from . import config as _cfg
            _enabled = bool(_cfg.get("approval_alert_enabled", True))
            _sound = str(_cfg.get("approval_alert_sound", "Glass") or "")
            _text = str(_cfg.get("approval_alert_text", "your turn"))
        except Exception:
            _enabled, _sound, _text = True, "Glass", "your turn"

        # Pause accounting from the raw hook markers, independently of the
        # notification eligibility/snooze policy below. A user may dismiss
        # the wave while the underlying permission request is still pending.
        codex_waits_raw = codex_requests_awaiting_input()
        pending_agents = set()
        if awaiting_sessions_raw:
            pending_agents.add("claude")
        if codex_waits_raw:
            pending_agents.add("codex")
        self._approval_pending_agents = frozenset(pending_agents)

        # Pink-2026-08-26: no engagement gate needed (see
        # filter_eligible_claude_sessions's docstring for why).
        awaiting_sessions = filter_eligible_claude_sessions(
            awaiting_sessions_raw if _enabled else []
        )
        codex_waits = filter_eligible_codex_requests(
            codex_waits_raw if _enabled else [])
        fired_reason: str | None = None
        if awaiting_sessions:
            fired_reason = ("awaiting_input flag from Claude Code session(s) "
                            + ",".join(awaiting_sessions))

        if codex_waits:
            codex_reason = f"Codex awaiting input ({len(codex_waits)} request(s))"
            fired_reason = ((fired_reason + "; ") if fired_reason else "") + codex_reason

        if fired_reason is not None:
            # OVERRIDE whatever the cascade picked. approval_needed is
            # the only state that REQUIRES Pink to act, so it wins.
            st.state = "approval_needed"
            st.message = _text
            st.state_reason = fired_reason
            st.focus_target = {"agent": "claude"}
            if codex_waits:
                try:
                    request = max(codex_waits, key=lambda name: os.stat(os.path.join(CODEX_AWAITING_INPUT_DIR, name)).st_mtime)
                    st.focus_target = {"agent": "codex", "request": request}
                except OSError:
                    st.focus_target = None
            # Fire OS notification ONCE per idle cycle -- or again when a
            # new prompt is added to a flag that never went away (round 3).
            rearmed = self._claude_alert_rearmed(awaiting_sessions)
            if not self._approval_alert_fired or rearmed:
                self._approval_alert_fired = True
                self._approval_alert_at = now
                self._approval_alert_mtimes = {
                    sid: _CLAUDE_SESSION_FLAG_MTIME[sid]
                    for sid in awaiting_sessions
                    if sid in _CLAUDE_SESSION_FLAG_MTIME}
                _sound_label = _sound if _sound else "off"
                log.info("approval alert fired (%s, sound=%s)", fired_reason, _sound_label)
                if notify:
                    token = object()
                    self._approval_notification_token = token
                    claude_episode = set(awaiting_sessions)
                    codex_episode = set(codex_waits)

                    def still_pending() -> bool:
                        # Re-read direct signals before dispatch, not a stale state snapshot.
                        return (self._approval_notification_token is token and bool(
                            claude_episode.intersection(claude_sessions_awaiting_input())
                            or codex_episode.intersection(codex_requests_awaiting_input())))

                    if codex_waits:
                        source = "Claude Code and Codex" if awaiting_sessions else "Codex"
                        _fire_approval_notification(_text, _sound, source_label=source,
                                                    still_pending=still_pending)
                    else:
                        _fire_approval_notification(_text, _sound, still_pending=still_pending)
        else:
            # No alert is fired this tick. Reset the OS-notification latch
            # so the next genuine alert (after Pink replies + new response)
            # gets a fresh ping.
            self._approval_alert_fired = False
            self._approval_notification_token = None
            self._approval_alert_mtimes = {}

    def _apply_failure_override(self, st: PetState, now: float) -> None:
        # ── CONCERNED OVERRIDE (Pink-2026-09-16) ─────────────────────
        # Claude Code's StopFailure hook reported the current turn ended on
        # an API error (usage/rate limit, overload, auth/billing, ...).
        # Layer "concerned" over whatever the cascade picked, from the
        # hook-written flag file -- the same override shape as
        # approval_needed, and applied JUST BEFORE it so a genuine pending
        # approval still wins (an errored turn and a pending permission
        # prompt are near-mutually-exclusive, but approval stays the prime
        # "act now" state). Never inferred from silence: only a real
        # StopFailure flag or explicit Codex failed-turn row reaches here.
        # A dblclick "I saw it" (acknowledge_concern -> dismiss_concern)
        # snoozes this override for CONCERN_DISMISS_SEC.
        if now < _concern_dismissed_until:
            return
        claude_hit = claude_freshest_failure_with_session(now)
        error_type = claude_hit[0] if claude_hit else None
        source = "claude StopFailure"
        # Pink-2026-09-24: name the source of the concern so take-me-there
        # follows THIS override rather than inheriting the underlying state's
        # target (e.g. a Codex working owner) and raising the wrong window.
        # Carry the EXACT failing session id, so a second session failing
        # before the double-click cannot move focus to its newer flag.
        focus_target: dict | None = (
            {"agent": "claude", "session": claude_hit[1]} if claude_hit
            else {"agent": "claude"})
        # Preserve Claude priority; only consult Codex when its detector is
        # enabled. The process may already have exited after the failure.
        if (error_type is None and self._codex_detector is not None
                and getattr(self._codex_detector, "enabled", False)):
            error_type = codex_freshest_failure(now)
            source = "codex failed turn"
            # A Codex failed-turn row carries no reliable process owner, so
            # there is no session to raise and we never guess a window. When
            # no Codex process is running the run was headless (`codex exec`)
            # or has exited: mark it so take-me-there can say no window
            # exists. While an interactive Codex (`codex`/`codex-tui`) is
            # running it may own a window, so that stays a silent no-op --
            # which also means a headless failure next to an open interactive
            # session is not reported (the row cannot say which process
            # failed). Reads the detector's existing flag; no new scan.
            focus_target = (
                None if getattr(self._codex_detector, "codex_running", False)
                else {"agent": "codex", "no_window": True})
        if error_type is None:
            return
        reason, severity = concern_for_error_type(error_type)
        st.state = "concerned"
        st.concern_reason = reason
        st.concern_severity = severity
        short = _CONCERN_SHORT_BY_ERROR_TYPE.get(
            error_type, _CONCERN_SHORT_FALLBACK)
        st.concern_bubble = f"{'Claude' if claude_hit else 'Codex'}: {short}"
        st.state_reason = f"{source} ({error_type})"
        st.message = f"⚠️ {reason}"
        st.focus_target = focus_target

    def _apply_force_state_override(self, st: PetState) -> None:
        # ── FORCE-STATE OVERRIDE (test/demo) ─────────────────────────
        # If ~/.squid-pet/force_state exists with a non-empty state name,
        # use it directly. Lets Pink test any state visually or take demo
        # screenshots without waiting for natural triggers. Remove the
        # file (or write empty) to resume normal computation. Highest
        # priority -- overrides every other branch including approval.
        try:
            from pathlib import Path as _P
            _force_file = _P.home() / ".squid-pet" / "force_state"
            if _force_file.exists():
                _forced = _force_file.read_text().strip()
                if _forced:
                    st.state = _forced
                    st.focus_target = None
                    st.state_reason = "force_state override (" + _forced + ")"
        except Exception:
            pass

    def _other_detectors(self):
        """Iterator over detectors excluding ClaudeCode and Codex (both
        are promoted into the rich branch-4 cascade below instead of the
        flat OR-fallback -- excluding them here avoids double counting),
        and excluding disabled detectors."""
        return (d for d in self.detectors
                if d.name not in ("claude_code", "codex")
                and d.enabled)

    def _compute_inner(self) -> PetState:
        now = time.time()

        claude = self._claude_detector
        # Trigger one scan if we have a Claude Code detector (populates
        # claude_code_running for the state.json schema); see
        # claude-code-detector design.md for why this detector is
        # promoted into the rich cascade instead of the flat generic
        # OR-fallback.
        if claude is not None and claude.enabled:
            _ = claude.is_busy(now)
            claude_running = claude.claude_code_running
            claude_shell_active = claude.shell_active
            claude_file_active = claude.file_active
            claude_streaming = claude.streaming
            # Seconds since Claude last wrote its transcript (inf if none).
            # Used only to tell "thinking some more" from a stalled turn in
            # branch 4c -- see the usage-limit note there.
            claude_transcript_age = claude.transcript_age
            # Pink-2026-08-27f: was claude.is_celebrating(now) -- the
            # detector's own busy->idle heuristic edge (shell/file/
            # transcript-mtime activity dropping). Replaced with the
            # real Stop-hook signal (claude_sessions_just_finished()):
            # the heuristic fired on any >20s gap with no tool call, a
            # normal mid-task reasoning stretch, not a real completion --
            # confirmed live as a false "finished with claude!" bubble
            # while Claude was still actively working. Stop fires
            # exactly when Claude finishes responding and hands control
            # back, same fix pattern as the approval_needed migration off
            # CPU heuristics onto the Notification hook.
            #
            # Pink-2026-08-30: Stop fires identically on every turn, mid-
            # task or truly final (confirmed live via claude_hook.log --
            # this very session's Stop flag rewrote a dozen+ times across
            # one long conversation), so raw freshness alone can't tell
            # "made progress" from "actually done" -- and neither can a
            # settle-window timer on it (ordinary reply latency covers
            # both cases identically; confirmed live as a second false
            # positive). claude_finished_age just drives GROOVING now;
            # CELEBRATING requires the separate explicit
            # claude_task_complete signal -- see branches 2/3.
            claude_finished_age = claude_finished_freshest_age(now)
        else:
            claude_running = False
            claude_shell_active = False
            claude_file_active = False
            claude_streaming = False
            claude_transcript_age = float("inf")
            claude_finished_age = None

        codex = self._codex_detector
        # Same pattern as the Claude Code block -- see codex-detector
        # design.md.
        if codex is not None and codex.enabled:
            _ = codex.is_busy(now)
            codex_running = codex.codex_running
            codex_shell_active = codex.shell_active
            codex_file_active = codex.file_active
            codex_streaming = codex.streaming
            codex_celebrating = codex.is_celebrating(now)
        else:
            codex_running = False
            codex_shell_active = False
            codex_file_active = False
            codex_streaming = False
            codex_celebrating = False

        from .codex_approvals import digest
        from .codex_turns import active_turns
        codex_turn_records = active_turns(now) if codex_running else []
        codex_turn_active = bool(codex_turn_records)
        turn_in_flight = claude_turn_in_flight(now)
        try:
            from . import config as _work_cfg
            _turn_stall = float(_work_cfg.get(
                "turn_stall_sec", TURN_STALL_SEC_DEFAULT))
        except Exception:
            _turn_stall = TURN_STALL_SEC_DEFAULT
        # A turn marker is useful evidence only while its owning detector is
        # enabled/running and its transcript heartbeat is still inside the
        # same stall boundary used by the visible thinking branch. This keeps
        # usage-limit and exited-session markers from accruing work forever.
        claude_turn_active = bool(
            claude is not None and claude.enabled and claude_running
            and turn_in_flight and claude_transcript_age <= _turn_stall
        )

        def codex_target(record) -> dict | None:
            if not record:
                return None
            return {"agent": "codex", "owner": {"pid": record['pid'], "created": record['created']}}

        def _claude_focus_session() -> str | None:
            # A2 (2026-09-24): the owning session id derived from the live
            # transcript path, so "take me there" can resolve the right tab
            # even when a background subagent is driving the state after the
            # parent's Stop cleared the turn-active flag (which the turn_active
            # signal dir would otherwise have named). For a subagent transcript
            # this is the PARENT session -- see
            # detectors.claude_session_id_from_transcript.
            from .detectors import claude_session_id_from_transcript
            return claude_session_id_from_transcript(
                getattr(claude, 'transcript_path', None))

        def streaming_target() -> dict | None:
            if claude_streaming:
                target: dict = {"agent": "claude"}
                sid = _claude_focus_session()
                if sid:
                    target["session"] = sid
                return target
            path = getattr(codex, 'transcript_path', None)
            matches = [r for r in codex_turn_records if path and r.get('transcript_key') == digest(path)]
            owners = {(r['pid'], r['created']) for r in matches}
            return codex_target(matches[0]) if len(owners) == 1 else None

        def working_target() -> dict | None:
            detector = claude if claude_shell_active else codex if codex_shell_active else None
            owner = getattr(detector, 'shell_owner', None)
            if not owner:
                # A project file write (in-process Edit/Write, or a human
                # editor) is an mtime with no writer identity. A recent
                # transcript write, a sole turn-active session or a sole open
                # helper does not prove who wrote the file, so no target
                # rather than a guess (see _working_reason).
                return None
            # finding 2 (2026-09-24): the shell OWNER is authoritative for a
            # working target -- it is the exact process running the tool
            # subprocess. Deliberately NOT stamped with a transcript-derived
            # session here: the newest transcript can belong to a DIFFERENT
            # session than the one running the shell (session A runs a command
            # while session B has the freshest transcript), and attaching B's
            # session would make focus raise B's tab. The transcript-derived
            # session is only trustworthy where the transcript IS the winning
            # source -- see streaming_target. A helper's Bash runs as a child of
            # the PARENT claude process, so this owner already maps to the right
            # terminal via its parent chain (focus._focus_claude_state).
            return {"agent": "claude" if claude_shell_active else "codex", "owner": dict(owner)}

        # Merged signals feeding branch 4 below.
        #
        # working_evidence_merged covers two kinds of "hard" evidence a
        # tool is actually running: a live subprocess (shell_active,
        # Bash-tool-style calls) and a recent project-file write
        # (file_active, catches in-process Edit/Write/apply_patch calls
        # that never spawn a subprocess -- see ClaudeCodeDetector's
        # docstring for the bug report that motivated this signal).
        any_agent_running = claude_running or codex_running
        working_evidence_merged = (
            claude_shell_active or codex_shell_active
            or claude_file_active or codex_file_active
        )
        streaming_merged = claude_streaming or codex_streaming
        work_signal_agents: set[str] = set()
        if (claude is not None and claude.enabled and claude_running
                and (claude_shell_active or claude_file_active or claude_streaming
                     or claude_turn_active)):
            work_signal_agents.add("claude")
        if (codex is not None and codex.enabled and codex_running
                and (codex_shell_active or codex_file_active or codex_streaming
                     or codex_turn_active)):
            work_signal_agents.add("codex")
        self._work_signal_agents = frozenset(work_signal_agents)

        def _working_reason() -> str:
            """Which agent's hard evidence (shell/file) earns credit in
            state_reason, priority order. Only called once
            working_evidence_merged is already known True."""
            if claude_shell_active:
                return "shell child active (claude_code)"
            if codex_shell_active:
                return "shell child active (codex)"
            # Both detectors observe project mtimes, not the writer's identity.
            # Even with just one agent open, an editor could cause this signal.
            if claude_file_active or codex_file_active:
                return "project file write detected"
            return "shell child active"  # unreachable; keeps mypy/readers happy

        def _streaming_reason() -> str:
            """Which agent's streaming signal earns credit. Only called
            once streaming_merged is already known True."""
            if claude_streaming:
                if (getattr(claude, "subagent_open", False)
                        and claude_transcript_age >= getattr(
                            claude, "STREAMING_STALE_SEC", 20.0)):
                    return "claude helper working"
                return "claude streaming"
            return "codex streaming"

        idle = (self._idle_seconds_fn or macos_idle_seconds)()

        # Other-detector signals (computed lazily to avoid wasted scans
        # when we exit the cascade early).
        other_busy_cache: list[bool | None] = [None]
        other_celebrating_cache: list[tuple[bool, str | None] | None] = [None]
        other_grooving_cache: list[bool | None] = [None]

        def other_busy() -> bool:
            if other_busy_cache[0] is None:
                other_busy_cache[0] = any(
                    d.is_busy(now) for d in self._other_detectors()
                )
            return bool(other_busy_cache[0])

        def other_celebrating() -> bool:
            # Cache holds (fired: bool, name: str|None) once computed --
            # one cell for the whole result instead of two parallel cells
            # that had to be kept in sync.
            if other_celebrating_cache[0] is None:
                fired, name = False, None
                for d in self._other_detectors():
                    if d.is_celebrating(now):
                        fired, name = True, d.name
                        break
                other_celebrating_cache[0] = (fired, name)
            result = other_celebrating_cache[0]
            assert result is not None
            return result[0]

        def other_celebrating_name() -> str | None:
            """Only meaningful after other_celebrating() has actually run
            -- if the CELEBRATING branch's `or` short-circuited before
            reaching it (e.g. a manually-armed celebrate_until), the
            cache is still empty and there's no "other" name to report."""
            cached = other_celebrating_cache[0]
            return cached[1] if cached else None

        def other_grooving() -> bool:
            if other_grooving_cache[0] is None:
                other_grooving_cache[0] = any(
                    d.is_grooving(now) for d in self._other_detectors()
                )
            return bool(other_grooving_cache[0])

        st = PetState(
            idle_seconds=round(idle, 1),
            claude_code_running=claude_running,
            codex_running=codex_running,
            timestamp=now,
        )

        # Sleep is evaluated only after every activity branch below. Otherwise
        # an old idle clock swallows a new turn, recap, Git event, or IDE edit.
        agent_quiet_for = (now - self._agent_idle_since) if self._agent_idle_since else 0.0
        claude_task_complete = claude_task_marked_complete_recently(now)

        # claude_finished_age (set above) can't by itself tell "finished
        # this turn, more coming" from "finished the whole task" -- Stop
        # fires identically either way (confirmed live via
        # claude_hook.log), and no elapsed-silence heuristic on it can
        # either: ordinary reply latency (reading, thinking, typing) is
        # itself almost always longer than any reasonable settle window,
        # so a timer-based promotion just delays the same false-positive
        # rather than fixing it (confirmed live -- "groove then celebrate,
        # duplicated" on nearly every turn). claude_resumed_work (shell/
        # file evidence Claude already started something new since that
        # Stop) still suppresses both beats -- that part was never wrong.
        # Promotion to CELEBRATING now requires claude_task_complete: an
        # explicit marker Claude itself writes (scripts/
        # squid_task_complete.py) only when it judges the whole task, not
        # just this turn, done -- see claude_task_marked_complete_recently.
        claude_resumed_work = working_evidence_merged or codex_streaming
        claude_just_stopped = claude_finished_age is not None and not claude_resumed_work
        claude_grooving_now = claude_just_stopped

        # ── TURN EDGES (Pink-2026-09-01) ─────────────────────────────
        # A turn opening clears the per-turn latches; a turn closing is
        # when anything held for the boundary is released. Doing this here,
        # before any branch runs, means every branch below sees a
        # consistent view of "which turn are we in".
        try:
            from . import config as _cfg2
            _celebrate_hold = float(_cfg2.get(
                "celebrate_hold_sec", CLAUDE_FINISHED_FRESH_SEC_DEFAULT))
        except Exception:
            _celebrate_hold = CLAUDE_FINISHED_FRESH_SEC_DEFAULT
        if turn_in_flight and not self._turn_was_active:
            self._celebrated_this_turn = False
            self._pending_celebrate_name = None
            self._celebrate_reason = None
        elif self._turn_was_active and not turn_in_flight:
            # Turn just ended -- release a celebrate that was held back so
            # it lands WITH the final message instead of 20s ahead of it.
            if self._pending_celebrate_name is not None:
                self.celebrate_until = now + _celebrate_hold
                self._celebrate_reason = (
                    f"{self._pending_celebrate_name} celebrating "
                    f"(held for turn end)"
                )
                self._pending_celebrate_name = None
        self._turn_was_active = turn_in_flight

        # ── 2. CELEBRATING ── real milestones: claude_task_complete (an
        # explicit "whole task done" marker Claude wrote -- see above),
        # codex's own busy->idle edge, any other detector's (e.g. Git's
        # fresh-commit) celebrate signal, or a manually-armed
        # self.celebrate_until (force_state / test hook).
        # GitDetector celebrates when the branch tip sha changes -- the instant
        # a commit lands, which during an agent turn is well before the
        # turn ends. Pink observed her celebrating a commit 20s before the
        # reply appeared, then grooving the moment the answer arrived.
        # Hold it; the turn-edge handler above releases it at Stop.
        # claude_task_complete and codex's own edge are NOT deferred --
        # those already mean "the work is done", not "a file changed".
        _other_celebrates = other_celebrating()
        if (_other_celebrates and turn_in_flight
                and not claude_task_complete and not codex_celebrating):
            self._pending_celebrate_name = other_celebrating_name()
            _other_celebrates = False

        if (
            now < self.celebrate_until
            or claude_task_complete
            or codex_celebrating
            or _other_celebrates
        ):
            st.state = "celebrating"
            if claude_task_complete:
                st.state_reason = "claude celebrating"
                st.focus_target = {"agent": "claude"}
            elif codex_celebrating:
                st.state_reason = "codex celebrating"
            elif _other_celebrates and other_celebrating_name():
                st.state_reason = f"{other_celebrating_name()} celebrating"
            elif self._celebrate_reason:
                st.state_reason = self._celebrate_reason
            else:
                st.state_reason = "celebrating"
            st.message = "🎉 nice!"
            # Latch so this turn's Stop cannot demote her to grooving.
            self._celebrated_this_turn = True
            return st

        # ── 3. GROOVING ── a lighter, per-turn "still making progress"
        # beat. claude_grooving_now (Stop just fired, nothing resumed
        # since -- see above) fires this and ONLY this, no matter how
        # long it's been -- promotion to celebrating requires the
        # separate explicit signal, never elapsed time. Any other
        # detector's is_grooving() also lands here.
        # Not after she already celebrated this turn: grooving is the
        # LIGHTER beat, so firing it on the same turn's Stop is a demotion
        # at the exact moment the work finished -- observed live as
        # CELEBRATING 16:00:25-16:00:45 (the commit) followed immediately
        # by GROOVING at 16:00:45 (the Stop), for one single response.
        if ((claude_grooving_now and not turn_in_flight) or other_grooving()) and (
            not self._celebrated_this_turn and not working_evidence_merged
        ):
            st.state = "grooving"
            st.state_reason = "claude grooving" if claude_grooving_now else "creative burst"
            st.focus_target = {"agent": "claude"} if claude_grooving_now else None
            st.message = "🤸 creative burst"
            return st

        # ── 3b. RECAPPING ── Claude Code's PreCompact hook fired and
        # PostCompact hasn't cleared it yet -- Claude is summarizing its
        # own context, not doing agent work (no tool calls happen during
        # a compaction). Reported as a flavor of "thinking" -- see
        # claude_sessions_recapping()'s module comment -- so it wins over
        # branch 4 below even if stale file-write evidence from just
        # before the compact started is still technically "fresh".
        if claude is not None and claude.enabled and claude_sessions_recapping():
            st.state = "thinking"
            st.state_reason = "claude recapping"
            st.focus_target = {"agent": "claude"}
            st.message = "📝 recapping..."
            return st

        # ── 4. CLAUDE CODE OR CODEX RUNNING -- richer working/thinking
        # cascade. See claude-code-detector and codex-detector design
        # docs for the merge table.
        if any_agent_running:
            # post-e2e-polish 2026-06-27 Fix 7: config-driven hold window
            try:
                from . import config as _cfg
                _work_hold = float(_cfg.get('working_hold_sec', 25))
            except Exception:
                _work_hold = 25.0
            # 4a. WORKING -- actively running tool / shell command, or a
            # project file was just written (catches in-process
            # Edit/Write/apply_patch calls that never spawn a
            # subprocess). Merged across Claude Code and Codex.
            if working_evidence_merged:
                self.working_hold_until = now + _work_hold
                st.state = "working"
                st.state_reason = _working_reason()
                target = working_target()
                if target is not None:
                    self._working_focus_target = target
                else:
                    self._working_focus_target = None
                st.focus_target = target
                st.message = "🛠️ running shell"
                return st
            # 4a-prime: STICKY WORKING -- LLM-gen gap, recent work + still busy.
            if now < self.working_hold_until and (
                streaming_merged or working_evidence_merged
            ):
                st.state = "working"
                st.state_reason = f"working hold ({int(self.working_hold_until - now)}s left)"
                target = streaming_target()
                if target is not None:
                    self._working_focus_target = target
                elif self._last_state != "working":
                    self._working_focus_target = None
                st.focus_target = target or self._working_focus_target
                st.message = "✨ working"
                return st
            # 4b. THINKING -- Claude Code's / Codex's transcript-write-
            # recency signal (their heartbeat equivalent -- see design docs).
            if streaming_merged:
                st.state = "thinking"
                st.state_reason = _streaming_reason()
                st.focus_target = streaming_target()
                st.message = "🤔 thinking"
                return st
            if codex_turn_active:
                st.state = "thinking"
                st.state_reason = "codex turn in flight"
                st.focus_target = codex_target(max(codex_turn_records, key=lambda r: (r['updated'], r['key'])))
                st.message = "🤔 thinking"
                return st
            # 4c. THINKING (turn in flight) -- the hook bracket says Claude
            # is mid-turn even though nothing has been written recently.
            # This is the "thinking some more" case: a long reasoning
            # stretch produces no transcript write at all, so 4b above goes
            # stale and she used to fall through to idle. Ranked last so it
            # only ever decides what would otherwise be idle.
            #
            # Pink-2026-09-15: BUT a turn bracket that has stayed open while
            # the transcript has been SILENT for a long stretch is almost
            # certainly BLOCKED, not thinking -- the classic case is Claude
            # Code hitting a usage limit, which halts the turn WITHOUT firing
            # the Stop hook, so turn_in_flight stayed True (and she stayed
            # "thinking") for up to CLAUDE_TURN_ACTIVE_STALE_SEC (1h). Silent
            # thinking stretches are usually short (<~60s) but a 5-minute gap
            # has been seen mid-work; a usage limit blocks for minutes to
            # hours. Past _turn_stall seconds (default 600s, see
            # TURN_STALL_SEC_DEFAULT) of transcript silence, stop claiming she
            # is thinking and fall through to idle. transcript_age needs no
            # transcript CONTENT -- mtime only, same privacy stance as the
            # rest of the detector.
            # UserPromptSubmit is activity even before the first transcript
            # write. Silence expires relative to that new turn as well.
            if claude_running and turn_in_flight and (
                claude_transcript_age <= _turn_stall
                or claude_turn_in_flight(now, fresh_sec=_turn_stall)
            ):
                st.state = "thinking"
                st.state_reason = "claude turn in flight"
                st.focus_target = {"agent": "claude"}
                st.message = "🤔 thinking"
                return st

        # ── 5. OTHER DETECTORS -- generic busy fallback ──
        if other_busy():
            st.state = "thinking"
            st.state_reason = "non-agent detector busy"
            st.message = "🤔 working"
            return st

        if agent_quiet_for >= IDLE_THRESHOLD_SEC and now >= self.awake_hold_until:
            st.state = "sleeping"
            st.state_reason = f"agents quiet {int(agent_quiet_for // 60)}m"
            st.message = f"💤 idle {int(agent_quiet_for // 60)}m"
            return st

        # ── 6. Default -- idle/watching ──
        st.state = "idle"
        st.state_reason = "no signals"
        st.message = "👀 watching"
        return st


# ────────────────────────────────────────────────────────────────────────
# Writer loop
# ────────────────────────────────────────────────────────────────────────


def _applescript_escape(s: str) -> str:
    """Escape a string for safe interpolation inside an AppleScript
    double-quoted literal. text/sound below come from the user's own
    ~/.squid-pet/config.json (approval_alert_text/approval_alert_sound)
    -- local and not attacker-controlled today, but interpolating them
    unescaped means a stray `"` (or `\\`) in a config value would break
    out of the string and inject arbitrary AppleScript. Escape rather
    than trust the source stays benign forever."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _fire_approval_notification(
    text: str, sound: str, source_label: str = "Claude Code", *,
    still_pending: Callable[[], bool] | None = None,
) -> None:
    """Fire a macOS notification banner in a background thread.

    Revalidates the originating wait before dispatch and fallback. macOS owns
    banner delivery after submission; AppleScript cannot retract that queue.
    Runs off the watcher loop. Silent on failure
    (notification is supplementary; the bubble is the primary signal).

    source_label names which agent is actually waiting (Claude Code or Codex); kept
    as a parameter rather than a hardcoded string so a future agent-
    specific direct signal (e.g. Codex) can reuse this function without
    lying about the source -- Pink-2026-08-26 found a real bug where this
    was hardcoded to the legacy agent's name unconditionally, so a Claude
    Code session firing this alert showed a banner naming an agent that
    was never running.

    Pink-2026-08-27: prefers `terminal-notifier` (if installed) over
    plain `osascript -e 'display notification'`, because the latter has
    NO click-action support -- clicking "Show" just foregrounds whatever
    process ran the AppleScript, which macOS attributes generically to
    Script Editor, opening an empty window (a real, confusing bug caught
    via live use). terminal-notifier's `-activate <bundle-id>` makes
    "Show" bring the actual terminal app hosting Claude Code to the
    front instead. Falls back to the old osascript-only behavior if
    terminal-notifier isn't installed (`brew install terminal-notifier`).
    """
    import shutil
    import subprocess
    import threading

    def valid() -> bool:
        try:
            return still_pending is None or still_pending()
        except Exception:
            return False  # Never send an alert we cannot establish is current.

    def _go():
        if not valid():
            return
        title = "Squid"
        body = source_label + ": " + text
        notifier = shutil.which("terminal-notifier")
        if notifier:
            try:
                bundle_id = (find_terminal_app_bundle_for_claude_code()
                             if source_label == "Claude Code" else None)
            except Exception:
                bundle_id = None
            cmd = [notifier, "-title", title, "-message", body]
            if sound:
                cmd += ["-sound", sound]
            if bundle_id:
                cmd += ["-activate", bundle_id]
            try:
                if not valid():
                    return
                subprocess.run(cmd, timeout=3, capture_output=True)
                return
            except Exception as e:
                log.warning("terminal-notifier failed, falling back to osascript: %s", e)
        try:
            if not valid():
                return
            body_escaped = _applescript_escape(body)
            sound_clause = (
                ' sound name "' + _applescript_escape(sound) + '"' if sound else ""
            )
            script = ('display notification "' + body_escaped + '" with title "'
                      + _applescript_escape(title) + '"' + sound_clause)
            subprocess.run(
                ["osascript", "-e", script],
                timeout=3,
                capture_output=True,
            )
        except Exception as e:
            log.warning("notification fire failed: %s", e)

    threading.Thread(target=_go, daemon=True).start()


def write_state(state: PetState) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2))
    tmp.replace(STATE_FILE)


def run_watcher_loop() -> None:
    """Main watcher loop — runs forever, writes state.json every POLL_INTERVAL_SEC."""
    from .logging_setup import setup_logging
    setup_logging()
    sm = StateMachine()
    log.info("watcher started; state file: %s", STATE_FILE)
    while True:
        try:
            state = sm.compute()
            write_state(state)
        except KeyboardInterrupt:
            raise
        except Exception:
            # A tick failing must never kill the loop -- but capture the
            # traceback so a real regression is diagnosable, not a one-liner.
            log.exception("watcher tick failed")
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    run_watcher_loop()
