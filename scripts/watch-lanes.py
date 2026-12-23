#!/usr/bin/env python3
"""
Cross-platform (macOS + Linux), zero-token event watcher for the `conductor` v2 skill.

Selects the best native OS file-watch backend automatically (zero third-party deps):
  - macOS (Darwin): kernel `select.kqueue()` (KQ_FILTER_VNODE + O_EVTONLY)
  - Linux:          native kernel `inotify` via ctypes (`libc.so.6` + `select.select`)
  - Fallback:       lightweight `stat()` polling (`--backend poll` or if kernel limits hit)

Optionally monitors warm `tmux` worker panes (`--tmux-sessions` or `--from-config`)
so interactive TUI confirmation prompts wake the coordinator immediately instead of stalling.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import fcntl
import glob
import hashlib
import json
import os
import platform
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

# Load sibling conductor_lib cleanly even when invoked under `python3 -I`.
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import conductor_lib as cl  # noqa: E402

# --- Linux inotify constants (standard across Linux x86_64/arm64) ---
IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_NONBLOCK = 0x00000800
IN_CLOEXEC = 0x00080000
IN_WATCH_MASK = (
    IN_MODIFY
    | IN_ATTRIB
    | IN_CLOSE_WRITE
    | IN_MOVED_TO
    | IN_CREATE
    | IN_DELETE
    | IN_DELETE_SELF
    | IN_MOVE_SELF
)
_INOTIFY_EVENT_HDR = struct.Struct("iIII")


def _load_linux_libc() -> Any | None:
    if platform.system() != "Linux":
        return None
    name = ctypes.util.find_library("c") or "libc.so.6"
    try:
        libc = ctypes.CDLL(name, use_errno=True)
        for fn in ("inotify_init1", "inotify_add_watch", "inotify_rm_watch"):
            if not hasattr(libc, fn):
                return None
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_init1.restype = ctypes.c_int
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_add_watch.restype = ctypes.c_int
        libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.inotify_rm_watch.restype = ctypes.c_int
        return libc
    except OSError:
        return None


def detect_best_backend(requested: str = "auto") -> str:
    if requested in ("kqueue", "inotify", "poll"):
        return requested
    sys_name = platform.system()
    if sys_name == "Darwin" and hasattr(select, "kqueue"):
        return "kqueue"
    if sys_name == "Linux" and _load_linux_libc() is not None:
        return "inotify"
    return "poll"


# --- TUI Interactive Confirmation / State Classifier ---

_CODEX_QUEUED_Q_RE = re.compile(
    r"(?:^\s*\?\s+\d+\s+question\b|⇧←\s*to\s*answer)",
    re.MULTILINE,
)
_CODEX_MODAL_RE = re.compile(
    r"(?:enter\s+submit\s+.*skip|›\s*1\.\s+.+\n\s*2\.\s+)",
    re.MULTILINE,
)
_CODEX_APPROVAL_RE = re.compile(
    r"(?:Would you like to run the following command|Press enter to confirm|Approve this (?:command|action)|Allow command\?)",
    re.IGNORECASE,
)
_CLAUDE_PROMPT_RE = re.compile(
    r"(?:Do you want to proceed\?|Do you want to make this edit|Do you want to create |Do you want to overwrite |Allow once|Always allow|Allow for this session|Enter to select.*Esc to cancel|Waiting for permission)",
    re.IGNORECASE,
)
_GENERIC_YN_RE = re.compile(r"\[(?:y/N|Y/n|yes/no)\]\s*$")
_WORKING_RE = re.compile(
    r"(?:•\s*Working\s*\(|•\s*Waiting for background terminal|Proofing…|Thinking…|Running\s+\d+\s+shell\s+command|esc to interrupt)",
    re.IGNORECASE,
)
_QUOTA_LIMIT_RE = re.compile(
    r"(?:"
    r"^\s*(?:└|■|✕|✗|⚠|ERROR:|•\s*Server is busy, reconnecting\b)[^\n]*"
    r"(?:429\s+Too\s+Many\s+Requests|Exceeded\s+retry\s+limit|usage\s+limit|rate\s+limit|insufficient_quota|RESOURCE_EXHAUSTED|credit\s+balance|out\s+of\s+credits|quota\s+exceeded|hit\s+your\s+(?:usage\s+)?limit|exhausted\s+your\s+capacity)"
    r"|You['’]ve\s+hit\s+your\s+(?:usage\s+)?limit"
    r"|Your\s+credit\s+balance\s+is\s+too\s+low"
    r"|You\s+have\s+exhausted\s+your\s+capacity"
    r"|Exceeded\s+retry\s+limit,\s+last\s+status:\s*429"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
_CODEX_IDLE_RE = re.compile(r"^›\s*Ask Codex to do anything", re.MULTILINE)
_CLAUDE_IDLE_PROMPT_RE = re.compile(r"^\s*❯\s*$", re.MULTILINE)
_SHELL_PROMPT_RE = re.compile(r"(?:^[^\n]*[$#%]\s*$|^\s*❯\s*$)")
_NON_CHEVRON_SHELL_PROMPT_RE = re.compile(r"^[^\n]*[$#%]\s*$")
_HIGHLIGHTED_MENU_RE = re.compile(r"^\s*(?:›|❯|>)\s*\d+\.\s+\S", re.MULTILINE)
_SHELL_COMMANDS = frozenset(("sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh"))

# Strict vendor context markers (avoid ambiguous terms like "plan mode" or file paths like ~/.codex / .worktrees/agy).
_AGY_CONTEXT_RE = re.compile(r"(?:Antigravity\b|Gemini\s+\d)", re.IGNORECASE)
_CLAUDE_IDLE_FOOTER_RE = re.compile(
    r"(?:bypass permissions|shift\+tab\s+to\s+cycle|Claude\s+Code|claude\.exe)",
    re.IGNORECASE,
)
_CLAUDE_CONTEXT_RE = re.compile(
    r"(?:bypass permissions|shift\+tab\s+to\s+cycle|Claude\s+Code|claude\.exe|Enter to select.*Esc to cancel)",
    re.IGNORECASE,
)
_CODEX_CONTEXT_RE = re.compile(
    r"(?:Ask Codex to do anything|(?<![/\\.~-])\bCodex\b|\bGPT-\d|for shortcuts)",
    re.IGNORECASE,
)
_TIMER_TOKEN_RE = re.compile(r"\b(?:\d+h\s*\d+m|\d+m\s*\d+s|\d+s)\b")
_RECONNECT_ATTEMPT_RE = re.compile(r"\breconnecting\s+\d+/\d+\b", re.IGNORECASE)


def _normalize_fingerprint_text(text: str) -> str:
    """Strip volatile timer/retry counters so one prompt or rate-limit banner keeps a stable fingerprint."""
    return _RECONNECT_ATTEMPT_RE.sub("reconnecting <N>", _TIMER_TOKEN_RE.sub("<T>", text))


def _is_bare_shell_command(pane_command: str) -> bool:
    cmd = (pane_command or "").strip()
    if not cmd:
        return False
    base = Path(cmd).name.lstrip("-").lower()
    return base in _SHELL_COMMANDS


def _vendor_from_pane_command(pane_command: str) -> str:
    cmd = (pane_command or "").strip()
    if not cmd:
        return ""
    base = Path(cmd).name.lstrip("-").lower()
    if base.startswith("claude"):
        return "claude"
    if base.startswith("codex"):
        return "codex"
    if base.startswith("agy"):
        return "agy"
    return ""


# Strictly anchored TUI chrome patterns for reasoning-effort detection.
# Never match free-form prose, assistant bullets, Markdown blockquotes, or diff lines (+/-).
_CODEX_EFFORT_RE = re.compile(
    r"^\s*(?:GPT-[A-Za-z0-9._-]+|o[134][A-Za-z0-9._-]*)\s+(low|medium|high|xhigh|max)\s+·\s+(?:~|/|\.)\S*",
    re.IGNORECASE,
)
_CLAUDE_EFFORT_BANNER_RE = re.compile(
    r"^[▗▘▝▛▜▙▟█▀▄▌▐▓▒░]+\s+(?:Opus|Sonnet|Fable|Haiku)\s+\d[\w.-]*(?:\s+with\s+(low|medium|high|xhigh|max)\s+effort)?\s*·\s*(?:Claude|API|Bedrock|Vertex|Foundry)\b",
    re.IGNORECASE,
)
_CLAUDE_THINKING_EFFORT_RE = re.compile(
    r"^[✻✶✢✳✽⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s+[A-Za-z][A-Za-z0-9_-]*(?:…|\.{3})\s*\([^)]*\bthinking\s+with\s+(low|medium|high|xhigh|max)\s+effort\b[^)]*\)\s*$",
    re.IGNORECASE,
)
_CLAUDE_SET_EFFORT_RE = re.compile(
    r"^(?:\s{0,4}⎿\s+|)(?:Set\s+effort\s+level\s+to|Effort(?:\s+level)?\s+(?:is\s+)?set\s+to)\s+(low|medium|high|xhigh|max)\s*\.?\s*$",
    re.IGNORECASE,
)
_CLAUDE_EFFORT_CMD_ECHO_RE = re.compile(
    r"^❯\s+/effort(?:\s+\S+)?\s*$",
    re.IGNORECASE,
)
_CODEX_PROMPT_LINE_RE = re.compile(r"^›")
_CLAUDE_SPINNER_CHROME_LINE_RE = re.compile(
    r"^(?:"
    r"[─━═-]{3,}\s*$"
    r"|\s*❯\s*$"
    r"|\s*\d+%\s+until\s+auto-compact\b.*$"
    r"|\s*(?:·\s*)?esc to interrupt\s*$"
    r"|\s*(?:⏵⏵\s*)?(?:bypass permissions|auto mode|plan mode|accept edits|Claude\s+Code|claude\.exe)\b.*$"
    r")",
    re.IGNORECASE,
)


def _is_active_claude_spinner_tail(tail_lines: list[str]) -> bool:
    """Return True iff every line after a spinner is Claude bottom chrome and NOT pure IDLE."""
    if not all(_CLAUDE_SPINNER_CHROME_LINE_RE.match(ln) for ln in tail_lines):
        return False
    tail_joined = "\n".join(tail_lines)
    # Pure IDLE status bar (shift+tab to cycle / bypass permissions WITHOUT esc to interrupt)
    # means the turn is no longer actively thinking.
    has_interrupt = bool(re.search(r"esc to interrupt", tail_joined, re.IGNORECASE))
    has_mode_footer = bool(_CLAUDE_IDLE_FOOTER_RE.search(tail_joined))
    if has_mode_footer and not has_interrupt:
        return False
    return True

EFFORT_RANK = {
    "low": 1,
    "default": 2,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
    "max": 4,
}


def effort_satisfies(actual: str, required: str) -> bool:
    """Return True iff actual detected effort ordinally meets or exceeds required."""
    req = (required or "").strip().lower()
    if not req or req == "any":
        return True
    act = (actual or "").strip().lower()
    if act not in EFFORT_RANK or req not in EFFORT_RANK:
        return False
    return EFFORT_RANK[act] >= EFFORT_RANK[req]


def _slice_after_latest_quota_boundary(text: str) -> tuple[bool, str]:
    """Return (has_quota_boundary, post_quota_lines) on multiline normalized text.

    Single source of truth for quota-boundary detection across `classify_tmux_pane` and
    `detect_pane_effort` so terminal-wrapped multiline quota messages cannot diverge
    between pane classification and effort parsing. Slices strictly after the physical
    line containing the end of the latest match so mid-line remainders cannot spoof col-0 anchors.
    """
    matches = list(_QUOTA_LIMIT_RE.finditer(text))
    if not matches:
        return False, text
    nl = text.find("\n", matches[-1].end())
    if nl == -1:
        return True, ""
    return True, text[nl + 1:]


def detect_pane_effort(text: str, vendor: str = "") -> str:
    """Detect visible reasoning effort level from live Claude/Codex TUI chrome.

    Returns one of: 'low' | 'medium' | 'high' | 'xhigh' | 'max' | 'default' | ''.
    'default' means a live Claude header banner is visible WITHOUT 'with <level> effort'
    (indicating the model's uncustomized default, equivalent to medium).

    Uses the same active-pane vendor & multiline quota boundary as `classify_tmux_pane`:
    - Any evidence preceding the latest multiline `_QUOTA_LIMIT_RE` boundary is discarded
      via `_slice_after_latest_quota_boundary` so stale effort cannot survive quota errors
      (single-line or wrapped across terminal lines).
    - Codex: binds strictly to the live footer below the latest column-0 Codex prompt
      (`^›` / `_CODEX_IDLE_RE`) or `_WORKING_RE` line with zero subsequent Claude/shell chrome.
    - Claude: evaluates a sequential state machine over non-empty post-quota lines: startup
      banner, adjacent non-empty `^❯ /effort` command/confirmation pairs (invalidating older
      evidence if a newer `/effort` command has an unrecognized response), and active
      column-0 thinking spinners only when nothing but Claude bottom chrome follows them.
    """
    cleaned = "\n".join(ln.rstrip() for ln in text.replace("\r\n", "\n").splitlines())
    _, post_quota_text = _slice_after_latest_quota_boundary(cleaned)
    non_empty = [ln for ln in post_quota_text.splitlines() if ln.strip()]
    v = (vendor or "").strip().lower()
    if not v:
        cls = classify_tmux_pane(cleaned)
        cls_v = cls.get("vendor", "")
        if cls_v in ("claude", "codex"):
            v = cls_v
        elif cls_v == "agy" or cls.get("state") == "RATE_LIMITED":
            return ""
    if v in ("", "codex"):
        last_anchor_idx = -1
        for idx in range(len(non_empty) - 1, -1, -1):
            ln = non_empty[idx]
            if _CODEX_PROMPT_LINE_RE.match(ln) or _CODEX_IDLE_RE.search(ln) or _WORKING_RE.search(ln):
                last_anchor_idx = idx
                break
        if last_anchor_idx >= 0:
            footer_lines = non_empty[last_anchor_idx + 1:]
            superseded = any(
                _CLAUDE_IDLE_PROMPT_RE.match(fl)
                or _CLAUDE_IDLE_FOOTER_RE.search(fl)
                or _NON_CHEVRON_SHELL_PROMPT_RE.search(fl)
                or _CLAUDE_EFFORT_BANNER_RE.match(fl)
                or _AGY_CONTEXT_RE.search(fl)
                for fl in footer_lines
            )
            if not superseded and len(footer_lines) <= 4:
                for ln in reversed(footer_lines):
                    m = _CODEX_EFFORT_RE.match(ln)
                    if m:
                        return m.group(1).lower()
    if v in ("", "claude"):
        effort = ""
        n = len(non_empty)
        for i, ln in enumerate(non_empty):
            m = _CLAUDE_EFFORT_BANNER_RE.match(ln)
            if m:
                effort = m.group(1).lower() if m.group(1) else "default"
                continue
            if _CLAUDE_EFFORT_CMD_ECHO_RE.match(ln):
                nxt = non_empty[i + 1] if i + 1 < n else ""
                m_set = _CLAUDE_SET_EFFORT_RE.match(nxt)
                if m_set:
                    effort = m_set.group(1).lower()
                else:
                    # Newer /effort command with unrecognized/missing confirmation invalidates older evidence.
                    effort = ""
                continue
            m = _CLAUDE_THINKING_EFFORT_RE.match(ln)
            if m:
                spinner_lvl = m.group(1).lower()
                # Active spinner counts when part of the active work segment (only active bottom chrome follows).
                # If a newer spinner cannot be validated as active and contradicts prior effort evidence,
                # invalidate prior effort (fail closed) instead of authorizing from a stale banner.
                if _is_active_claude_spinner_tail(non_empty[i + 1:]):
                    effort = spinner_lvl
                elif effort and spinner_lvl != effort:
                    effort = ""
        return effort
    return ""


def _has_trailing_shell_prompt(text_block: str, match_re: re.Pattern[str]) -> bool:
    """Return True if a live shell prompt appears strictly AFTER the last match of match_re."""
    matches = list(match_re.finditer(text_block))
    if not matches:
        return False
    after_text = text_block[matches[-1].end():]
    after_lines = [ln.strip() for ln in after_text.splitlines() if ln.strip()]
    if not after_lines:
        return False
    last = after_lines[-1]
    return bool(_SHELL_PROMPT_RE.search(last))


def _has_claude_idle_footer_after_prompt(text_block: str) -> bool:
    """Require a live Claude idle status bar strictly AFTER the last bare ❯ prompt line."""
    matches = list(_CLAUDE_IDLE_PROMPT_RE.finditer(text_block))
    if not matches:
        return False
    after_text = text_block[matches[-1].end():]
    return bool(_CLAUDE_IDLE_FOOTER_RE.search(after_text))


def classify_tmux_pane(text: str, pane_command: str = "") -> dict[str, str]:
    """Classify captured tmux pane text into WAITING_INPUT | WORKING | IDLE | UNKNOWN."""
    cleaned = text.replace("\r\n", "\n").strip("\n")
    lines = [ln.rstrip() for ln in cleaned.splitlines()]
    nonempty = [ln for ln in lines if ln.strip()]
    tail = "\n".join(lines[-30:])
    bottom = "\n".join(lines[-12:])
    last_nonempty = nonempty[-1].strip() if nonempty else ""

    cmd_vendor = _vendor_from_pane_command(pane_command)
    codex_ctx_pos = max((m.end() for m in _CODEX_CONTEXT_RE.finditer(bottom)), default=-1)
    claude_ctx_pos = max((m.end() for m in _CLAUDE_CONTEXT_RE.finditer(bottom)), default=-1)
    agy_ctx_pos = max((m.end() for m in _AGY_CONTEXT_RE.finditer(bottom)), default=-1)
    has_claude = claude_ctx_pos >= 0
    has_codex = codex_ctx_pos >= 0
    has_agy = agy_ctx_pos >= 0 and not (has_claude or has_codex)
    latest_ctx_vendor = "unknown"
    latest_pos = -1
    for pos, name in ((codex_ctx_pos, "codex"), (claude_ctx_pos, "claude"), (agy_ctx_pos, "agy")):
        if pos > latest_pos:
            latest_pos = pos
            latest_ctx_vendor = name

    # 1. Specific interactive approval / confirmation / question prompts FIRST (even if pane_command is a shell
    # running a compound bash 3.2 command like `a; b` — trailing-shell-prompt guards already reject stale prompts!).
    # with Codex approval checked BEFORE Codex modal and trailing shell-prompt staleness rejection on ALL.
    if (
        _CODEX_APPROVAL_RE.search(bottom)
        and has_codex
        and not has_claude
        and not has_agy
        and not _has_trailing_shell_prompt(tail, _CODEX_APPROVAL_RE)
    ):
        excerpt = _extract_prompt_excerpt(lines, ("Would you like", "Approve", "confirm", "Allow command"))
        return {
            "state": "WAITING_INPUT",
            "vendor": cmd_vendor or "codex",
            "reason": "codex_approval_prompt",
            "hint": "Review against Ask-First before approving",
            "excerpt": excerpt,
        }
    if (
        _CLAUDE_PROMPT_RE.search(bottom)
        and (has_claude or not has_codex)
        and not has_agy
        and not _has_trailing_shell_prompt(tail, _CLAUDE_PROMPT_RE)
    ):
        # Require either explicit Claude TUI footer/menu OR prompt near the very bottom (<=6 lines from end)
        recent_block = "\n".join(nonempty[-6:])
        if has_claude or _CLAUDE_PROMPT_RE.search(recent_block):
            excerpt = _extract_prompt_excerpt(lines, ("Do you want", "Allow", "Enter to select", "permission"))
            return {
                "state": "WAITING_INPUT",
                "vendor": cmd_vendor or "claude",
                "reason": "claude_confirmation_prompt",
                "hint": "Review against Ask-First before responding",
                "excerpt": excerpt,
            }
    if (
        _CODEX_MODAL_RE.search(tail)
        and not has_claude
        and not has_agy
        and not _has_trailing_shell_prompt(tail, _CODEX_MODAL_RE)
    ):
        excerpt = _extract_prompt_excerpt(lines, ("enter submit", "› 1.", "? "))
        return {
            "state": "WAITING_INPUT",
            "vendor": cmd_vendor or "codex",
            "reason": "codex_question_modal_open",
            "hint": "Select option with `tmux-lane.sh answer`",
            "excerpt": excerpt,
        }
    if (
        _CODEX_QUEUED_Q_RE.search(tail)
        and (has_codex or "⇧←" in tail)
        and not has_agy
        and not _has_trailing_shell_prompt(tail, _CODEX_QUEUED_Q_RE)
    ):
        excerpt = _extract_prompt_excerpt(lines, ("? ", "Queued follow-up", "⇧←"))
        return {
            "state": "WAITING_INPUT",
            "vendor": cmd_vendor or "codex",
            "reason": "codex_queued_question",
            "hint": "Open via Shift+Left (`tmux-lane.sh answer`) or inspect full question",
            "excerpt": excerpt,
        }
    if _GENERIC_YN_RE.search(last_nonempty):
        yn_vendor = cmd_vendor or latest_ctx_vendor
        return {
            "state": "WAITING_INPUT",
            "vendor": yn_vendor,
            "reason": "generic_yn_prompt",
            "hint": "Inspect pane and respond if within authorization",
            "excerpt": last_nonempty,
        }

    # Any other visible highlighted numbered menu near the bottom MUST block send (before WORKING fallback).
    if _HIGHLIGHTED_MENU_RE.search(bottom) and not _has_trailing_shell_prompt(tail, _HIGHLIGHTED_MENU_RE):
        menu_vendor = cmd_vendor or latest_ctx_vendor
        return {
            "state": "WAITING_INPUT",
            "vendor": menu_vendor,
            "reason": "unclassified_numbered_menu",
            "hint": "Inspect active numbered menu via peek before responding",
            "excerpt": "\n".join(nonempty[-8:])[:500],
        }

    # If the tmux pane's foreground process is a bare shell, NEVER authorize WORKING, IDLE, or RATE_LIMITED from stale scrollback!
    if _is_bare_shell_command(pane_command):
        return {
            "state": "UNKNOWN",
            "vendor": "unknown",
            "reason": "shell_prompt_active",
            "hint": "Worker CLI exited to shell (or wrapper shell active); inspect before sending",
            "excerpt": last_nonempty[:160],
        }

    # Trailing shell prompt guard: if the pane returned to a live shell prompt ($/#/%), stale WORKING/IDLE/RATE_LIMITED
    # scrollback MUST NOT authorize sending briefs as shell commands or fire stale rate-limit alerts!
    if _NON_CHEVRON_SHELL_PROMPT_RE.search(last_nonempty):
        return {
            "state": "UNKNOWN",
            "vendor": "unknown",
            "reason": "trailing_shell_prompt",
            "hint": "Pane appears to have returned to a shell prompt; inspect before sending",
            "excerpt": last_nonempty[:160],
        }

    # 1b. Quota exhaustion / 429 rate-limit banners MUST be caught BEFORE `_WORKING_RE` (e.g. Codex prints
    # `• Server is busy, reconnecting 1/5 (... • esc to interrupt)` above `└ Exceeded retry limit, last status: 429 Too Many Requests`).
    # Recognized foreground vendor command remains authoritative; otherwise ONLY vendor context appearing strictly
    # after the latest multiline quota boundary can corroborate the vendor (shared with `detect_pane_effort`).
    has_quota, post_quota = _slice_after_latest_quota_boundary(bottom)
    if has_quota and not _has_trailing_shell_prompt(tail, _QUOTA_LIMIT_RE):
        if cmd_vendor:
            rl_vendor = cmd_vendor
        else:
            rl_vendor = "unknown"
            rl_pos = -1
            for rx, name in ((_CODEX_CONTEXT_RE, "codex"), (_CLAUDE_CONTEXT_RE, "claude"), (_AGY_CONTEXT_RE, "agy")):
                p = max((m.end() for m in rx.finditer(post_quota)), default=-1)
                if p > rl_pos:
                    rl_pos = p
                    rl_vendor = name
        excerpt = _extract_prompt_excerpt(
            lines,
            (
                "429 Too Many Requests",
                "Exceeded retry limit",
                "Server is busy",
                "usage limit",
                "rate limit",
                "hit your limit",
                "credit balance",
                "RESOURCE_EXHAUSTED",
                "exhausted your capacity",
                "quota",
            ),
        )
        return {
            "state": "RATE_LIMITED",
            "vendor": rl_vendor,
            "reason": "quota_or_rate_limit",
            "hint": "Vendor hit quota/429 rate limit — notify user for quota reset or fail over to fallback model/vendor",
            "excerpt": excerpt,
        }

    # Recognized foreground vendor command is authoritative for dispatch eligibility:
    # never let historical scrollback from another vendor authorize WORKING or IDLE!
    if cmd_vendor == "agy" or (not cmd_vendor and (has_agy or latest_ctx_vendor == "agy")):
        return {
            "state": "UNKNOWN",
            "vendor": "agy",
            "reason": "unclassified_agy_prompt",
            "hint": "",
            "excerpt": last_nonempty[:160],
        }

    # 2. Active working indicators (reject stale Working line followed by a shell prompt,
    # and reject conflicting-vendor working scrollback when foreground command names another vendor)
    if _WORKING_RE.search(bottom) and not _has_trailing_shell_prompt(tail, _WORKING_RE):
        if cmd_vendor == "claude":
            if has_codex and not has_claude and "Proofing" not in bottom:
                return {
                    "state": "UNKNOWN",
                    "vendor": "claude",
                    "reason": "conflicting_scrollback",
                    "hint": "",
                    "excerpt": last_nonempty[:160],
                }
            vendor = "claude"
        elif cmd_vendor == "codex":
            if has_claude and not has_codex:
                return {
                    "state": "UNKNOWN",
                    "vendor": "codex",
                    "reason": "conflicting_scrollback",
                    "hint": "",
                    "excerpt": last_nonempty[:160],
                }
            vendor = "codex"
        elif has_codex and has_claude:
            codex_pos = max((m.end() for m in _CODEX_CONTEXT_RE.finditer(bottom)), default=-1)
            claude_pos = max((m.end() for m in _CLAUDE_CONTEXT_RE.finditer(bottom)), default=-1)
            vendor = "claude" if claude_pos >= codex_pos else "codex"
        elif has_codex:
            vendor = "codex"
        elif has_claude or "Proofing" in bottom:
            vendor = "claude"
        else:
            vendor = "unknown"
        return {
            "state": "WORKING",
            "vendor": vendor,
            "reason": "active_work",
            "hint": "",
            "excerpt": "",
        }

    # 3. Idle at prompt (resolve active vendor from authoritative foreground command & latest live chrome; reject stale scrollback above a shell prompt)
    codex_idle_matches = (
        list(_CODEX_IDLE_RE.finditer(bottom))
        if cmd_vendor != "claude" and not _has_trailing_shell_prompt(tail, _CODEX_IDLE_RE)
        else []
    )
    claude_idle_matches = (
        list(_CLAUDE_IDLE_PROMPT_RE.finditer(bottom))
        if cmd_vendor != "codex" and _has_claude_idle_footer_after_prompt(bottom)
        else []
    )
    if codex_idle_matches and claude_idle_matches:
        chosen_idle = "claude" if claude_idle_matches[-1].end() > codex_idle_matches[-1].end() else "codex"
        return {
            "state": "IDLE",
            "vendor": chosen_idle,
            "reason": "idle_prompt",
            "hint": "",
            "excerpt": "",
        }
    if codex_idle_matches:
        return {
            "state": "IDLE",
            "vendor": "codex",
            "reason": "idle_prompt",
            "hint": "",
            "excerpt": "",
        }
    if claude_idle_matches:
        return {
            "state": "IDLE",
            "vendor": "claude",
            "reason": "idle_prompt",
            "hint": "",
            "excerpt": "",
        }
    if _CLAUDE_IDLE_PROMPT_RE.search(bottom):
        return {
            "state": "UNKNOWN",
            "vendor": cmd_vendor or "unknown",
            "reason": "unclassified_prompt",
            "hint": "",
            "excerpt": last_nonempty[:160],
        }

    return {
        "state": "UNKNOWN",
        "vendor": cmd_vendor or "unknown",
        "reason": "unclassified",
        "hint": "",
        "excerpt": last_nonempty[:160],
    }


_MENU_HL_RE = re.compile(r"^\s*(?:›|❯|>)\s*(\d+)\.\s+(.+?)\s*$")
_MENU_OPT_RE = re.compile(r"^\s*(\d+)\.\s+(.+?)\s*$")
_MENU_TAIL_FORBIDDEN_RE = re.compile(
    r"(?:\[(?:y/n|yes/no)\]|\((?:y/n|yes/no)\)|"
    r"Waiting for permission|Do you want\b|Would you like\b|"
    r"Approve this\b|Allow once\b|Allow command\b|"
    r"Continue\?|Proceed\?|Confirm\?|Bash command\s*:|"
    r"^\s*(?:❯|›|\$\s|%\s))",
    re.IGNORECASE,
)
_MENU_TAIL_DIVIDER_RE = re.compile(r"^[\s─━═┄┈┌┐└┘├┤┬┴┼╭╮╯╰│\-]+$")
# Exact finite footer / key-hint tokens (NO free-text suffixes that could admit a newer prompt!).
_MENU_FOOTER_SEGMENT_RE = re.compile(
    r"^(?:"
    r"enter to select|"
    r"enter (?:to )?submit|"
    r"press enter to confirm(?: or esc to cancel)?|"
    r"esc to cancel|"
    r"esc to interrupt|"
    r"tab to amend|"
    r"ctrl\+[a-z] to (?:explain|expand|cancel|toggle|edit)|"
    r"(?:⌃|ctrl\+)\]?\s*skip|"
    r"⇧→\s*main prompt|"
    r"⇧←\s*next question|"
    r"⇧→\s*prev(?:ious)? question|"
    r"(?:use\s+)?(?:↑/↓|arrow keys)(?:\s+to\s+(?:move|navigate|select))?|"
    r"type something\.?|"
    r"←\s*for agents|"
    r"\?\s+for shortcuts|"
    r"f2 to view|"
    r"⚠\s*\d+\s+warnings?|"
    r"shift\+tab to cycle|"
    r"\[ponytail\]|"
    r"(?:⏵⏵\s*)?bypass permissions(?:\s+(?:on|off))?(?:\s*\(shift\+tab to cycle\))?|"
    r"(?:auto-accept|plan mode)(?:\s*\(shift\+tab to cycle\))?|"
    r"\d+%\s+context\s+left"
    r")$",
    re.IGNORECASE,
)
# Structured model status bar (strictly model + optional effort + path + exact shortcut/context tokens).
_MENU_STATUS_BAR_RE = re.compile(
    r"^(?:GPT-[\w.\-]+|claude-[\w.\-]+|Gemini\s+[\w.\-]+)"
    r"(?:\s+(?:low|medium|high|xhigh))?"
    r"\s+·\s+(?:~|/|\.)[^\s·?]+"
    r"(?:\s+·\s+(?:\?\s+for shortcuts|f2 to view|\d+%\s+context\s+left|←\s*for agents))*"
    r"$",
    re.IGNORECASE,
)
_SPINNER_TIMER_LINE_RE = re.compile(
    r"^([•✻✶✢✳✽⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s+(?:Working|Thinking|Sprouting|Baking|Running)\b.*?)\(\d+[smh](?:\s+\d+[smh])*(?:\s*·[^)]*|\s*•[^)]*)?\)",
    re.IGNORECASE,
)


def _is_allowed_menu_tail_line(line: str) -> bool:
    """Fail-closed allowlist for lines permitted below an active bottom numbered menu.

    Every non-blank line must be a box divider, a structured CLI status bar, or composed
    strictly of exact known footer/key-hint tokens separated by `·` / `|` / 2+ spaces.
    Free-text suffixes (e.g. 'Press enter to confirm deployment to production') are rejected.
    """
    s = line.strip()
    if not s:
        return True
    if _MENU_TAIL_FORBIDDEN_RE.search(line):
        return False
    if _MENU_TAIL_DIVIDER_RE.match(s):
        return True
    if _MENU_STATUS_BAR_RE.match(s):
        return True
    segments = [seg.strip() for seg in re.split(r"\s*[·|•]\s*|\s{2,}", s) if seg.strip()]
    if not segments:
        return False
    return all(bool(_MENU_FOOTER_SEGMENT_RE.match(seg)) for seg in segments)


def _normalize_menu_ctx_line(line: str) -> str:
    """Normalize ticking elapsed timers ONLY on recognized TUI spinner lines (never command text)."""
    return _SPINNER_TIMER_LINE_RE.sub(r"\1(<T>)", line.strip())


def parse_active_bottom_menu(text: str) -> dict[str, Any]:
    """Parse ONLY an active contiguous numbered menu at the bottom of a captured pane.

    Fail-closed invariants:
    - Every non-blank line below the option block MUST match the strict finite footer/chrome allowlist
      (rejects any newer prompt, [Y/n] confirmation, Waiting for permission, free-text confirmation, or shell).
    - Rejects duplicate option numbers and requires exactly ONE highlight marker (› / ❯ / >).
    - Computes a highlight-invariant SHA-256 signature across ALL captured non-blank context lines
      above the menu, all (number, label) option pairs, and all non-blank footer/chrome lines below.
    """
    empty = {"options": [], "current": 0, "has_highlight": False, "sig": ""}
    lines = [ln.rstrip() for ln in text.splitlines()]
    end_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        if _MENU_HL_RE.match(lines[i]) or _MENU_OPT_RE.match(lines[i]):
            end_idx = i
            break
    if end_idx < 0:
        return empty
    tail_raw = lines[end_idx + 1 :]
    for ln in tail_raw:
        if not _is_allowed_menu_tail_line(ln):
            return empty
    block_rows: list[tuple[int, str, bool]] = []
    start_idx = end_idx
    for i in range(end_idx, -1, -1):
        ln = lines[i]
        m_cur = _MENU_HL_RE.match(ln)
        if m_cur:
            block_rows.append((int(m_cur.group(1)), m_cur.group(2).strip(), True))
            start_idx = i
            continue
        m_opt = _MENU_OPT_RE.match(ln)
        if m_opt:
            block_rows.append((int(m_opt.group(1)), m_opt.group(2).strip(), False))
            start_idx = i
            continue
        break
    block_rows.reverse()
    opts: list[int] = []
    hl_nums: list[int] = []
    label_rows: list[str] = []
    for n, label, is_hl in block_rows:
        if n in opts:
            return empty
        opts.append(n)
        label_rows.append(f"{n}:{label}")
        if is_hl:
            hl_nums.append(n)
    if not opts:
        return empty
    if len(hl_nums) != 1:
        cur, has_hl = 0, False
    else:
        cur, has_hl = hl_nums[0], True
    ctx_lines = [_normalize_menu_ctx_line(ln) for ln in lines[:start_idx] if ln.strip()]
    tail_lines = [ln.strip() for ln in tail_raw if ln.strip()]
    sig_src = "\n".join(ctx_lines) + "\n---\n" + "\n".join(label_rows) + "\n===\n" + "\n".join(tail_lines)
    sig = hashlib.sha256(sig_src.encode("utf-8", errors="replace")).hexdigest()[:24]
    return {"options": opts, "current": cur, "has_highlight": has_hl, "sig": sig}


def _extract_prompt_excerpt(lines: list[str], markers: tuple[str, ...]) -> str:
    hit_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        if any(m in lines[i] for m in markers):
            hit_idx = i
            break
    if hit_idx < 0:
        return "\n".join(lines[-8:])[:500]
    start = max(0, hit_idx - 10)
    end = min(len(lines), hit_idx + 8)
    excerpt_lines = [ln for ln in lines[start:end] if ln.strip()]
    return "\n".join(excerpt_lines[-14:])[:600]


def inspect_tmux_sessions(sessions: list[str], *, alert_missing: bool = True) -> list[dict[str, str]]:
    """Inspect named tmux sessions for WAITING_INPUT or missing sessions (exact `=<sess>:` targets)."""
    if not sessions or shutil.which("tmux") is None:
        return []
    alerts: list[dict[str, str]] = []
    for sess in sessions:
        exact_target = f"={sess}"
        has = subprocess.run(
            ["tmux", "has-session", "-t", exact_target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if has.returncode != 0:
            if alert_missing:
                alerts.append(
                    {
                        "kind": "TMUX_SESSION_MISSING",
                        "session": sess,
                        "reason": "session_not_found",
                        "fingerprint": f"missing:{sess}",
                        "excerpt": f"tmux session '{sess}' is not running",
                    }
                )
            continue
        cap = subprocess.run(
            ["tmux", "capture-pane", "-t", f"{exact_target}:", "-p", "-S", "-45"],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if cap.returncode != 0:
            continue
        cmd_res = subprocess.run(
            ["tmux", "display-message", "-p", "-t", f"{exact_target}:", "#{pane_current_command}"],
            capture_output=True,
            text=True,
        )
        pane_cmd = cmd_res.stdout.strip() if cmd_res.returncode == 0 else ""
        info = classify_tmux_pane(cap.stdout, pane_command=pane_cmd)
        if info["state"] in ("WAITING_INPUT", "RATE_LIMITED"):
            norm_excerpt = _normalize_fingerprint_text(info["excerpt"])
            fp_src = f"{sess}:{info['reason']}:{norm_excerpt}"
            fp = hashlib.sha256(fp_src.encode("utf-8", errors="replace")).hexdigest()[:16]
            alerts.append(
                {
                    "kind": "TMUX_WAITING_INPUT" if info["state"] == "WAITING_INPUT" else "TMUX_RATE_LIMITED",
                    "session": sess,
                    "vendor": info["vendor"],
                    "reason": info["reason"],
                    "hint": info["hint"],
                    "fingerprint": fp,
                    "excerpt": info["excerpt"],
                }
            )
    return alerts


def discover_active_worker_sessions(cfg: dict[str, Any], exclude: set[str]) -> list[str]:
    """Discover currently running worker & specialist sessions for this exact project."""
    slug = str(cfg.get("project_slug") or "").strip()
    if not slug:
        return []
    if shutil.which("tmux") is None:
        return []
    res = subprocess.run(
        ["tmux", "list-sessions", "-F", "#S"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    coord_sess = str(cfg.get("coordinator_session") or f"conductor-{slug}").strip()
    specialists = cfg.get("specialists") or []
    out: list[str] = []
    for raw in res.stdout.splitlines():
        s = raw.strip()
        if not s or s in exclude or s.startswith("conductor-"):
            continue
        env_coord = cl.get_tmux_session_env(s, "CONDUCTOR_COORDINATOR")
        role = cl.classify_project_session(s, slug, coord_sess, specialists, env_coordinator=env_coord)
        if role in ("WORKER", "SPEC"):
            out.append(s)
    return sorted(set(out))


# --- Repo / State Resolution ---

def expand_watch_targets(base_dir: Path, specs: list[str]) -> tuple[list[Path], list[Path]]:
    """Return (existing_files, watch_dirs_and_files) for glob or direct paths."""
    files: set[Path] = set()
    watch_nodes: set[Path] = set()
    for spec in specs:
        abs_spec = spec if os.path.isabs(spec) else str(base_dir / spec)
        matches = glob.glob(abs_spec, recursive=True)
        if matches:
            for m in matches:
                p = Path(m)
                if p.exists():
                    watch_nodes.add(p)
                    if p.is_file():
                        files.add(p)
                        watch_nodes.add(p.parent)
        else:
            p = Path(abs_spec)
            cur = p.parent
            while not cur.exists() and cur != cur.parent:
                cur = cur.parent
            if cur.exists():
                watch_nodes.add(cur)
    return sorted(files), sorted(watch_nodes)


def snapshot_files(files: list[Path]) -> dict[str, dict[str, int]]:
    snap: dict[str, dict[str, int]] = {}
    for f in files:
        try:
            st = f.stat()
            snap[str(f)] = {
                "mtime_ns": int(st.st_mtime_ns),
                "size": int(st.st_size),
                "ino": int(st.st_ino),
            }
        except OSError:
            continue
    return snap


def diff_file_snapshots(prev: dict[str, dict[str, int]], curr: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for path, meta in sorted(curr.items()):
        old = prev.get(path)
        if old is None:
            events.append({"kind": "FILE_CREATED", "path": path, "size": meta["size"]})
        elif old != meta:
            events.append(
                {
                    "kind": "FILE_CHANGED",
                    "path": path,
                    "prev_size": old["size"],
                    "size": meta["size"],
                }
            )
    for path in sorted(prev.keys()):
        if path not in curr:
            events.append({"kind": "FILE_DELETED", "path": path})
    return events


def load_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# --- OS-Native Wait Backends ---

class BaseFileWatcher:
    backend_name = "poll"

    def set_paths(self, paths: list[Path]) -> None:
        raise NotImplementedError

    def wait(self, timeout: float) -> bool:
        raise NotImplementedError

    def close(self) -> None:
        pass


class KqueueWatcher(BaseFileWatcher):
    backend_name = "kqueue"
    _O_EVTONLY = getattr(os, "O_EVTONLY", 0x8000)
    _MASK = (
        getattr(select, "KQ_NOTE_WRITE", 0)
        | getattr(select, "KQ_NOTE_EXTEND", 0)
        | getattr(select, "KQ_NOTE_ATTRIB", 0)
        | getattr(select, "KQ_NOTE_DELETE", 0)
        | getattr(select, "KQ_NOTE_RENAME", 0)
        | getattr(select, "KQ_NOTE_REVOKE", 0)
    )

    def __init__(self) -> None:
        self._kq = select.kqueue()
        self._fds: dict[int, Path] = {}
        self._paths: list[Path] = []

    def set_paths(self, paths: list[Path]) -> None:
        if paths == self._paths:
            return
        self._close_fds()
        self._kq.close()
        self._kq = select.kqueue()
        self._paths = list(paths)
        changes = []
        for p in self._paths:
            try:
                fd = os.open(str(p), self._O_EVTONLY)
            except OSError:
                continue
            self._fds[fd] = p
            changes.append(
                select.kevent(
                    fd,
                    filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=self._MASK,
                )
            )
        if changes:
            self._kq.control(changes, 0, 0)

    def wait(self, timeout: float) -> bool:
        if not self._fds:
            time.sleep(min(timeout, 1.0))
            return False
        evs = self._kq.control(None, 64, max(0.05, timeout))
        return bool(evs)

    def _close_fds(self) -> None:
        for fd in list(self._fds.keys()):
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds.clear()

    def close(self) -> None:
        self._close_fds()
        try:
            self._kq.close()
        except OSError:
            pass


class InotifyWatcher(BaseFileWatcher):
    backend_name = "inotify"

    def __init__(self, libc: Any) -> None:
        self._libc = libc
        fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        self._fd: int = fd
        self._wds: dict[Path, int] = {}

    def set_paths(self, paths: list[Path]) -> None:
        wanted = set(paths)
        for p in list(self._wds.keys()):
            if p not in wanted:
                wd = self._wds.pop(p)
                self._libc.inotify_rm_watch(self._fd, wd)
        for p in paths:
            if p in self._wds:
                continue
            wd = self._libc.inotify_add_watch(self._fd, os.fsencode(str(p)), IN_WATCH_MASK)
            if wd >= 0:
                self._wds[p] = wd

    def wait(self, timeout: float) -> bool:
        if not self._wds:
            time.sleep(min(timeout, 1.0))
            return False
        rlist, _, _ = select.select([self._fd], [], [], max(0.05, timeout))
        if not rlist:
            return False
        got = False
        while True:
            try:
                buf = os.read(self._fd, 65536)
                if not buf:
                    break
                got = True
            except BlockingIOError:
                break
        return got

    def close(self) -> None:
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1


class PollWatcher(BaseFileWatcher):
    backend_name = "poll"

    def __init__(self, interval: float = 0.5) -> None:
        self._interval = max(0.1, interval)
        self._paths: list[Path] = []
        self._snap: dict[str, tuple[int, int, int]] = {}

    def _capture(self, paths: list[Path]) -> dict[str, tuple[int, int, int]]:
        out: dict[str, tuple[int, int, int]] = {}
        for p in paths:
            try:
                st = p.stat()
                out[str(p)] = (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino))
            except OSError:
                continue
        return out

    def set_paths(self, paths: list[Path]) -> None:
        if paths != self._paths:
            self._paths = list(paths)
            self._snap = self._capture(self._paths)

    def wait(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.05, timeout)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            time.sleep(min(self._interval, rem))
            cur = self._capture(self._paths)
            if cur != self._snap:
                self._snap = cur
                return True


def make_watcher(requested: str, poll_interval: float) -> BaseFileWatcher:
    chosen = detect_best_backend(requested)
    if chosen == "kqueue":
        return KqueueWatcher()
    if chosen == "inotify":
        libc = _load_linux_libc()
        if libc is not None:
            try:
                return InotifyWatcher(libc)
            except OSError:
                pass
    return PollWatcher(interval=poll_interval)


# --- Main Evaluation Loop ---

def run_check_cmd(cmd: str, cwd: Path) -> str:
    res = subprocess.run(
        ["bash", "-lc", cmd],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        errors="replace",
    )
    out = (res.stdout or "").strip()
    if res.returncode != 0:
        err = (res.stderr or "").strip()
        return f"[P0] check-cmd exit={res.returncode}: {err or out}"
    return out


def format_events(
    file_events: list[dict[str, Any]],
    tmux_alerts: list[dict[str, str]],
    check_out: str,
    as_json: bool,
) -> str:
    if as_json:
        return json.dumps(
            {
                "file_events": file_events,
                "tmux_alerts": tmux_alerts,
                "check_output": check_out,
            },
            ensure_ascii=False,
        )
    lines: list[str] = []
    for a in tmux_alerts:
        lines.append(
            f"[P0] {a['kind']} session={a['session']} reason={a['reason']} fp={a['fingerprint']}"
        )
        if a.get("hint"):
            lines.append(f"  hint: {a['hint']}")
        if a.get("excerpt"):
            for ln in a["excerpt"].splitlines()[:8]:
                lines.append(f"  | {ln}")
    for e in file_events:
        lines.append(f"[P1] {e['kind']} path={e['path']} size={e.get('size', '-')}")
    if check_out and check_out != "NO_EVENTS":
        lines.append(check_out)
    return "\n".join(lines)


def _get_posix_write_lock_owner(lock_file: Path) -> int | None:
    """Query kernel F_GETLK for the exact PID holding the exclusive POSIX record lock on `lock_file`.

    Unlike open-FD inspection (lsof / /proc/<pid>/fd), F_GETLK directly returns the kernel's
    exclusive lock owner PID, defeating non-owner processes that merely have `lock_file` open.
    """
    try:
        with open(lock_file, "r+", encoding="utf-8") as probe:
            if sys.platform == "darwin":
                # macOS struct flock: off_t l_start(8), off_t l_len(8), pid_t l_pid(4), short l_type(2), short l_whence(2)
                req = struct.pack("@qqihh", 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
                res = fcntl.fcntl(probe.fileno(), fcntl.F_GETLK, req)
                _start, _len, l_pid, l_type, _whence = struct.unpack("@qqihh", res)
                if l_type == fcntl.F_WRLCK and l_pid > 0:
                    return int(l_pid)
                return None
            # Linux/POSIX struct flock: short l_type, short l_whence, off_t l_start, off_t l_len, pid_t l_pid
            fmt = "@hhlli"
            req = struct.pack(fmt, fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0) + b"\x00" * 16
            res = fcntl.fcntl(probe.fileno(), fcntl.F_GETLK, req)
            l_type, _whence, _start, _len, l_pid = struct.unpack(fmt, res[: struct.calcsize(fmt)])
            if l_type == fcntl.F_WRLCK and l_pid > 0:
                return int(l_pid)
            return None
    except OSError:
        return None


def _verify_pid_owns_lock(pid: int, lock_file: Path) -> bool:
    """Prove via kernel F_GETLK that `pid` is the exclusive lock holder of `lock_file`."""
    owner_pid = _get_posix_write_lock_owner(lock_file)
    return owner_pid is not None and owner_pid == pid


def _acquire_watch_lock(fd: int) -> None:
    """Acquire exclusive watcher lock with kernel-queryable POSIX record lock ownership.

    On macOS (XNU), POSIX `lockf` (F_SETLK) already interacts with `flock` (so calling both
    on the same FD raises EAGAIN). On Linux they are independent tables, so acquire both so
    `flock`-based probes (state-ledger.sh) AND `F_GETLK` owner queries both see the lock.
    """
    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if sys.platform != "darwin":
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fcntl.lockf(fd, fcntl.LOCK_UN)
            raise


def _is_flock_free(lock_file: Path) -> bool:
    if not lock_file.is_file():
        return True
    try:
        with open(lock_file, "r+", encoding="utf-8") as lf:
            try:
                _acquire_watch_lock(lf.fileno())
                if sys.platform != "darwin":
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                fcntl.lockf(lf.fileno(), fcntl.LOCK_UN)
                return True
            except BlockingIOError:
                return False
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Cross-platform zero-token watcher for conductor lanes.")
    ap.add_argument("--repo", default=".", help="Repo/base directory for relative --watch globs")
    ap.add_argument("--watch", action="append", default=[], help="File or glob to watch (repeatable)")
    ap.add_argument("--tmux-sessions", default="", help="Comma-separated tmux worker sessions to check for TUI prompts")
    ap.add_argument("--from-config", action="store_true", help="Continuously discover active project worker sessions from <git-common-dir>/conductor/config.json (excludes coordinator & unstarted workers)")
    ap.add_argument("--exclude-sessions", default="", help="Comma-separated tmux sessions to exclude (coordinator session is always excluded automatically)")
    ap.add_argument("--tmux-interval", type=float, default=15.0, help="Seconds between passive tmux prompt checks (default 15)")
    ap.add_argument("--check-cmd", default="", help="Optional shell command returning NO_EVENTS or event lines")
    ap.add_argument("--coalesce", type=float, default=1.0, help="Seconds to coalesce burst writes (default 1.0)")
    ap.add_argument("--backend", choices=["auto", "kqueue", "inotify", "poll"], default="auto")
    ap.add_argument("--poll-interval", type=float, default=0.5, help="Poll interval when backend=poll")
    ap.add_argument("--state-file", default="", help="JSON state cursor path (default: <git-common-dir>/conductor/watch-state.json)")
    ap.add_argument("--lock-file", default="", help="Single-instance lock path (default: <git-common-dir>/conductor/watch.lock)")
    ap.add_argument("--timeout", type=float, default=0.0, help="Optional max wall-clock seconds before returning NO_EVENTS (0 = forever)")
    ap.add_argument("--once", action="store_true", help="Check once immediately and exit")
    ap.add_argument("--stop", action="store_true", help="Stop any live watcher holding watch.lock cleanly by exact PID (preserves watch-state.json)")
    ap.add_argument("--init-cursor", action="store_true", help="Record current file snapshot as baseline (under watch lock) and exit")
    ap.add_argument("--reset-tmux-fps", action="store_true", help="Clear stored seen_tmux_fps before evaluating (recommended after session renames/cutovers)")
    ap.add_argument("--json", action="store_true", help="Emit events as JSON")
    ap.add_argument("--print-backend", action="store_true", help="Print resolved OS backend and exit")
    ap.add_argument("--classify-stdin", action="store_true", help="Read captured tmux pane text from stdin, print JSON classification, and exit")
    ap.add_argument("--detect-effort-stdin", action="store_true", help="Read captured tmux pane text from stdin, print detected effort level, and exit")
    ap.add_argument("--vendor", default="", help="Optional vendor hint (claude|codex) for --detect-effort-stdin")
    ap.add_argument("--parse-menu-stdin", action="store_true", help="Read captured tmux pane text from stdin, print active bottom numbered menu JSON, and exit")
    ap.add_argument("--pane-command", default="", help="Optional tmux #{pane_current_command} used with --classify-stdin to detect returned bare shells")
    args = ap.parse_args(argv)

    if args.print_backend:
        print(detect_best_backend(args.backend))
        return 0

    if args.classify_stdin:
        raw_in = sys.stdin.read()
        cls_out = classify_tmux_pane(raw_in, pane_command=args.pane_command)
        print(json.dumps(cls_out, ensure_ascii=False))
        return 0

    if args.detect_effort_stdin:
        print(detect_pane_effort(sys.stdin.read(), vendor=args.vendor))
        return 0

    if args.parse_menu_stdin:
        print(json.dumps(parse_active_bottom_menu(sys.stdin.read()), ensure_ascii=False))
        return 0

    base_dir = Path(args.repo).resolve()
    common_dir = cl.resolve_git_common_dir(base_dir)
    default_dir = (common_dir / "conductor") if common_dir else (Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / f"conductor-{os.getuid()}")
    state_file = Path(args.state_file) if args.state_file else (default_dir / "watch-state.json")
    lock_file = Path(args.lock_file) if args.lock_file else (default_dir / "watch.lock")
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    if args.stop:
        if not lock_file.is_file():
            print("WATCHER_NOT_RUNNING")
            return 0
        # Probe flock; if held, briefly allow a freshly-spawned holder up to 0.5s to flush its pid line.
        raw_lock = ""
        m_pid = None
        read_deadline = time.monotonic() + 0.5
        while True:
            try:
                with open(lock_file, "r+", encoding="utf-8") as lf:
                    try:
                        _acquire_watch_lock(lf.fileno())
                        if sys.platform != "darwin":
                            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                        fcntl.lockf(lf.fileno(), fcntl.LOCK_UN)
                        print("WATCHER_NOT_RUNNING")
                        return 0
                    except BlockingIOError:
                        lf.seek(0)
                        raw_lock = lf.read().strip()
            except OSError as exc:
                sys.stderr.write(f"ERROR: cannot inspect lock file {lock_file}: {exc}\n")
                return 2
            m_pid = re.search(r"\bpid=(\d+)\b", raw_lock) or re.search(r"^\s*(\d+)\s*$", raw_lock)
            if m_pid or time.monotonic() >= read_deadline:
                break
            time.sleep(0.02)
        if not m_pid:
            if _is_flock_free(lock_file):
                print("WATCHER_NOT_RUNNING")
                return 0
            sys.stderr.write(f"ERROR: lock file {lock_file} is held but contains no pid ({raw_lock[:80]!r})\n")
            return 2
        pid = int(m_pid.group(1))
        try:
            ps_out = subprocess.check_output(
                ["ps", "-p", str(pid), "-o", "command="], text=True, stderr=subprocess.DEVNULL
            ).strip()
        except Exception:
            if _is_flock_free(lock_file):
                print(f"WATCHER_NOT_RUNNING stale_pid={pid}")
                return 0
            sys.stderr.write(
                f"ERROR: lock file {lock_file} is still held, but recorded pid={pid} is not inspectable; failing closed\n"
            )
            return 2
        if "watch-lanes.py" not in ps_out:
            sys.stderr.write(f"ERROR: lock PID {pid} is not watch-lanes.py ({ps_out[:80]}); refusing to signal\n")
            return 2
        if not _verify_pid_owns_lock(pid, lock_file):
            if _is_flock_free(lock_file):
                print(f"WATCHER_NOT_RUNNING pid={pid}")
                return 0
            sys.stderr.write(
                f"ERROR: lock PID {pid} does not hold an open descriptor on {lock_file}; refusing to signal\n"
            )
            return 2
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            if _is_flock_free(lock_file):
                print(f"WATCHER_STOPPED pid={pid}")
                return 0
            sys.stderr.write(f"ERROR: pid={pid} vanished yet {lock_file} remains locked\n")
            return 2
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if _is_flock_free(lock_file):
                print(f"WATCHER_STOPPED pid={pid}")
                return 0
            time.sleep(0.05)
        sys.stderr.write(f"ERROR: watcher pid={pid} did not release {lock_file} within 3s after SIGTERM\n")
        return 1

    cfg: dict[str, Any] = {}
    if common_dir is not None:
        cfg_path = common_dir / "conductor" / "config.json"
        try:
            cfg = cl.load_config(cfg_path, strict=True)
        except ValueError as exc:
            sys.stderr.write(f"ERROR: {exc}\n")
            return 2

    excluded: set[str] = {s.strip() for s in args.exclude_sessions.split(",") if s.strip()}
    coord_sess = str(cfg.get("coordinator_session") or "").strip()
    slug = str(cfg.get("project_slug") or "").strip()
    if coord_sess:
        excluded.add(coord_sess)
    if slug:
        excluded.add(f"conductor-{slug}")

    if args.from_config:
        if not slug:
            sys.stderr.write("WARN: --from-config requested but no project_slug is configured in conductor/config.json\n")
        if shutil.which("tmux") is None:
            sys.stderr.write("WARN: --from-config requested but tmux binary is not installed\n")

    explicit_sessions: list[str] = []
    for s in (x.strip() for x in args.tmux_sessions.split(",") if x.strip()):
        if s in excluded or s.startswith("conductor-"):
            sys.stderr.write(f"WARN: excluding coordinator/reserved session '{s}' from watched worker sessions\n")
            continue
        if s not in explicit_sessions:
            explicit_sessions.append(s)

    def resolve_watch_sessions() -> tuple[list[str], list[str]]:
        """Return (explicit_sessions, discovered_sessions) refreshed dynamically each cycle."""
        discovered: list[str] = []
        if args.from_config:
            cur_cfg = cfg
            if common_dir is not None:
                try:
                    cur_cfg = cl.load_config(common_dir / "conductor" / "config.json", strict=True)
                except ValueError:
                    cur_cfg = cfg
            for s in discover_active_worker_sessions(cur_cfg, excluded):
                if s not in explicit_sessions and s not in discovered:
                    discovered.append(s)
        return explicit_sessions, discovered

    with open(lock_file, "a+", encoding="utf-8") as lf:
        try:
            _acquire_watch_lock(lf.fileno())
        except BlockingIOError:
            lf.seek(0)
            holder = lf.read().strip()
            if args.init_cursor:
                sys.stderr.write(f"ERROR: WATCHER_ALREADY_RUNNING ({holder or 'unknown'}); stop live watcher before --init-cursor\n")
                return 2
            print(f"WATCHER_ALREADY_RUNNING {holder}".strip())
            return 73
        lf.seek(0)
        lf.truncate()
        lf.write(f"pid={os.getpid()} started={int(time.time())}\n")
        lf.flush()
        os.fsync(lf.fileno())

        if args.init_cursor:
            st = load_json_file(state_file)
            if args.watch:
                files, _ = expand_watch_targets(base_dir, args.watch)
                st["files"] = snapshot_files(files)
            else:
                files = []
                st.setdefault("files", {})
            exp_s, disc_s = resolve_watch_sessions()
            active_s = set(exp_s) | set(disc_s)
            if args.reset_tmux_fps or not isinstance(st.get("seen_tmux_fps"), dict):
                st["seen_tmux_fps"] = {}
            elif active_s:
                st["seen_tmux_fps"] = {k: v for k, v in st["seen_tmux_fps"].items() if k in active_s}
            save_json_file(state_file, st)
            print(f"CURSOR_INITIALIZED files={len(files)} state={state_file}")
            return 0

        state = load_json_file(state_file)
        has_baseline = "files" in state and isinstance(state["files"], dict)
        prev_files: dict[str, dict[str, int]] = state.get("files", {}) if has_baseline else {}
        seen_tmux: dict[str, str] = (
            {}
            if args.reset_tmux_fps
            else (state.get("seen_tmux_fps", {}) if isinstance(state.get("seen_tmux_fps"), dict) else {})
        )
        if args.reset_tmux_fps:
            state["seen_tmux_fps"] = {}
            save_json_file(state_file, state)

        if args.watch:
            files, watch_nodes = expand_watch_targets(base_dir, args.watch)
            if not has_baseline:
                prev_files = snapshot_files(files)
                state["files"] = prev_files
                state["seen_tmux_fps"] = seen_tmux
                save_json_file(state_file, state)
        else:
            watch_nodes = []

        stop_requested = False

        def _handle_stop(_signum: int, _frame: Any) -> None:
            nonlocal stop_requested
            stop_requested = True

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        def evaluate() -> tuple[list[dict[str, Any]], list[dict[str, str]], str, list[Path], Any]:
            if args.watch:
                cur_files, cur_nodes = expand_watch_targets(base_dir, args.watch)
                cur_snap = snapshot_files(cur_files)
                f_events = diff_file_snapshots(prev_files, cur_snap)
            else:
                cur_nodes = []
                cur_snap = None
                f_events = []

            exp_s, disc_s = resolve_watch_sessions()
            raw_alerts: list[dict[str, str]] = []
            if exp_s:
                raw_alerts.extend(inspect_tmux_sessions(exp_s, alert_missing=True))
            if disc_s:
                # Discovered sessions are active workers; avoid spurious missing alerts on clean shutdown
                raw_alerts.extend(inspect_tmux_sessions(disc_s, alert_missing=False))

            t_alerts: list[dict[str, str]] = []
            active_sessions_in_alert = set()
            for a in raw_alerts:
                sess = a["session"]
                active_sessions_in_alert.add(sess)
                if seen_tmux.get(sess) != a["fingerprint"]:
                    t_alerts.append(a)

            cleared_seen = False
            if explicit_sessions or args.from_config:
                # Clear fingerprints for sessions that resolved OR vanished (prevents lost alert if a replaced worker reuses the same name).
                for sess in list(seen_tmux.keys()):
                    if sess not in active_sessions_in_alert:
                        seen_tmux.pop(sess, None)
                        cleared_seen = True

            chk = run_check_cmd(args.check_cmd, base_dir) if args.check_cmd else ""
            if chk == "NO_EVENTS":
                chk = ""

            has_events = bool(f_events or t_alerts or chk)

            def commit_cursor() -> None:
                if has_events or cleared_seen:
                    # Preserve existing file cursor when running tmux-only (args.watch empty)!
                    if cur_snap is not None and has_events:
                        state["files"] = cur_snap
                    for a in t_alerts:
                        seen_tmux[a["session"]] = a["fingerprint"]
                    state["seen_tmux_fps"] = seen_tmux
                    save_json_file(state_file, state)

            return f_events, t_alerts, chk, cur_nodes, commit_cursor

        f_ev, t_al, chk_out, cur_nodes, commit_cursor = evaluate()
        if f_ev or t_al or chk_out:
            # Emit and flush BEFORE persisting cursor so cooperative SIGTERM can never lose a wakeup!
            print(format_events(f_ev, t_al, chk_out, args.json), flush=True)
            commit_cursor()
            return 0
        commit_cursor()
        if args.once or stop_requested:
            if not stop_requested:
                print("NO_EVENTS", flush=True)
            return 0

        watcher = make_watcher(args.backend, args.poll_interval)
        watcher.set_paths(cur_nodes)
        deadline = (time.monotonic() + args.timeout) if args.timeout > 0 else None
        poll_tmux = bool(explicit_sessions or args.from_config)
        eval_period = args.tmux_interval if (poll_tmux or args.check_cmd) else 60.0
        next_eval = time.monotonic() + eval_period
        try:
            while not stop_requested:
                now = time.monotonic()
                if deadline is not None:
                    rem_dl = deadline - now
                    if rem_dl <= 0:
                        print("NO_EVENTS", flush=True)
                        return 0
                else:
                    rem_dl = None
                rem_eval = max(0.0, next_eval - now)
                wait_s = rem_eval if rem_dl is None else min(rem_eval, rem_dl)
                # Cap individual sleep slice so cooperative SIGTERM returns promptly on all backends,
                # without running evaluate() faster than eval_period unless a filesystem event arrives.
                slice_cap = 0.5 if args.backend == "poll" else 1.0
                wait_s = min(wait_s, slice_cap)
                if wait_s > 0:
                    try:
                        got_fs = watcher.wait(wait_s)
                    except InterruptedError:
                        got_fs = False
                else:
                    got_fs = False
                if stop_requested:
                    return 0
                if not got_fs and time.monotonic() < next_eval:
                    continue
                if got_fs and args.coalesce > 0:
                    time.sleep(args.coalesce)
                f_ev, t_al, chk_out, new_nodes, commit_cursor = evaluate()
                next_eval = time.monotonic() + eval_period
                if f_ev or t_al or chk_out:
                    print(format_events(f_ev, t_al, chk_out, args.json), flush=True)
                    commit_cursor()
                    return 0
                commit_cursor()
                if stop_requested:
                    return 0
                watcher.set_paths(new_nodes)
            return 0
        finally:
            watcher.close()


if __name__ == "__main__":
    sys.exit(main())
