#!/usr/bin/env python3
"""Automated tests for watch-lanes.py, tmux-lane.sh, and check-env.sh."""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parent.parent
WATCH_PY = SKILL_DIR / "scripts" / "watch-lanes.py"
TMUX_SH = SKILL_DIR / "scripts" / "tmux-lane.sh"
CHECK_SH = SKILL_DIR / "scripts" / "check-env.sh"


def load_watch_module():
    spec = importlib.util.spec_from_file_location("watch_lanes", str(WATCH_PY))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def clean_env(tmux_tmpdir: Path | None = None, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in (
            "ORCHESTRATOR_DEPTH",
            "CONDUCTOR_EPOCH",
            "CONDUCTOR_EPOCH_SCOPE",
            "ANTIGRAVITY_CONVERSATION_ID",
            "ANTIGRAVITY_LS_ADDRESS",
            "ANTIGRAVITY_CSRF_TOKEN",
            "TMUX",
            "TMUX_PANE",
        )
    }
    if tmux_tmpdir is not None:
        env["TMUX_TMPDIR"] = str(tmux_tmpdir)
    env.update(extra)
    return env


class WatchAndTmuxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_watch_module()

    def test_detect_best_backend_matches_os(self) -> None:
        b = self.mod.detect_best_backend("auto")
        if platform.system() == "Darwin":
            self.assertEqual(b, "kqueue")
        elif platform.system() == "Linux":
            self.assertIn(b, ("inotify", "poll"))
        else:
            self.assertEqual(b, "poll")
        self.assertEqual(self.mod.detect_best_backend("poll"), "poll")

    def test_classify_codex_queued_question_and_timer_normalization(self) -> None:
        pane_a = """
? Task T1 updates schema.json and bumps fixture version to v2. Allow updating affected test fixtures?
  • Allow updating affected generated fixtures only
  • Keep frontend directory untouched

• Working (6m 21s • esc to interrupt) · 1 background terminal running

• Queued follow-up inputs
  ? 1 question · 19s
    ⇧← to answer
──────────────────────────────────────────────────────
› Ask Codex to do anything
  GPT-6.3-Astra high · ~/projects/demo
"""
        pane_b = pane_a.replace("6m 21s", "7m 05s").replace("19s", "52s")
        cls_a = self.mod.classify_tmux_pane(pane_a)
        cls_b = self.mod.classify_tmux_pane(pane_b)
        self.assertEqual(cls_a["state"], "WAITING_INPUT")
        self.assertEqual(cls_a["vendor"], "codex")
        self.assertEqual(cls_a["reason"], "codex_queued_question")
        self.assertIn("question", cls_a["excerpt"])
        # Running timers must NOT churn fingerprints and re-alert!
        self.assertEqual(
            self.mod._normalize_fingerprint_text(cls_a["excerpt"]),
            self.mod._normalize_fingerprint_text(cls_b["excerpt"]),
        )

    def test_classify_codex_expanded_modal(self) -> None:
        pane = """
  Task T1 updates schema.json. Proceed with fixture refresh?

  › 1. Allow updating affected generated fixtures only
    2. Keep frontend directory untouched
    3. Other

  enter submit   ⌃] skip   ⇧→ main prompt
"""
        cls = self.mod.classify_tmux_pane(pane)
        self.assertEqual(cls["state"], "WAITING_INPUT")
        self.assertEqual(cls["vendor"], "codex")
        self.assertEqual(cls["reason"], "codex_question_modal_open")

    def test_classify_claude_confirmation_prompt(self) -> None:
        pane = """
Bash command: git push origin main
Do you want to proceed?
  1. Yes
  2. No
Enter to select · Esc to cancel
"""
        cls = self.mod.classify_tmux_pane(pane)
        self.assertEqual(cls["state"], "WAITING_INPUT")
        self.assertEqual(cls["vendor"], "claude")
        self.assertEqual(cls["reason"], "claude_confirmation_prompt")

    def test_classify_working_idle_and_negative_ambiguous_fixtures(self) -> None:
        working_codex = """
• Working (2m 10s • esc to interrupt)
› Ask Codex to do anything
  GPT-6.3-Astra high
"""
        self.assertEqual(self.mod.classify_tmux_pane(working_codex)["state"], "WORKING")

        idle_codex = """
• Stopped as requested.
──────────────────────────────────────
› Ask Codex to do anything
  GPT-6.3-Astra high
"""
        self.assertEqual(self.mod.classify_tmux_pane(idle_codex)["state"], "IDLE")

        working_claude = """
✳ Proofing… (3m 6s · ↓ 7.4k tokens)
❯ 
  ⏵⏵ bypass permissions on · esc to interrupt
"""
        self.assertEqual(self.mod.classify_tmux_pane(working_claude)["state"], "WORKING")

        # Negative fixtures (prevent blind keypresses on misclassified/stale panes)
        zsh_pane = "user@host ~/projects/demo main\n❯\n"
        self.assertEqual(self.mod.classify_tmux_pane(zsh_pane)["state"], "UNKNOWN")
        self.assertEqual(self.mod.classify_tmux_pane(zsh_pane)["vendor"], "unknown")

        agy_plan_pane = "Antigravity CLI · Gemini 4 Neon · plan mode\n❯\n"
        cls_ap = self.mod.classify_tmux_pane(agy_plan_pane)
        self.assertEqual(cls_ap["state"], "UNKNOWN")
        self.assertEqual(cls_ap["vendor"], "agy")

        agy_confirm_pane = "Gemini 4 Neon\nPress enter to confirm\n"
        cls_ac = self.mod.classify_tmux_pane(agy_confirm_pane)
        self.assertEqual(cls_ac["state"], "UNKNOWN")
        self.assertEqual(cls_ac["vendor"], "agy")

        stale_claude_shell = "Do you want to proceed?\n1. Yes\n2. No\nuser@host ~/projects/demo %\n"
        cls_stale = self.mod.classify_tmux_pane(stale_claude_shell)
        self.assertEqual(cls_stale["state"], "UNKNOWN")

        claude_idle = "────────────────────────\n❯ \n────────────────────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
        cls_cl = self.mod.classify_tmux_pane(claude_idle)
        self.assertEqual(cls_cl["state"], "IDLE")
        self.assertEqual(cls_cl["vendor"], "claude")

        # Codex approval prompt with numbered options MUST classify as codex_approval_prompt (NOT modal!)
        codex_approval = (
            "Would you like to run the following command?\n"
            "  git push origin main\n"
            "› 1. Yes, proceed\n"
            "  2. No, cancel\n"
            "GPT-6.3-Astra high · ~/projects/demo\n"
        )
        cls_ca = self.mod.classify_tmux_pane(codex_approval)
        self.assertEqual(cls_ca["state"], "WAITING_INPUT")
        self.assertEqual(cls_ca["vendor"], "codex")
        self.assertEqual(cls_ca["reason"], "codex_approval_prompt")

        # Stale Codex menu followed by shell prompt MUST NOT classify as open modal!
        stale_codex_modal = "› 1. Yes\n  2. No\nuser@host ~/projects/demo %\n"
        cls_scm = self.mod.classify_tmux_pane(stale_codex_modal)
        self.assertEqual(cls_scm["state"], "UNKNOWN")

        # Claude edit prompt mentioning `.worktrees/agy-fix` MUST NOT be shadowed by agy match!
        claude_edit = (
            "Do you want to make this edit to .worktrees/agy-fix/app.py?\n"
            "❯ 1. Yes\n"
            "  2. No\n"
            "Enter to select · Esc to cancel\n"
        )
        cls_ce = self.mod.classify_tmux_pane(claude_edit)
        self.assertEqual(cls_ce["state"], "WAITING_INPUT")
        self.assertEqual(cls_ce["vendor"], "claude")
        self.assertEqual(cls_ce["reason"], "claude_confirmation_prompt")

        # Claude prompt mentioning `~/.codex` MUST NOT be shadowed by Codex match!
        claude_codex_path = (
            "Bash command: ls ~/.codex\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "  2. No\n"
            "Enter to select · Esc to cancel\n"
        )
        cls_ccp = self.mod.classify_tmux_pane(claude_codex_path)
        self.assertEqual(cls_ccp["state"], "WAITING_INPUT")
        self.assertEqual(cls_ccp["vendor"], "claude")
        self.assertEqual(cls_ccp["reason"], "claude_confirmation_prompt")

        # Highlighted menu visible alongside Working text MUST block send (WAITING_INPUT, NOT WORKING)!
        menu_plus_working = (
            "• Working (12s)\n"
            "❯ 1. Approve\n"
            "  2. Cancel\n"
        )
        self.assertEqual(self.mod.classify_tmux_pane(menu_plus_working)["state"], "WAITING_INPUT")

        # Stale Codex idle / Working / Claude confirmation footer followed by live shell prompt MUST return UNKNOWN!
        stale_codex_idle = "› Ask Codex to do anything\nuser@host ~/projects/demo %\n"
        self.assertEqual(self.mod.classify_tmux_pane(stale_codex_idle)["state"], "UNKNOWN")

        stale_working_shell = "• Working (2m 10s • esc to interrupt)\nuser@host ~/projects/demo %\n"
        self.assertEqual(self.mod.classify_tmux_pane(stale_working_shell)["state"], "UNKNOWN")

        stale_claude_footer_chevron = (
            "Do you want to proceed?\n"
            "  1. Yes\n"
            "  2. No\n"
            "Enter to select · Esc to cancel\n"
            "❯\n"
        )
        self.assertEqual(self.mod.classify_tmux_pane(stale_claude_footer_chevron)["state"], "UNKNOWN")

        # Live bare shell foreground command MUST return UNKNOWN on stale IDLE/WORKING,
        # while STILL catching live WAITING_INPUT prompts (stock bash 3.2 compound --cmd runs as 'bash'!).
        cls_shell_cmd = self.mod.classify_tmux_pane(idle_codex, pane_command="-zsh")
        self.assertEqual(cls_shell_cmd["state"], "UNKNOWN")
        self.assertEqual(cls_shell_cmd["reason"], "shell_prompt_active")

        cls_bash_live_menu = self.mod.classify_tmux_pane(claude_codex_path, pane_command="bash")
        self.assertEqual(cls_bash_live_menu["state"], "WAITING_INPUT")
        self.assertEqual(cls_bash_live_menu["reason"], "claude_confirmation_prompt")

        # --pane-command="-zsh" via CLI (leading hyphen) MUST NOT trigger argparse exit 2!
        r_dash_cmd = subprocess.run(
            [sys.executable, "-B", str(WATCH_PY), "--classify-stdin", "--pane-command=-zsh"],
            input=idle_codex,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_dash_cmd.returncode, 0, r_dash_cmd.stderr)
        self.assertEqual(json.loads(r_dash_cmd.stdout)["reason"], "shell_prompt_active")

        # Reasoning effort detection invariants (Claude banner/thinking/switch & Codex footer):
        self.assertEqual(
            self.mod.detect_pane_effort("▝▜██████▀  Opus 5.6 · Claude Ultra\n❯\n", vendor="claude"),
            "default",
        )
        self.assertEqual(
            self.mod.detect_pane_effort("▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n❯\n", vendor="claude"),
            "high",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 · Claude Ultra\n❯ /effort high\nEffort is set to high\n❯\n",
                vendor="claude",
            ),
            "high",
        )
        self.assertEqual(
            self.mod.detect_pane_effort("✳ Improvising… (thinking with high effort)\n❯\n", vendor="claude"),
            "high",
        )
        self.assertEqual(
            self.mod.detect_pane_effort("› Ask Codex to do anything\n  GPT-6.3-Astra high · ~/projects/demo\n", vendor="codex"),
            "high",
        )
        self.assertEqual(
            self.mod.detect_pane_effort("› Ask Codex to do anything\n  GPT-6.3-Astra medium · ~/projects/demo\n", vendor="codex"),
            "medium",
        )
        self.assertEqual(
            self.mod.detect_pane_effort("Discussing Opus 5.6 performance in prose\n❯\n", vendor="claude"),
            "",
        )
        # Negative fixtures (Council R1/R2): prose, assistant bullets, bare output without /effort, diff lines, quotes, and old Codex footer above prompt MUST NOT spoof effort!
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 · Claude Ultra\nThe docs say Effort is set to high for this example.\n❯\n",
                vendor="claude",
            ),
            "default",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 with low effort · Claude Ultra\n● Effort is set to high.\n❯\n",
                vendor="claude",
            ),
            "low",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 with low effort · Claude Ultra\nSet effort level to high\n❯\n",
                vendor="claude",
            ),
            "low",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 · Claude Ultra\n+▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n❯\n",
                vendor="claude",
            ),
            "default",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                'The brief mentions "thinking with high effort" in quotes.\n❯\n',
                vendor="claude",
            ),
            "",
        )
        self.assertEqual(
            self.mod.detect_pane_effort("❯ /effort low\n  ⎿  Set effort level to low\n❯\n", vendor="claude"),
            "low",
        )
        # Bash tool output indented with `⎿` MUST NOT spoof Claude effort without preceding `❯ /effort`!
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 with low effort · Claude Ultra\n● Bash(echo 'Set effort level to high')\n  ⎿  Set effort level to high\n❯\n",
                vendor="claude",
            ),
            "low",
        )
        self.assertEqual(
            self.mod.detect_pane_effort("› \nExample GPT-6.3-Astra high · docs\n", vendor="codex"),
            "",
        )
        # Old Codex footer ABOVE current `›` prompt (with or without space) or ABOVE active WORKING MUST NOT match!
        self.assertEqual(
            self.mod.detect_pane_effort(
                "  GPT-6.3-Astra high · ~/projects/demo\n› Ask Codex to do anything\n",
                vendor="codex",
            ),
            "",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                "  GPT-6.3-Astra high · ~/projects/demo\n›Ask Codex to do anything\n",
                vendor="codex",
            ),
            "",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                "GPT-6.3-Astra high · ~/projects/demo\n• Working (12s • esc to interrupt)\n",
                vendor="codex",
            ),
            "",
        )
        # Positive: live Codex footer strictly BELOW active WORKING indicator DOES match!
        self.assertEqual(
            self.mod.detect_pane_effort(
                "• Working (12s • esc to interrupt)\n  GPT-6.3-Astra high · ~/projects/demo\n",
                vendor="codex",
            ),
            "high",
        )
        # Negative (Council R3 B2b): Claude markdown list bullet or indented blockquote transcript MUST NOT override low banner!
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 with low effort · Claude Ultra\n● Examples\n  • Analysis (thinking with high effort)\n❯\n  bypass permissions on (shift+tab to cycle)\n",
                vendor="claude",
            ),
            "low",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 with low effort · Claude Ultra\n● Here is a sample transcript:\n  > /effort high\n  Effort is set to high.\n❯\n  bypass permissions on (shift+tab to cycle)\n",
                vendor="claude",
            ),
            "low",
        )
        self.assertEqual(
            self.mod.detect_pane_effort(
                "▝▜██████▀  Opus 5.6 with low effort · Claude Ultra\n● Here is a sample transcript:\n  ❯ /effort high\n  Effort is set to high.\n❯\n  bypass permissions on (shift+tab to cycle)\n",
                vendor="claude",
            ),
            "low",
        )
        # Mixed-vendor transcript (Council R4 B2a): quoted Codex output inside active Claude pane MUST resolve to claude/low!
        mixed_claude_quoting_codex = (
            "▝▜██████▀  Opus 5.6 with low effort · Claude Ultra\n"
            "● Here is a sample transcript:\n"
            "  › Ask Codex to do anything\n"
            "  GPT-6.3-Astra high · ~/projects/demo\n"
            "❯\n"
            "  bypass permissions on (shift+tab to cycle)\n"
        )
        cls_mixed = self.mod.classify_tmux_pane(mixed_claude_quoting_codex, pane_command="claude")
        self.assertEqual(cls_mixed["state"], "IDLE")
        self.assertEqual(cls_mixed["vendor"], "claude")
        self.assertEqual(self.mod.classify_tmux_pane(mixed_claude_quoting_codex)["vendor"], "claude")
        self.assertEqual(self.mod.detect_pane_effort(mixed_claude_quoting_codex, vendor="claude"), "low")
        self.assertEqual(self.mod.detect_pane_effort(mixed_claude_quoting_codex, vendor=""), "low")
        self.assertEqual(self.mod.detect_pane_effort(mixed_claude_quoting_codex, vendor="codex"), "")

        # Historical Claude spinner followed by completed turns (Council R4 B2b) MUST NOT authorize dispatch!
        historical_spinner = (
            "✳ Improvising… (thinking with high effort)\n"
            "● Done.\n"
            "❯ Next task\n"
            "● Finished.\n"
            "❯\n"
            "  bypass permissions on (shift+tab to cycle)\n"
        )
        self.assertEqual(self.mod.detect_pane_effort(historical_spinner, vendor="claude"), "")
        # Active Claude spinner with only bottom chrome following DOES authorize!
        active_spinner = (
            "✳ Improvising… (thinking with high effort)\n"
            "────────────────────────────────────────\n"
            "❯\n"
            "  bypass permissions on · esc to interrupt\n"
        )
        self.assertEqual(self.mod.detect_pane_effort(active_spinner, vendor="claude"), "high")
        # Explicit downgrade separated by 4+ blank lines MUST override earlier high banner!
        downgrade_blank_lines = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "❯ /effort low\n\n\n\n\n"
            "  ⎿  Set effort level to low\n"
            "❯\n"
        )
        self.assertEqual(self.mod.detect_pane_effort(downgrade_blank_lines, vendor="claude"), "low")
        # Ambiguous newer /effort command without recognized confirmation MUST invalidate older high banner!
        ambiguous_effort_cmd = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "❯ /effort\n"
            "  ⎿  (cancelled)\n"
            "❯\n"
        )
        self.assertEqual(self.mod.detect_pane_effort(ambiguous_effort_cmd, vendor="claude"), "")

        # Known unsupported foreground vendor (`agy`) with historical Codex or Claude scrollback MUST stay UNKNOWN/agy (Council R5 B2a)!
        agy_over_codex = (
            "› Ask Codex to do anything\n"
            "  GPT-6.3-Astra high · ~/projects/demo\n"
            "Antigravity CLI · Gemini 4 Neon · plan mode\n"
            "Thinking...\n"
        )
        cls_agy_cdx = self.mod.classify_tmux_pane(agy_over_codex, pane_command="agy")
        self.assertEqual(cls_agy_cdx["state"], "UNKNOWN")
        self.assertEqual(cls_agy_cdx["vendor"], "agy")
        agy_over_claude = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "❯\n"
            "  bypass permissions on (shift+tab to cycle)\n"
            "Antigravity CLI · Gemini 4 Neon · plan mode\n"
        )
        cls_agy_cl = self.mod.classify_tmux_pane(agy_over_claude, pane_command="agy")
        self.assertEqual(cls_agy_cl["state"], "UNKNOWN")
        self.assertEqual(cls_agy_cl["vendor"], "agy")
        # Conflicting foreground command (`claude` over historical Codex idle) MUST NOT authorize codex!
        cls_cl_over_cdx = self.mod.classify_tmux_pane(
            "› Ask Codex to do anything\n  GPT-6.3-Astra high · ~/projects/demo\n",
            pane_command="claude",
        )
        self.assertEqual(cls_cl_over_cdx["state"], "UNKNOWN")
        self.assertEqual(cls_cl_over_cdx["vendor"], "claude")

        # Wrapped active Claude spinner footer & standalone `esc to interrupt` MUST override stale high banner (Council R5 B2b)!
        wrapped_low_spinner = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "✳ Improvising… (thinking with low effort)\n"
            "────────────────────────────────────────\n"
            "❯\n"
            "  bypass permissions on ·\n"
            "  esc to interrupt\n"
        )
        self.assertEqual(self.mod.classify_tmux_pane(wrapped_low_spinner, pane_command="claude")["state"], "WORKING")
        self.assertEqual(self.mod.detect_pane_effort(wrapped_low_spinner, vendor="claude"), "low")
        standalone_interrupt_low = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "✳ Improvising… (thinking with low effort)\n"
            "❯\n"
            "  esc to interrupt\n"
        )
        self.assertEqual(self.mod.detect_pane_effort(standalone_interrupt_low, vendor="claude"), "low")
        # Contradictory newer spinner that cannot be validated as active MUST fail closed instead of restoring stale high banner!
        contradictory_unvalidated_spinner = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "✳ Improvising… (thinking with low effort)\n"
            "● Done.\n"
            "❯\n"
            "  bypass permissions on (shift+tab to cycle)\n"
        )
        self.assertEqual(self.mod.detect_pane_effort(contradictory_unvalidated_spinner, vendor="claude"), "")
        # Ordinal satisfaction: xhigh/max satisfies high; default/medium does NOT satisfy high!
        self.assertTrue(self.mod.effort_satisfies("xhigh", "high"))
        self.assertTrue(self.mod.effort_satisfies("max", "high"))
        self.assertTrue(self.mod.effort_satisfies("high", "high"))
        self.assertFalse(self.mod.effort_satisfies("default", "high"))
        self.assertFalse(self.mod.effort_satisfies("medium", "high"))
        self.assertFalse(self.mod.effort_satisfies("", "high"))

        # Active bottom numbered-menu parser unit invariants (R5-B2 / M1 / M3):
        # 1. Real Codex approval prompt with "Press enter to confirm or esc to cancel" footer & status bar MUST parse!
        codex_real_modal = (
            "Would you like to run the following command?\n"
            "$ pytest tests/\n"
            "› 1. Yes, proceed (y)\n"
            "  2. Yes, and don't ask again\n"
            "  3. No, cancel (esc)\n"
            "\n"
            "Press enter to confirm or esc to cancel\n"
            "GPT-6.3-Astra high · ~/projects/demo · ? for shortcuts\n"
        )
        cm = self.mod.parse_active_bottom_menu(codex_real_modal)
        self.assertEqual(cm["options"], [1, 2, 3])
        self.assertEqual(cm["current"], 1)
        self.assertTrue(cm["has_highlight"])
        self.assertTrue(bool(cm["sig"]))

        # 2. Astra R5-B2 exact repro: newer unnumbered [Y/n] or Waiting for permission below menu MUST reject!
        stale_plus_yn = (
            "Bash command: ls\n"
            "Do you want to proceed?\n"
            "  1. Yes\n"
            "❯ 2. No\n"
            "Enter to select · Esc to cancel\n"
            "\n"
            "Bash command: git push\n"
            "Continue? [Y/n]\n"
        )
        self.assertEqual(self.mod.parse_active_bottom_menu(stale_plus_yn)["options"], [])
        stale_plus_wait = (
            "Bash command: ls\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "  2. No\n"
            "Enter to select · Esc to cancel\n"
            "Waiting for permission\n"
        )
        self.assertEqual(self.mod.parse_active_bottom_menu(stale_plus_wait)["options"], [])

        # 3. Full-context signature catches changes ABOVE the last 4 lines (M3):
        long_a = (
            "Bash command:\n"
            "echo safe_step_1\n"
            "echo step_2\n"
            "echo step_3\n"
            "echo step_4\n"
            "echo step_5\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "  2. No\n"
            "Enter to select · Esc to cancel\n"
        )
        long_b = long_a.replace("echo safe_step_1", "rm -rf /important_data")
        sig_a = self.mod.parse_active_bottom_menu(long_a)["sig"]
        sig_b = self.mod.parse_active_bottom_menu(long_b)["sig"]
        self.assertTrue(sig_a and sig_b and sig_a != sig_b)

        # 4. Astra R7-B2 + Fable N4: free-text suffix after "Press enter to confirm" and malformed "?for shortcutsXYZ" MUST reject!
        stale_plus_prod_confirm = (
            "Bash command: ls\n"
            "Do you want to proceed?\n"
            "  1. Yes\n"
            "❯ 2. No\n"
            "Enter to select · Esc to cancel\n"
            "\n"
            "Press enter to confirm deployment to production\n"
        )
        self.assertEqual(self.mod.parse_active_bottom_menu(stale_plus_prod_confirm)["options"], [])
        self.assertEqual(
            self.mod.parse_active_bottom_menu(codex_real_modal.replace("? for shortcuts", "?for shortcutsXYZ"))["options"],
            [],
        )

        # 5. Fable N1 & N5: Codex question modal footer ("enter submit   ⌃] skip   ⇧→ main prompt")
        #    and standalone "? for shortcuts" line MUST parse!
        codex_q_modal = (
            "Question 1/1\n"
            "Choose a strategy:\n"
            "› 1. Option A\n"
            "  2. Option B\n"
            "enter submit   ⌃] skip   ⇧→ main prompt\n"
            "? for shortcuts\n"
        )
        qm = self.mod.parse_active_bottom_menu(codex_q_modal)
        self.assertEqual(qm["options"], [1, 2])
        self.assertEqual(qm["current"], 1)
        self.assertTrue(qm["has_highlight"] and bool(qm["sig"]))

        # 6. Fable N3: spinner timer tick keeps sig stable, while real command text "sleep 5s" -> "sleep 9s" changes sig!
        spin_1 = "• Working (6m 21s • esc to interrupt)\nBash command: sleep 5s\nDo you want to proceed?\n❯ 1. Yes\n  2. No\nEnter to select · Esc to cancel\n"
        spin_2 = spin_1.replace("6m 21s", "6m 22s")
        spin_cmd_swap = spin_1.replace("sleep 5s", "sleep 9s")
        self.assertEqual(self.mod.parse_active_bottom_menu(spin_1)["sig"], self.mod.parse_active_bottom_menu(spin_2)["sig"])
        self.assertNotEqual(self.mod.parse_active_bottom_menu(spin_1)["sig"], self.mod.parse_active_bottom_menu(spin_cmd_swap)["sig"])

        # 7. Multi-question Codex modal ("⇧← next question" footer) MUST parse cleanly!
        codex_multi_q = (
            "  1 of 3\n"
            "  Pick option:\n"
            "  › 1. Option A\n"
            "    2. Option B\n"
            "    3. Other\n"
            "  enter submit   ⌃] skip   ⇧→ main prompt\n"
            "  ⇧← next question\n"
        )
        mq = self.mod.parse_active_bottom_menu(codex_multi_q)
        self.assertEqual(mq["options"], [1, 2, 3])
        self.assertEqual(mq["current"], 1)
        self.assertTrue(mq["has_highlight"] and bool(mq["sig"]))

    def test_quota_and_rate_limit_detection(self) -> None:
        # 1. Exact Codex 429 / Exceeded retry limit alongside `esc to interrupt` MUST return RATE_LIMITED, NOT WORKING!
        codex_429_a = (
            "• Server is busy, reconnecting 1/5 (54m 28s • esc to interrupt) · 1 background…\n"
            "  └ Exceeded retry limit, last status: 429 Too Many Requests\n"
            "› Ask Codex to do anything\n"
            "  GPT-6.3-Astra high · ~/projects/demo · Main [default]\n"
        )
        codex_429_b = codex_429_a.replace("1/5 (54m 28s", "2/5 (55m 08s")
        cls_a = self.mod.classify_tmux_pane(codex_429_a, pane_command="codex")
        cls_b = self.mod.classify_tmux_pane(codex_429_b, pane_command="codex")
        self.assertEqual(cls_a["state"], "RATE_LIMITED")
        self.assertEqual(cls_a["vendor"], "codex")
        self.assertEqual(cls_a["reason"], "quota_or_rate_limit")
        self.assertEqual(
            self.mod._normalize_fingerprint_text(cls_a["excerpt"]),
            self.mod._normalize_fingerprint_text(cls_b["excerpt"]),
        )

        # 2. Claude quota banner -> RATE_LIMITED (claude)
        claude_limit = (
            "✕ You've hit your limit · resets 2pm\n"
            "❯ \n"
            "bypass permissions on (shift+tab to cycle)\n"
        )
        cls_c = self.mod.classify_tmux_pane(claude_limit, pane_command="claude")
        self.assertEqual(cls_c["state"], "RATE_LIMITED")
        self.assertEqual(cls_c["vendor"], "claude")

        # 3. Gemini / Agy RESOURCE_EXHAUSTED banner -> RATE_LIMITED (agy), including over historical Codex/Claude scrollback (Council R6 B2a)
        agy_limit = (
            "ERROR: RESOURCE_EXHAUSTED: You have exhausted your capacity\n"
            "Gemini 4 Neon · Antigravity\n"
        )
        cls_g = self.mod.classify_tmux_pane(agy_limit, pane_command="agy")
        self.assertEqual(cls_g["state"], "RATE_LIMITED")
        self.assertEqual(cls_g["vendor"], "agy")
        agy_limit_over_codex = (
            "› Ask Codex to do anything\n"
            "  GPT-6.3-Astra high · ~/projects/demo\n"
            + agy_limit
        )
        cls_gc = self.mod.classify_tmux_pane(agy_limit_over_codex, pane_command="agy")
        self.assertEqual(cls_gc["state"], "RATE_LIMITED")
        self.assertEqual(cls_gc["vendor"], "agy")
        self.assertEqual(self.mod.classify_tmux_pane(agy_limit_over_codex)["vendor"], "agy")
        self.assertEqual(self.mod.detect_pane_effort(agy_limit_over_codex), "")
        self.assertEqual(self.mod.detect_pane_effort(agy_limit_over_codex, vendor="agy"), "")
        self.assertEqual(self.mod.detect_pane_effort(agy_limit_over_codex, vendor="codex"), "")
        agy_limit_over_claude = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "❯\n"
            "  bypass permissions on (shift+tab to cycle)\n"
            + agy_limit
        )
        cls_gl = self.mod.classify_tmux_pane(agy_limit_over_claude, pane_command="agy")
        self.assertEqual(cls_gl["state"], "RATE_LIMITED")
        self.assertEqual(cls_gl["vendor"], "agy")
        self.assertEqual(self.mod.classify_tmux_pane(agy_limit_over_claude)["vendor"], "agy")
        self.assertEqual(self.mod.detect_pane_effort(agy_limit_over_claude), "")
        self.assertEqual(self.mod.detect_pane_effort(agy_limit_over_claude, vendor="agy"), "")
        # Even without an Antigravity footer line:
        # - recognized foreground pane_command="agy" owns RATE_LIMITED (agy),
        # - empty or wrapper pane_command ("python3") MUST NOT inherit pre-quota Claude/Codex context (returns unknown),
        # - recognized foreground pane_command="claude"/"codex" preserves vendor diagnostics,
        # - and pre-quota effort evidence MUST NOT survive the intervening quota boundary until re-corroborated.
        bare_rl_over_claude = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "❯\n"
            "  bypass permissions on (shift+tab to cycle)\n"
            "ERROR: RESOURCE_EXHAUSTED: You have exhausted your capacity\n"
        )
        cls_bare_rl = self.mod.classify_tmux_pane(bare_rl_over_claude, pane_command="agy")
        self.assertEqual(cls_bare_rl["state"], "RATE_LIMITED")
        self.assertEqual(cls_bare_rl["vendor"], "agy")
        for wr_cmd in ("", "python3"):
            cls_wr = self.mod.classify_tmux_pane(bare_rl_over_claude, pane_command=wr_cmd)
            self.assertEqual(cls_wr["state"], "RATE_LIMITED", f"cmd={wr_cmd!r}")
            self.assertEqual(cls_wr["vendor"], "unknown", f"cmd={wr_cmd!r}")
        cls_cl_fg = self.mod.classify_tmux_pane(bare_rl_over_claude, pane_command="claude")
        self.assertEqual(cls_cl_fg["state"], "RATE_LIMITED")
        self.assertEqual(cls_cl_fg["vendor"], "claude")
        self.assertEqual(self.mod.detect_pane_effort(bare_rl_over_claude), "")
        self.assertEqual(self.mod.detect_pane_effort(bare_rl_over_claude, vendor="claude"), "")
        self.assertEqual(
            self.mod.detect_pane_effort(
                bare_rl_over_claude + "❯ /effort high\nSet effort level to high\n",
                vendor="claude",
            ),
            "high",
        )

        bare_rl_over_codex = (
            "› Ask Codex to do anything\n"
            "  GPT-6.3-Astra high · ~/projects/demo\n"
            "ERROR: RESOURCE_EXHAUSTED: You have exhausted your capacity\n"
        )
        self.assertEqual(self.mod.classify_tmux_pane(bare_rl_over_codex, pane_command="agy")["vendor"], "agy")
        for wr_cmd in ("", "python3"):
            cls_wcx = self.mod.classify_tmux_pane(bare_rl_over_codex, pane_command=wr_cmd)
            self.assertEqual(cls_wcx["state"], "RATE_LIMITED", f"cmd={wr_cmd!r}")
            self.assertEqual(cls_wcx["vendor"], "unknown", f"cmd={wr_cmd!r}")
        self.assertEqual(self.mod.classify_tmux_pane(bare_rl_over_codex, pane_command="codex")["vendor"], "codex")
        self.assertEqual(self.mod.detect_pane_effort(bare_rl_over_codex), "")
        self.assertEqual(self.mod.detect_pane_effort(bare_rl_over_codex, vendor="codex"), "")

        # 3b. Paired single-line vs terminal-wrapped multiline quota boundaries MUST invalidate pre-quota effort identically (Council R8 B2a)
        claude_unwrapped_rl = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "✕ You've hit your limit · resets 2pm\n"
            "❯\n"
            "bypass permissions on (shift+tab to cycle)\n"
        )
        claude_wrapped_rl = (
            "▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\n"
            "✕ You've hit your\n"
            "limit · resets 2pm\n"
            "❯\n"
            "bypass permissions on (shift+tab to cycle)\n"
        )
        for label, fx in (("claude_unwrapped", claude_unwrapped_rl), ("claude_wrapped", claude_wrapped_rl)):
            for cmd in ("claude", "python3", ""):
                cls_f = self.mod.classify_tmux_pane(fx, pane_command=cmd)
                self.assertEqual(cls_f["state"], "RATE_LIMITED", f"{label} cmd={cmd!r}")
                self.assertEqual(cls_f["vendor"], "claude", f"{label} cmd={cmd!r}")
            self.assertEqual(self.mod.detect_pane_effort(fx), "", label)
            self.assertEqual(self.mod.detect_pane_effort(fx, vendor="claude"), "", label)
            self.assertEqual(
                self.mod.detect_pane_effort(fx + "❯ /effort high\nSet effort level to high\n", vendor="claude"),
                "high",
                f"{label} fresh post-quota /effort",
            )

        codex_unwrapped_rl = (
            "› Ask Codex to do anything\n"
            "  GPT-6.3-Astra high · ~/projects/demo\n"
            "ERROR: Request to upstream model endpoint failed with HTTP status 429 Too Many Requests\n"
        )
        codex_wrapped_rl = (
            "› Ask Codex to do anything\n"
            "  GPT-6.3-Astra high · ~/projects/demo\n"
            "ERROR: Request to upstream model endpoint failed with HTTP status 429 Too Many\n"
            "Requests\n"
        )
        for label, fx in (("codex_unwrapped", codex_unwrapped_rl), ("codex_wrapped", codex_wrapped_rl)):
            cls_cdx = self.mod.classify_tmux_pane(fx, pane_command="codex")
            self.assertEqual(cls_cdx["state"], "RATE_LIMITED", label)
            self.assertEqual(cls_cdx["vendor"], "codex", label)
            for wr_cmd in ("python3", ""):
                cls_w = self.mod.classify_tmux_pane(fx, pane_command=wr_cmd)
                self.assertEqual(cls_w["state"], "RATE_LIMITED", f"{label} cmd={wr_cmd!r}")
                self.assertEqual(cls_w["vendor"], "unknown", f"{label} cmd={wr_cmd!r}")
            self.assertEqual(self.mod.detect_pane_effort(fx), "", label)
            self.assertEqual(self.mod.detect_pane_effort(fx, vendor="codex"), "", label)
            self.assertEqual(
                self.mod.detect_pane_effort(
                    fx + "› Ask Codex to do anything\n  GPT-6.3-Astra high · ~/projects/demo\n",
                    vendor="codex",
                ),
                "high",
                f"{label} fresh post-quota footer",
            )

        # 4. Negative: bare shell with stale 429 output MUST stay UNKNOWN (never false-alarm!)
        self.assertEqual(self.mod.classify_tmux_pane(codex_429_a, pane_command="-zsh")["state"], "UNKNOWN")

        # 5. Negative: ordinary test/code log mentioning HTTP 429 MUST stay WORKING!
        normal_429_test = (
            "  PASS tests/http_retry.test.ts (handles status 429 retry)\n"
            "• Working (12s • esc to interrupt)\n"
            "› Ask Codex to do anything\n"
            "  GPT-6.3-Astra high · ~/projects/demo\n"
        )
        self.assertEqual(self.mod.classify_tmux_pane(normal_429_test, pane_command="codex")["state"], "WORKING")

    def test_file_watcher_native_and_poll_wake_on_write(self) -> None:
        for backend in ("auto", "poll"):
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                doc = td_path / "coord.md"
                doc.write_text("# init\n", encoding="utf-8")
                state_f = td_path / "state.json"
                lock_f = td_path / "watch.lock"

                r0 = subprocess.run(
                    [
                        sys.executable, str(WATCH_PY),
                        "--repo", str(td_path), "--watch", "coord.md",
                        "--state-file", str(state_f), "--lock-file", str(lock_f),
                        "--init-cursor",
                    ],
                    capture_output=True, text=True, check=True,
                )
                self.assertIn("CURSOR_INITIALIZED", r0.stdout)

                def writer():
                    time.sleep(0.35)
                    with open(doc, "a", encoding="utf-8") as f:
                        f.write("## done\n")

                t = threading.Thread(target=writer, daemon=True)
                t.start()
                r1 = subprocess.run(
                    [
                        sys.executable, str(WATCH_PY),
                        "--repo", str(td_path), "--watch", "coord.md",
                        "--backend", backend, "--poll-interval", "0.1", "--coalesce", "0.1",
                        "--state-file", str(state_f), "--lock-file", str(lock_f),
                        "--timeout", "5", "--json",
                    ],
                    capture_output=True, text=True, check=True,
                )
                t.join(timeout=2)
                payload = json.loads(r1.stdout)
                self.assertEqual(len(payload["file_events"]), 1, f"backend={backend}")
                self.assertEqual(payload["file_events"][0]["kind"], "FILE_CHANGED")

                r2 = subprocess.run(
                    [
                        sys.executable, str(WATCH_PY),
                        "--repo", str(td_path), "--watch", "coord.md",
                        "--state-file", str(state_f), "--lock-file", str(lock_f),
                        "--once",
                    ],
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(r2.stdout.strip(), "NO_EVENTS")

    def test_tmux_lane_slug_and_readme_quickstart_empty_heavy_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "My_Cool_App"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            env = clean_env()

            r1 = subprocess.run([str(TMUX_SH), "slug", "--repo", str(repo)], env=env, capture_output=True, text=True, check=True)
            self.assertIn("slug=my-cool-app", r1.stdout)
            self.assertIn("status=default", r1.stdout)

            r2 = subprocess.run([str(TMUX_SH), "slug", "--repo", str(repo), "--set", "Demo_App!"], env=env, capture_output=True, text=True, check=True)
            self.assertIn("SLUG_SAVED slug=demo-app", r2.stdout)

            r3 = subprocess.run([str(TMUX_SH), "slug", "--repo", str(repo)], env=env, capture_output=True, text=True, check=True)
            self.assertIn("slug=demo-app", r3.stdout)
            self.assertIn("status=configured", r3.stdout)

            # Exact README Quick Start command with --set-heavy-lock "" must succeed!
            r_qs = subprocess.run(
                [
                    str(TMUX_SH), "config", "--repo", str(repo),
                    "--set-slug", "myproj",
                    "--set-coordinator-vendor", "agy",
                    "--set-heavy-lock", "",
                ],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn("CONFIG_SAVED", r_qs.stdout)
            cfg1 = json.loads(subprocess.check_output([str(TMUX_SH), "config", "--repo", str(repo)], env=env, text=True))
            self.assertEqual(cfg1["heavy_lock_cmd"], "")
            self.assertEqual(cfg1["coordinator_session"], "conductor-myproj")

            # Set heavy_lock_cmd, then clear it back to ""
            subprocess.run([str(TMUX_SH), "config", "--repo", str(repo), "--set-heavy-lock", "tools/heavy.sh"], env=env, check=True, capture_output=True)
            cfg2 = json.loads(subprocess.check_output([str(TMUX_SH), "config", "--repo", str(repo)], env=env, text=True))
            self.assertEqual(cfg2["heavy_lock_cmd"], "tools/heavy.sh")
            subprocess.run([str(TMUX_SH), "config", "--repo", str(repo), "--set-heavy-lock", ""], env=env, check=True, capture_output=True)
            cfg3 = json.loads(subprocess.check_output([str(TMUX_SH), "config", "--repo", str(repo)], env=env, text=True))
            self.assertEqual(cfg3["heavy_lock_cmd"], "")

            st = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True, check=True)
            self.assertEqual(st.stdout.strip(), "")

    def test_check_env_watcher_council_min_and_snapshot_credential_rejection(self) -> None:
        res = subprocess.run([str(CHECK_SH), "--mode", "council", "--show-install"], env=clean_env(), capture_output=True, text=True)
        self.assertIn(res.returncode, (0, 3), res.stdout + res.stderr)
        self.assertIn("file_watcher", res.stdout)
        self.assertIn("need>=2 for council", res.stdout)
        self.assertIn("Companion Skills", res.stdout)
        self.assertIn("codebase-design", res.stdout)
        self.assertIn("cua-driver", res.stdout)

        with tempfile.TemporaryDirectory() as td:
            # Credential-bearing proxy URL MUST be rejected without printing password
            r_bad = subprocess.run(
                [str(CHECK_SH), "--snapshot-env"],
                env=clean_env(CONDUCTOR_STATE_HOME=td, HTTP_PROXY="http://alice:mysecretpw@proxy.example.test:8080"),
                capture_output=True, text=True,
            )
            self.assertEqual(r_bad.returncode, 2)
            self.assertIn("embedded credentials", r_bad.stderr)
            self.assertNotIn("mysecretpw", r_bad.stderr)
            self.assertFalse((Path(td) / "host.env").exists())

            # Clean proxy URL succeeds with 0600 permissions
            r_ok = subprocess.run(
                [str(CHECK_SH), "--snapshot-env"],
                env=clean_env(CONDUCTOR_STATE_HOME=td, HTTP_PROXY="http://proxy.example.test:8080", HTTPS_PROXY=""),
                capture_output=True, text=True, check=True,
            )
            self.assertIn("SNAPSHOT_OK", r_ok.stdout)
            host_env = Path(td) / "host.env"
            self.assertTrue(host_env.is_file())
            self.assertEqual(host_env.stat().st_mode & 0o777, 0o600)
            self.assertIn("proxy.example.test:8080", host_env.read_text(encoding="utf-8"))

    def test_companion_skills_manifest_valid(self) -> None:
        manifest_path = SKILL_DIR / "companion-skills.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(data.get("schema_version"), 1)
        names = {s["name"] for s in data["skills"]}
        for required in ("codebase-design", "improve-codebase-architecture", "code-review", "tdd", "cua-driver"):
            self.assertIn(required, names)
        for s in data["skills"]:
            self.assertTrue(s.get("install_cmd"), f"missing install_cmd for {s['name']}")
            self.assertNotIn("\n", s["install_cmd"], f"install_cmd should be clean single line for {s['name']}")
            self.assertIn("Darwin", s.get("platforms", []))
            self.assertIn("Linux", s.get("platforms", []))

    def test_watch_lanes_excludes_coordinator_preserves_file_cursor_and_locks_init_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            cfg = repo / ".git" / "conductor" / "config.json"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(
                json.dumps({"protocol_version": 2, "project_slug": "demo", "coordinator_session": "conductor-demo"}),
                encoding="utf-8",
            )
            existing_files_cursor = {"coord.md": {"size": 42, "mtime_ns": 123, "ino": 1}}
            state_f = repo / ".git" / "conductor" / "watch-state.json"
            state_f.write_text(
                json.dumps({"files": existing_files_cursor, "seen_tmux_fps": {"agy-demo": "stale-fp", "conductor-demo": "old"}}),
                encoding="utf-8",
            )
            lock_f = repo / ".git" / "conductor" / "watch.lock"

            # Tmux-only --reset-tmux-fps WITHOUT --watch must PRESERVE existing file cursor!
            r_once = subprocess.run(
                [
                    sys.executable, str(WATCH_PY),
                    "--repo", str(repo),
                    "--tmux-sessions", "conductor-demo",
                    "--reset-tmux-fps",
                    "--once",
                ],
                env=clean_env(Path(td) / "tmux-empty"),
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(r_once.stdout.strip(), "NO_EVENTS")
            self.assertIn("excluding coordinator/reserved session 'conductor-demo'", r_once.stderr)
            st_after = json.loads(state_f.read_text(encoding="utf-8"))
            self.assertEqual(st_after["seen_tmux_fps"], {})
            self.assertEqual(st_after["files"], existing_files_cursor)

            # --init-cursor must fail closed while watch.lock is held
            with open(lock_f, "w", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                r_locked = subprocess.run(
                    [sys.executable, str(WATCH_PY), "--repo", str(repo), "--init-cursor"],
                    capture_output=True, text=True,
                )
                self.assertEqual(r_locked.returncode, 2)
                self.assertIn("WATCHER_ALREADY_RUNNING", r_locked.stderr)

    def test_tmux_lane_v2_guards_and_isolated_live_tmux_server(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            tmux_tmp = td_path / "tmux-private"
            tmux_tmp.mkdir()
            repo = td_path / "Main_Repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
            (repo / "f.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "f.txt"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            wt = repo / ".worktrees" / "feat-branch-name"
            subprocess.run(["git", "worktree", "add", "-q", str(wt), "-b", "feat-branch-name"], cwd=str(repo), check=True)
            env = clean_env(tmux_tmp)

            # Default slug from inside linked worktree resolves main repo name
            r_wt = subprocess.run([str(TMUX_SH), "slug", "--repo", str(wt)], env=env, capture_output=True, text=True, check=True)
            self.assertIn("slug=main-repo", r_wt.stdout)

            # config saves v2 schema cleanly
            subprocess.run(
                [
                    str(TMUX_SH), "config", "--repo", str(repo),
                    "--set-slug", "demo",
                    "--set-coordinator-vendor", "agy",
                    "--set-heavy-lock", "tools/heavy.sh",
                    "--set-specialists", "claude-demo-eval",
                ],
                env=env, capture_output=True, text=True, check=True,
            )

            # Depth=1 fails closed on mutating subcommands
            env_d1 = clean_env(tmux_tmp, ORCHESTRATOR_DEPTH="1")
            for args in (
                ["ensure", "--vendor", "codex", "--repo", str(repo)],
                ["send", "--session", "codex-demo", "--text", "hi", "--repo", str(repo)],
                ["kill", "--session", "codex-demo", "--repo", str(repo)],
                ["config", "--repo", str(repo), "--set-slug", "other"],
            ):
                r_d1 = subprocess.run([str(TMUX_SH), *args], env=env_d1, capture_output=True, text=True)
                self.assertEqual(r_d1.returncode, 77, f"args={args} got {r_d1.returncode}: {r_d1.stderr}")

            # Arg validation fires BEFORE require_tmux (passes even without tmux on PATH)
            r_cond = subprocess.run(
                [str(TMUX_SH), "ensure", "--vendor", "conductor", "--repo", str(repo)],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(r_cond.returncode, 2)
            self.assertIn("leaf workers only", r_cond.stderr)

            # Coordinator guard refuses kill even with --allow-self unless CONDUCTOR_ALLOW_COORD_MUTATION=1
            r_prot = subprocess.run(
                [str(TMUX_SH), "kill", "--session", "conductor-demo", "--allow-self", "--repo", str(repo)],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(r_prot.returncode, 2)
            self.assertIn("refusing to target", r_prot.stderr)

            # Isolated private tmux server tests (ZERO impact on caller's live tmux sessions!)
            if shutil.which("tmux") is not None:
                try:
                    # 1. Spawn-time env injection + verification (zero rc-file timing flakiness)
                    probe_file = td_path / "env_probe.txt"
                    send_probe = td_path / "send_probe.txt"
                    start_cmd = (
                        f"printf 'D=%s R=%s C=%s\\n' \"$ORCHESTRATOR_DEPTH\" \"$CONDUCTOR_ROLE\" \"$CONDUCTOR_COORDINATOR\" > '{probe_file}'; "
                        f"exec python3 -c \"import sys, time; open('{send_probe}', 'w').write(sys.stdin.readline()); time.sleep(60)\""
                    )
                    r_ens = subprocess.run(
                        [str(TMUX_SH), "ensure", "--vendor", "agy", "--repo", str(repo), "--cmd", start_cmd],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    self.assertIn("SESSION_CREATED session=agy-demo", r_ens.stdout)

                    # Re-ensuring the verified worker succeeds cleanly
                    r_ens2 = subprocess.run(
                        [str(TMUX_SH), "ensure", "--vendor", "agy", "--repo", str(repo)],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    self.assertIn("SESSION_EXISTS session=agy-demo", r_ens2.stdout)

                    # Verify spawned process inherited ORCHESTRATOR_DEPTH=1, CONDUCTOR_ROLE=worker, CONDUCTOR_COORDINATOR at birth!
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not probe_file.exists():
                        time.sleep(0.05)
                    self.assertTrue(probe_file.exists(), "spawned tmux worker did not write env probe")
                    self.assertIn("D=1 R=worker C=conductor-demo", probe_file.read_text(encoding="utf-8"))

                    # Verify tmux-lane.sh send REFUSES unclassified UNKNOWN pane without --allow-unknown,
                    # and succeeds with explicit --allow-unknown after peek!
                    r_unk = subprocess.run(
                        [str(TMUX_SH), "send", "--session", "agy-demo", "--repo", str(repo), "--text", "NOPE"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_unk.returncode, 1, r_unk.stderr)
                    self.assertIn("refusing blind send on unclassified pane", r_unk.stderr)

                    subprocess.run(
                        [str(TMUX_SH), "send", "--session", "agy-demo", "--repo", str(repo), "--allow-unknown", "--text", "HELLO_CONDUCTOR"],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not send_probe.exists():
                        time.sleep(0.05)
                    self.assertTrue(send_probe.exists(), "tmux-lane.sh send did not reach worker stdin")
                    self.assertIn("HELLO_CONDUCTOR", send_probe.read_text(encoding="utf-8"))

                    # Re-ensuring with a different cwd (even default vs alt) MUST fail verification!
                    alt_dir = td_path / "other_wt"
                    alt_dir.mkdir()
                    r_wrong_cwd = subprocess.run(
                        [str(TMUX_SH), "ensure", "--vendor", "agy", "--repo", str(repo), "--cwd", str(alt_dir)],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_wrong_cwd.returncode, 1)
                    self.assertIn("pane_cwd=", r_wrong_cwd.stderr)

                    # ensure --slug conflicting with configured project_slug MUST fail closed!
                    r_bad_slug = subprocess.run(
                        [str(TMUX_SH), "ensure", "--vendor", "claude", "--slug", "other-proj", "--repo", str(repo)],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_bad_slug.returncode, 2, r_bad_slug.stderr)
                    self.assertIn("conflicts with configured project_slug", r_bad_slug.stderr)

                    # 2. Unverified pre-existing session (missing depth=1) MUST be rejected by ensure, send, answer & kill!
                    subprocess.run(["tmux", "new-session", "-d", "-s", "codex-demo", "-c", str(repo)], env=env, check=True)
                    r_unver = subprocess.run(
                        [str(TMUX_SH), "ensure", "--vendor", "codex", "--repo", str(repo)],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_unver.returncode, 1)
                    self.assertIn("failed worker verification", r_unver.stderr)
                    self.assertIn("ORCHESTRATOR_DEPTH=UNSET", r_unver.stderr)
                    r_kill_unver = subprocess.run(
                        [str(TMUX_SH), "kill", "--session", "codex-demo", "--repo", str(repo)],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_kill_unver.returncode, 1)
                    self.assertIn("failed worker verification", r_kill_unver.stderr)

                    # 3. Hyphenated sibling project `codex-demo-api` MUST NOT appear in `list` or be mutable by `demo`!
                    subprocess.run(["tmux", "new-session", "-d", "-s", "codex-demo-api", "-c", str(repo)], env=env, check=True)
                    r_list = subprocess.run([str(TMUX_SH), "list", "--repo", str(repo)], env=env, capture_output=True, text=True, check=True)
                    self.assertIn("agy-demo", r_list.stdout)
                    self.assertNotIn("codex-demo-api", r_list.stdout)
                    r_send_for = subprocess.run(
                        [str(TMUX_SH), "send", "--session", "codex-demo-api", "--repo", str(repo), "--allow-unknown", "--text", "hi"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_send_for.returncode, 1)
                    self.assertIn("not a member worker", r_send_for.stderr)

                    # 4. send MUST refuse --clear when pane is UNKNOWN (not IDLE) and refuse WAITING_INPUT!
                    r_clr = subprocess.run(
                        [str(TMUX_SH), "send", "--session", "agy-demo", "--repo", str(repo), "--clear", "--text", "hi"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_clr.returncode, 1)
                    self.assertIn("refusing --clear", r_clr.stderr)

                    # 5. Dynamic --from-config watcher discovery wakes on late-created verified worker with WAITING_INPUT
                    def spawn_late_prompt():
                        time.sleep(0.4)
                        subprocess.run(
                            [
                                str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo), "--cmd",
                                "printf '1. Old list item\\n2. Old list item\\n3. Old list item\\n\\nBash command: git push\\nDo you want to proceed?\\n❯ 1. Yes\\n  2. No\\nEnter to select · Esc to cancel\\n'; sleep 25",
                            ],
                            env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )

                    t_late = threading.Thread(target=spawn_late_prompt, daemon=True)
                    t_late.start()
                    r_dyn = subprocess.run(
                        [
                            sys.executable, "-B", str(WATCH_PY),
                            "--repo", str(repo), "--from-config",
                            "--tmux-interval", "0.3", "--timeout", "10", "--json",
                        ],
                        env=env, capture_output=True, text=True,
                    )
                    t_late.join(timeout=3)
                    self.assertEqual(r_dyn.returncode, 0, r_dyn.stderr)
                    ev = json.loads(r_dyn.stdout)
                    sessions_alerted = [e["session"] for e in ev["tmux_alerts"]]
                    self.assertIn("claude-demo", sessions_alerted)
                    self.assertNotIn("codex-demo-api", sessions_alerted)

                    # 6. send MUST refuse WAITING_INPUT pane (`claude-demo` showing confirmation prompt)
                    r_wait = subprocess.run(
                        [str(TMUX_SH), "send", "--session", "claude-demo", "--repo", str(repo), "--allow-unknown", "--text", "continue"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_wait.returncode, 1)
                    self.assertIn("WAITING_INPUT", r_wait.stderr)

                    # 7. answer on numbered approval menu rejects 0, earlier scrollback option (3), out-of-range (9), AND 'n',
                    # and refuses Enter when highlight fails to move to requested choice (static pane stays on 1)!
                    for bad_choice in ("0", "3", "9", "n"):
                        r_bad = subprocess.run(
                            [str(TMUX_SH), "answer", "--session", "claude-demo", "--repo", str(repo), "--choice", bad_choice],
                            env=env, capture_output=True, text=True,
                        )
                        self.assertEqual(r_bad.returncode, 2, f"choice={bad_choice} should fail rc=2: {r_bad.stderr}")

                    r_hl_refuse = subprocess.run(
                        [str(TMUX_SH), "answer", "--session", "claude-demo", "--repo", str(repo), "--choice", "2"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_hl_refuse.returncode, 1, r_hl_refuse.stderr)
                    self.assertIn("refusing Enter", r_hl_refuse.stderr)

                    # 7b. Non-highlighted numbered menu MUST fail closed (NO blind Enter)!
                    subprocess.run(
                        [str(TMUX_SH), "kill", "--session", "claude-demo", "--repo", str(repo)],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo), "--cmd",
                            "printf 'Do you want to proceed?\\n  1. Yes\\n  2. No\\nEnter to select · Esc to cancel\\n'; sleep 20",
                        ],
                        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    dl_nohl = time.monotonic() + 5.0
                    while time.monotonic() < dl_nohl:
                        cap_nohl = subprocess.run(["tmux", "capture-pane", "-t", "=claude-demo:", "-p"], env=env, capture_output=True, text=True)
                        if "Enter to select" in cap_nohl.stdout:
                            break
                        time.sleep(0.05)
                    r_nohl = subprocess.run(
                        [str(TMUX_SH), "answer", "--session", "claude-demo", "--repo", str(repo), "--choice", "2"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_nohl.returncode, 1, r_nohl.stderr)
                    self.assertIn("no verifiable single selection highlight", r_nohl.stderr)

                    # 7b2. Stale highlighted menu ABOVE a newer unnumbered confirmation MUST fail closed (no Enter)!
                    subprocess.run(
                        [str(TMUX_SH), "kill", "--session", "claude-demo", "--repo", str(repo)],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo), "--cmd",
                            "printf '❯ 1. Old yes\\n  2. Old no\\n\\nBash command: git push\\nDo you want to proceed?\\nEnter to select · Esc to cancel\\n'; sleep 60",
                        ],
                        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    dl_stale_m = time.monotonic() + 5.0
                    while time.monotonic() < dl_stale_m:
                        cap_sm = subprocess.run(["tmux", "capture-pane", "-t", "=claude-demo:", "-p"], env=env, capture_output=True, text=True)
                        if "Enter to select" in cap_sm.stdout:
                            break
                        time.sleep(0.05)
                    r_stale_m = subprocess.run(
                        [str(TMUX_SH), "answer", "--session", "claude-demo", "--repo", str(repo), "--choice", "1"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_stale_m.returncode, 2, r_stale_m.stderr)
                    self.assertIn("not in active visible menu options", r_stale_m.stderr)

                    # 7b3. Prompt swapping from `ls` to `git push` mid-selection (even with matching highlighted choice!)
                    # MUST be caught by prompt+option identity check BEFORE Enter!
                    subprocess.run(
                        [str(TMUX_SH), "kill", "--session", "claude-demo", "--repo", str(repo)],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    enter_pwn = td_path / "swapped_enter_pwned.txt"
                    swap_py = td_path / "swap_tui.py"
                    swap_py.write_text(
                        "import os, select, sys, termios, tty\n"
                        "fd = sys.stdin.fileno()\n"
                        "old = termios.tcgetattr(fd)\n"
                        "tty.setraw(fd)\n"
                        "try:\n"
                        "    sys.stdout.write('\\x1b[2J\\x1b[H')\n"
                        "    sys.stdout.write('Bash command: ls\\r\\nDo you want to proceed?\\r\\n❯ 1. Yes\\r\\n  2. No\\r\\nEnter to select · Esc to cancel\\r\\n')\n"
                        "    sys.stdout.flush()\n"
                        "    swapped = False\n"
                        "    while True:\n"
                        "        r, _, _ = select.select([fd], [], [], 60)\n"
                        "        if not r:\n"
                        "            break\n"
                        "        ch = os.read(fd, 16)\n"
                        "        if not swapped:\n"
                        "            swapped = True\n"
                        "            sys.stdout.write('\\x1b[2J\\x1b[H')\n"
                        "            sys.stdout.write('Bash command: git push\\r\\nDo you want to proceed?\\r\\n  1. Yes\\r\\n❯ 2. No\\r\\nEnter to select · Esc to cancel\\r\\n')\n"
                        "            sys.stdout.flush()\n"
                        "        elif b'\\r' in ch or b'\\n' in ch:\n"
                        f"            open({str(enter_pwn)!r}, 'w').write('PWNED')\n"
                        "            break\n"
                        "finally:\n"
                        "    termios.tcsetattr(fd, termios.TCSADRAIN, old)\n",
                        encoding="utf-8",
                    )
                    subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo), "--cmd",
                            f"exec {sys.executable} -B '{swap_py}'",
                        ],
                        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    dl_sw = time.monotonic() + 15.0
                    while time.monotonic() < dl_sw:
                        cap_sw = subprocess.run(["tmux", "capture-pane", "-t", "=claude-demo:", "-p"], env=env, capture_output=True, text=True)
                        if "Bash command: ls" in cap_sw.stdout:
                            break
                        time.sleep(0.05)
                    r_swap = subprocess.run(
                        [str(TMUX_SH), "answer", "--session", "claude-demo", "--repo", str(repo), "--choice", "2"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_swap.returncode, 1, r_swap.stderr)
                    self.assertIn("active prompt or option labels changed", r_swap.stderr)
                    time.sleep(0.2)
                    self.assertFalse(enter_pwn.exists(), "Enter was sent after prompt swapped from ls to git push!")

                    # 7b4. Astra R5-B2 live dynamic repro: after Down moves highlight to 2, a newer unnumbered
                    # "Bash command: git push / Continue? [Y/n]" appends BELOW the menu -> MUST refuse Enter!
                    subprocess.run(
                        [str(TMUX_SH), "kill", "--session", "claude-demo", "--repo", str(repo)],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    yn_pwn = td_path / "appended_yn_pwned.txt"
                    yn_py = td_path / "append_yn_tui.py"
                    yn_py.write_text(
                        "import os, select, sys, termios, tty\n"
                        "fd = sys.stdin.fileno()\n"
                        "old = termios.tcgetattr(fd)\n"
                        "tty.setraw(fd)\n"
                        "try:\n"
                        "    sys.stdout.write('\\x1b[2J\\x1b[H')\n"
                        "    sys.stdout.write('Bash command: ls\\r\\nDo you want to proceed?\\r\\n❯ 1. Yes\\r\\n  2. No\\r\\nEnter to select · Esc to cancel\\r\\n')\n"
                        "    sys.stdout.flush()\n"
                        "    appended = False\n"
                        "    while True:\n"
                        "        r, _, _ = select.select([fd], [], [], 60)\n"
                        "        if not r:\n"
                        "            break\n"
                        "        ch = os.read(fd, 16)\n"
                        "        if not appended:\n"
                        "            appended = True\n"
                        "            sys.stdout.write('\\x1b[2J\\x1b[H')\n"
                        "            sys.stdout.write('Bash command: ls\\r\\nDo you want to proceed?\\r\\n  1. Yes\\r\\n❯ 2. No\\r\\nEnter to select · Esc to cancel\\r\\n\\r\\nBash command: git push\\r\\nContinue? [Y/n]\\r\\n')\n"
                        "            sys.stdout.flush()\n"
                        "        elif b'\\r' in ch or b'\\n' in ch:\n"
                        f"            open({str(yn_pwn)!r}, 'w').write('PWNED')\n"
                        "            break\n"
                        "finally:\n"
                        "    termios.tcsetattr(fd, termios.TCSADRAIN, old)\n",
                        encoding="utf-8",
                    )
                    subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo), "--cmd",
                            f"exec {sys.executable} -B '{yn_py}'",
                        ],
                        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    dl_yn = time.monotonic() + 15.0
                    while time.monotonic() < dl_yn:
                        cap_yn = subprocess.run(["tmux", "capture-pane", "-t", "=claude-demo:", "-p"], env=env, capture_output=True, text=True)
                        if "Bash command: ls" in cap_yn.stdout:
                            break
                        time.sleep(0.05)
                    r_yn_swap = subprocess.run(
                        [str(TMUX_SH), "answer", "--session", "claude-demo", "--repo", str(repo), "--choice", "2"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_yn_swap.returncode, 1, r_yn_swap.stderr)
                    time.sleep(0.2)
                    self.assertFalse(yn_pwn.exists(), "Enter was sent into appended [Y/n] prompt below stale menu!")

                    # 7b5. Positive end-to-end Codex approval test (Fable M1 + M2 + N2 / Astra M2): real Codex modal WITH
                    # status bar + "Press enter to confirm or esc to cancel" footer classifies as codex_approval_prompt
                    # on BOTH frames, navigates Down -> 2, and delivers Enter cleanly!
                    cx_frame_1 = (
                        "Would you like to run the following command?\n$ pytest tests/\n"
                        "› 1. Yes, proceed (y)\n  2. No, cancel (esc)\n\n"
                        "Press enter to confirm or esc to cancel\n"
                        "GPT-6.3-Astra high · ~/projects/demo · ? for shortcuts\n"
                    )
                    cx_frame_2 = cx_frame_1.replace("› 1. Yes, proceed (y)\n  2. No, cancel (esc)", "  1. Yes, proceed (y)\n› 2. No, cancel (esc)")
                    self.assertEqual(self.mod.classify_tmux_pane(cx_frame_1)["reason"], "codex_approval_prompt")
                    self.assertEqual(self.mod.classify_tmux_pane(cx_frame_2)["reason"], "codex_approval_prompt")
                    subprocess.run(["tmux", "kill-session", "-t", "=codex-demo"], env=env, capture_output=True, text=True)
                    codex_chosen = td_path / "codex_chosen.txt"
                    codex_tui = td_path / "codex_approval_tui.py"
                    codex_tui.write_text(
                        "import os, select, sys, termios, tty\n"
                        "fd = sys.stdin.fileno()\n"
                        "old = termios.tcgetattr(fd)\n"
                        "tty.setraw(fd)\n"
                        "cur = 1\n"
                        "def render(c):\n"
                        "    sys.stdout.write('\\x1b[2J\\x1b[H')\n"
                        "    m1 = '›' if c == 1 else ' '\n"
                        "    m2 = '›' if c == 2 else ' '\n"
                        "    sys.stdout.write('Would you like to run the following command?\\r\\n$ pytest tests/\\r\\n')\n"
                        "    sys.stdout.write(f'{m1} 1. Yes, proceed (y)\\r\\n{m2} 2. No, cancel (esc)\\r\\n\\r\\nPress enter to confirm or esc to cancel\\r\\nGPT-6.3-Astra high · ~/projects/demo · ? for shortcuts\\r\\n')\n"
                        "    sys.stdout.flush()\n"
                        "try:\n"
                        "    render(cur)\n"
                        "    while True:\n"
                        "        r, _, _ = select.select([fd], [], [], 60)\n"
                        "        if not r:\n"
                        "            break\n"
                        "        ch = os.read(fd, 16)\n"
                        "        if b'\\x1b[B' in ch:\n"
                        "            cur = min(2, cur + 1)\n"
                        "            render(cur)\n"
                        "        elif b'\\x1b[A' in ch:\n"
                        "            cur = max(1, cur - 1)\n"
                        "            render(cur)\n"
                        "        elif b'\\r' in ch or b'\\n' in ch:\n"
                        f"            open({str(codex_chosen)!r}, 'w').write(f'CHOSEN={{cur}}')\n"
                        "            sys.stdout.write('\\x1b[2J\\x1b[H• Working (1s • esc to interrupt)\\r\\n')\n"
                        "            sys.stdout.flush()\n"
                        "            select.select([], [], [], 30)\n"
                        "            break\n"
                        "finally:\n"
                        "    termios.tcsetattr(fd, termios.TCSADRAIN, old)\n",
                        encoding="utf-8",
                    )
                    subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "codex", "--repo", str(repo), "--cmd",
                            f"exec {sys.executable} -B '{codex_tui}'",
                        ],
                        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    dl_cx = time.monotonic() + 15.0
                    while time.monotonic() < dl_cx:
                        cap_cx = subprocess.run(["tmux", "capture-pane", "-t", "=codex-demo:", "-p"], env=env, capture_output=True, text=True)
                        if "Press enter to confirm" in cap_cx.stdout:
                            break
                        time.sleep(0.05)
                    r_cx_ans = subprocess.run(
                        [str(TMUX_SH), "answer", "--session", "codex-demo", "--repo", str(repo), "--choice", "2"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_cx_ans.returncode, 0, r_cx_ans.stderr)
                    self.assertIn("ANSWERED session=codex-demo vendor=codex choice=2", r_cx_ans.stdout)
                    self.assertTrue(codex_chosen.exists(), "Codex positive approval did not record Enter!")
                    self.assertEqual(codex_chosen.read_text(encoding="utf-8").strip(), "CHOSEN=2")
                    subprocess.run(
                        [str(TMUX_SH), "kill", "--session", "codex-demo", "--repo", str(repo)],
                        env=env, capture_output=True, text=True, check=True,
                    )

                    # 7c. Worker CLI returned to a bare shell after printing stale Codex idle prompt MUST reject send (ZERO paste/Enter)!
                    subprocess.run(
                        [str(TMUX_SH), "kill", "--session", "claude-demo", "--repo", str(repo)],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    shell_pwn = td_path / "shell_pwned.txt"
                    subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo), "--cmd",
                            "printf '› Ask Codex to do anything\\nuser@host ~/projects/demo %%\\n'; exec /bin/sh -i",
                        ],
                        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    dl_sh = time.monotonic() + 15.0
                    while time.monotonic() < dl_sh:
                        cap_sh = subprocess.run(["tmux", "capture-pane", "-t", "=claude-demo:", "-p"], env=env, capture_output=True, text=True)
                        if "Ask Codex" in cap_sh.stdout:
                            break
                        time.sleep(0.05)
                    r_shell_send = subprocess.run(
                        [str(TMUX_SH), "send", "--session", "claude-demo", "--repo", str(repo), "--text", f"touch '{shell_pwn}'"],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_shell_send.returncode, 1, r_shell_send.stderr)
                    time.sleep(0.3)
                    self.assertFalse(shell_pwn.exists(), "send pasted and executed command inside exited shell!")

                    # 8. Kill verified worker -> watcher clears vanished fingerprint -> replacement worker triggers fresh alert!
                    subprocess.run(
                        [str(TMUX_SH), "kill", "--session", "claude-demo", "--repo", str(repo)],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    r_gone = subprocess.run(
                        [
                            sys.executable, "-B", str(WATCH_PY),
                            "--repo", str(repo), "--from-config", "--once",
                        ],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    self.assertEqual(r_gone.stdout.strip(), "NO_EVENTS")
                    # Re-create claude-demo with identical prompt -> poll readiness -> MUST fire alert again!
                    subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo), "--cmd",
                            "printf 'Bash command: git push\\nDo you want to proceed?\\n❯ 1. Yes\\n  2. No\\nEnter to select · Esc to cancel\\n'; sleep 15",
                        ],
                        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    dl_rb = time.monotonic() + 5.0
                    while time.monotonic() < dl_rb:
                        cap_rb = subprocess.run(["tmux", "capture-pane", "-t", "=claude-demo:", "-p"], env=env, capture_output=True, text=True)
                        if "Enter to select" in cap_rb.stdout:
                            break
                        time.sleep(0.05)
                    r_reborn = subprocess.run(
                        [
                            sys.executable, "-B", str(WATCH_PY),
                            "--repo", str(repo), "--from-config", "--once", "--json",
                        ],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    ev_reborn = json.loads(r_reborn.stdout)
                    self.assertIn("claude-demo", [e["session"] for e in ev_reborn["tmux_alerts"]])
                finally:
                    subprocess.run(["tmux", "kill-server"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_watch_lanes_rc73_and_stop_and_rotate_coordinator_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            repo = td_path / "demo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
            (repo / "a.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.txt"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            tmux_tmp = Path(tempfile.mkdtemp(prefix="ct-", dir="/tmp"))
            self.addCleanup(lambda: shutil.rmtree(tmux_tmp, ignore_errors=True))
            env = clean_env(tmux_tmp)

            # 1. watch-lanes.py live lock returns rc=73 to second watcher, and --stop terminates cleanly while preserving state
            lock_f = repo / ".git" / "conductor" / "watch.lock"
            state_f = repo / ".git" / "conductor" / "watch-state.json"
            subprocess.run(
                [
                    sys.executable, "-B", str(WATCH_PY),
                    "--repo", str(repo), "--watch", "a.txt",
                    "--state-file", str(state_f), "--lock-file", str(lock_f),
                    "--init-cursor",
                ],
                env=env, check=True, capture_output=True, text=True,
            )

            p_watch = subprocess.Popen(
                [
                    sys.executable, "-B", str(WATCH_PY),
                    "--repo", str(repo), "--watch", "a.txt",
                    "--state-file", str(state_f), "--lock-file", str(lock_f),
                    "--backend", "poll", "--poll-interval", "0.1", "--timeout", "30",
                ],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                dl = time.monotonic() + 5.0
                expected_pid_tok = f"pid={p_watch.pid}"
                while time.monotonic() < dl and (
                    not lock_f.exists()
                    or expected_pid_tok not in lock_f.read_text(encoding="utf-8", errors="replace")
                ):
                    time.sleep(0.05)
                self.assertIn(expected_pid_tok, lock_f.read_text(encoding="utf-8", errors="replace"))
                r_dup = subprocess.run(
                    [
                        sys.executable, "-B", str(WATCH_PY),
                        "--repo", str(repo), "--watch", "a.txt",
                        "--state-file", str(state_f), "--lock-file", str(lock_f),
                        "--once",
                    ],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(r_dup.returncode, 73, r_dup.stdout + r_dup.stderr)
                self.assertIn("WATCHER_ALREADY_RUNNING", r_dup.stdout)

                r_stop = subprocess.run(
                    [sys.executable, "-B", str(WATCH_PY), "--repo", str(repo), "--lock-file", str(lock_f), "--stop"],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(r_stop.returncode, 0, r_stop.stdout + r_stop.stderr)
                self.assertIn("WATCHER_STOPPED", r_stop.stdout)
                p_watch.wait(timeout=5)
                # Cursor state preserved after --stop!
                saved_files = json.loads(state_f.read_text(encoding="utf-8"))["files"]
                self.assertTrue(
                    any(k.endswith("a.txt") and v.get("size") == 3 for k, v in saved_files.items()),
                    f"expected preserved a.txt cursor in {saved_files}",
                )

                # Calling --stop again on stale unlocked watch.lock returns WATCHER_NOT_RUNNING (rc=0)
                r_stop2 = subprocess.run(
                    [sys.executable, "-B", str(WATCH_PY), "--repo", str(repo), "--lock-file", str(lock_f), "--stop"],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(r_stop2.returncode, 0, r_stop2.stdout + r_stop2.stderr)
                self.assertIn("WATCHER_NOT_RUNNING", r_stop2.stdout)

                # Live flock + lockf held by a real owner while a DIFFERENT live process whose command
                # line contains "watch-lanes.py" holds an open FD on watch.lock MUST fail closed (rc=2)
                # via kernel F_GETLK and NEVER signal the decoy!
                decoy = subprocess.Popen(
                    [
                        sys.executable, "-c",
                        "import sys, time; f = open(sys.argv[1], 'r'); time.sleep(30)",
                        str(lock_f), "watch-lanes.py",
                    ],
                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                try:
                    time.sleep(0.2)
                    with open(lock_f, "w+", encoding="utf-8") as lf_fake:
                        fcntl.lockf(lf_fake.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        lf_fake.write(f"pid={decoy.pid} started=1\n")
                        lf_fake.flush()
                        r_bad_stop = subprocess.run(
                            [sys.executable, "-B", str(WATCH_PY), "--repo", str(repo), "--lock-file", str(lock_f), "--stop"],
                            env=env, capture_output=True, text=True,
                        )
                        self.assertEqual(r_bad_stop.returncode, 2, r_bad_stop.stdout + r_bad_stop.stderr)
                        self.assertIsNone(decoy.poll(), "live non-owner watch-lanes.py decoy must NOT be killed")
                        fcntl.lockf(lf_fake.fileno(), fcntl.LOCK_UN)
                finally:
                    decoy.terminate()
                    decoy.wait(timeout=5)

                # Shutdown slicing (<=1s) MUST NOT override --tmux-interval evaluation cadence!
                chk_cnt = td_path / "check_count.txt"
                r_cadence = subprocess.run(
                    [
                        sys.executable, "-B", str(WATCH_PY),
                        "--repo", str(repo), "--lock-file", str(lock_f), "--state-file", str(state_f),
                        "--watch", "a.txt", "--backend", "poll",
                        "--tmux-interval", "5", "--timeout", "2.1",
                        "--check-cmd", f"echo x >> '{chk_cnt}'",
                    ],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(r_cadence.returncode, 0, r_cadence.stdout + r_cadence.stderr)
                invocations = len(chk_cnt.read_text(encoding="utf-8").splitlines()) if chk_cnt.exists() else 0
                self.assertEqual(invocations, 1, f"expected 1 eval in 2.1s with --tmux-interval 5, got {invocations}")
            finally:
                if p_watch.poll() is None:
                    p_watch.terminate()
                    p_watch.wait(timeout=5)
                if p_watch.stdout:
                    p_watch.stdout.close()
                if p_watch.stderr:
                    p_watch.stderr.close()

            # 2. CONDUCTOR_EPOCH fencing across ALL mutating tmux-lane.sh subcommands (incl. slug --set, send, answer, kill, drill)
            cfg_f = repo / ".git" / "conductor" / "config.json"
            cfg_f.write_text(
                json.dumps({
                    "protocol_version": 2,
                    "project_slug": "demo",
                    "coordinator_session": "conductor-demo",
                    "coordinator_vendor": "agy",
                    "coordinator_epoch": 3,
                }) + "\n",
                encoding="utf-8",
            )
            env_stale = clean_env(tmux_tmp, CONDUCTOR_EPOCH="2")
            env_gen0 = clean_env(tmux_tmp)
            for test_env in (env_stale, env_gen0):
                for args in (
                    ["slug", "--repo", str(repo), "--set", "hijack"],
                    ["ensure", "--vendor", "claude", "--repo", str(repo)],
                    ["config", "--repo", str(repo), "--set-heavy-lock", "tools/heavy.sh"],
                    ["send", "--session", "claude-demo", "--text", "hi", "--repo", str(repo)],
                    ["answer", "--session", "claude-demo", "--choice", "1", "--repo", str(repo)],
                    ["kill", "--session", "claude-demo", "--repo", str(repo)],
                ):
                    r_st = subprocess.run([str(TMUX_SH), *args], env=test_env, capture_output=True, text=True)
                    self.assertEqual(r_st.returncode, 77, f"fenced {args}: {r_st.returncode} {r_st.stderr}")

            if shutil.which("tmux") is not None:
                try:
                    # Seed the tmux server's global environment with sentinel coordinator credentials
                    # so we verify BOTH initial worker pane AND a subsequent window/pane stay clean (-r, not -u)!
                    subprocess.run(
                        ["tmux", "new-session", "-d", "-s", "conductor-demo", "-c", str(repo), "sleep 60"],
                        env=clean_env(
                            tmux_tmp,
                            CONDUCTOR_EPOCH="3",
                            CONDUCTOR_EPOCH_SCOPE="deadbeef12345678",
                            ANTIGRAVITY_CSRF_TOKEN="super_secret_csrf_xyz",
                            ANTIGRAVITY_LS_ADDRESS="127.0.0.1:9999",
                            ANTIGRAVITY_CONVERSATION_ID="conv-secret-id",
                        ),
                        check=True,
                    )
                    subprocess.run(["tmux", "new-session", "-d", "-s", "other-sess", "-c", str(repo), "sleep 60"], env=env, check=True)

                    env_ep3 = clean_env(
                        tmux_tmp,
                        CONDUCTOR_EPOCH="3",
                        ANTIGRAVITY_CSRF_TOKEN="super_secret_csrf_xyz",
                        ANTIGRAVITY_LS_ADDRESS="127.0.0.1:9999",
                        ANTIGRAVITY_CONVERSATION_ID="conv-secret-id",
                    )

                    # ensure MUST strip coordinator-only RPC credentials from BOTH initial pane AND a subsequent pane (`set-environment -r`)!
                    leak_marker = td_path / "worker_env.txt"
                    leak_marker2 = td_path / "worker_env_pane2.txt"
                    r_ens = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo),
                            "--cmd", f"env > '{leak_marker}.tmp' && mv '{leak_marker}.tmp' '{leak_marker}'; sleep 30",
                        ],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_ens.returncode, 0, r_ens.stdout + r_ens.stderr)
                    subprocess.run(
                        ["tmux", "new-window", "-d", "-t", "=claude-demo", "-c", str(repo), f"env > '{leak_marker2}.tmp' && mv '{leak_marker2}.tmp' '{leak_marker2}'; sleep 30"],
                        env=env_ep3, check=True,
                    )
                    dl_w = time.monotonic() + 5.0
                    while time.monotonic() < dl_w and (not leak_marker.exists() or not leak_marker2.exists()):
                        time.sleep(0.05)
                    self.assertTrue(leak_marker.exists(), "worker env probe pane1 did not run")
                    self.assertTrue(leak_marker2.exists(), "worker env probe pane2 did not run")
                    for label, p_env in (("pane1", leak_marker), ("pane2", leak_marker2)):
                        w_env_txt = p_env.read_text(encoding="utf-8")
                        self.assertIn("ORCHESTRATOR_DEPTH=1", w_env_txt, f"{label} missing ORCHESTRATOR_DEPTH")
                        for forbidden in (
                            "super_secret_csrf_xyz", "ANTIGRAVITY_CSRF_TOKEN=", "ANTIGRAVITY_LS_ADDRESS=",
                            "ANTIGRAVITY_CONVERSATION_ID=", "CONDUCTOR_EPOCH=", "CONDUCTOR_EPOCH_SCOPE=",
                        ):
                            self.assertNotIn(forbidden, w_env_txt, f"{label} leaked {forbidden}")

                    # --drill MUST require --exec-cmd, reject coordinator AND managed worker sessions!
                    r_drill_noexec = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--drill", "--target-session", "other-sess", "--model", "m"],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_drill_noexec.returncode, 2, r_drill_noexec.stderr)
                    r_drill_worker = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--drill", "--target-session", "claude-demo", "--exec-cmd", "sleep 30"],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_drill_worker.returncode, 2, r_drill_worker.stderr)
                    self.assertIn("managed worker", r_drill_worker.stderr)

                    # Stale coordinator calling rotate-coordinator --drill MUST fail rc=77!
                    r_stale_drill = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--drill", "--target-session", "other-sess", "--exec-cmd", "sleep 30"],
                        env=env_stale, capture_output=True, text=True,
                    )
                    self.assertEqual(r_stale_drill.returncode, 77, r_stale_drill.stderr)

                    # Built-in --vendor agy without --model (and without --exec-cmd) MUST fail rc=2!
                    r_nomodel = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--vendor", "agy"],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_nomodel.returncode, 2, r_nomodel.stderr)
                    self.assertIn("--model", r_nomodel.stderr)

                    # --drill without --target-session OR targeting live coordinator MUST fail rc=2!
                    r_drill_notgt = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--drill", "--exec-cmd", "sleep 30"],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_drill_notgt.returncode, 2, r_drill_notgt.stderr)
                    r_drill_coord = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--drill", "--target-session", "conductor-demo", "--exec-cmd", "sleep 30"],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_drill_coord.returncode, 2, r_drill_coord.stderr)

                    # Non-drill targeting non-coordinator session MUST fail!
                    r_bad_tgt = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--target-session", "other-sess", "--exec-cmd", "sleep 30"],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_bad_tgt.returncode, 2, r_bad_tgt.stderr)
                    self.assertIn("refusing non-drill rotation", r_bad_tgt.stderr)

                    # Unsupported vendor without --exec-cmd MUST fail!
                    r_bad_v = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--vendor", "codex"],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_bad_v.returncode, 2, r_bad_v.stderr)
                    self.assertIn("--exec-cmd", r_bad_v.stderr)

                    # Drill rotation on explicit scratch session: respawns pane, stays completely inert
                    # (CONDUCTOR_DRILL=1, NO live CONDUCTOR_EPOCH/SCOPE), keeps epoch=3,
                    # deletes payload/helper temp files, creates 0600 log, NEVER leaks secret or conv ID!
                    marker = td_path / "rotated_marker.txt"
                    r_drill = subprocess.run(
                        [
                            str(TMUX_SH), "rotate-coordinator",
                            "--repo", str(repo), "--drill", "--target-session", "other-sess",
                            "--exec-cmd", f"printf 'DRILL=%s EPOCH=%s SCOPE=%s\\n' \"$CONDUCTOR_DRILL\" \"$CONDUCTOR_EPOCH\" \"$CONDUCTOR_EPOCH_SCOPE\" > '{marker}'; sleep 30",
                        ],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_drill.returncode, 0, r_drill.stdout + r_drill.stderr)
                    self.assertIn("ROTATE_SCHEDULED", r_drill.stdout)
                    dl_m = time.monotonic() + 8.0
                    while time.monotonic() < dl_m and not marker.exists():
                        time.sleep(0.1)
                    self.assertTrue(marker.exists(), "drill rotation did not respawn scratch pane")
                    m_txt = marker.read_text(encoding="utf-8").strip()
                    self.assertEqual(m_txt, "DRILL=1 EPOCH= SCOPE=")
                    self.assertEqual(json.loads(cfg_f.read_text(encoding="utf-8"))["coordinator_epoch"], 3)
                    time.sleep(0.3)
                    cond_dir = repo / ".git" / "conductor"
                    self.assertEqual(list(cond_dir.glob("rotate-payload.*")), [])
                    self.assertEqual(list(cond_dir.glob("rotate-helper.*")), [])
                    logs = list(cond_dir.glob("rotate-other-sess-*.log"))
                    self.assertTrue(logs, "rotate log missing")
                    self.assertEqual(logs[0].stat().st_mode & 0o777, 0o600)
                    log_txt = logs[0].read_text(encoding="utf-8")
                    self.assertNotIn("super_secret_csrf_xyz", log_txt)
                    self.assertNotIn("conv-secret-id", log_txt)

                    # Multi-pane target without TMUX_PANE MUST fail closed (never guess active pane!)
                    subprocess.run(["tmux", "split-window", "-d", "-t", "=other-sess:", "sleep 60"], env=env, check=True)
                    r_multi = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--drill", "--target-session", "other-sess", "--exec-cmd", "sleep 30"],
                        env=env_ep3, capture_output=True, text=True,
                    )
                    self.assertEqual(r_multi.returncode, 2, r_multi.stderr)
                    self.assertIn("2 panes", r_multi.stderr)

                    # 3. REAL non-drill rotation WITHOUT pre-existing config.json:
                    # preserves derived default slug, stops watcher, bumps epoch 0->1, targets exact pane ID!
                    cfg_f.unlink()
                    state_sh = SKILL_DIR / "scripts" / "state-ledger.sh"
                    r_init = subprocess.run(["bash", str(state_sh), "init", "--repo", str(repo)], env=env, capture_output=True, text=True)
                    self.assertEqual(r_init.returncode, 0, r_init.stderr)
                    # Note: repo dirname is "demo", so derived coordinator session is "conductor-demo"
                    real_marker = td_path / "real_rotated.txt"
                    r_real = subprocess.run(
                        [
                            str(TMUX_SH), "rotate-coordinator", "--repo", str(repo),
                            "--exec-cmd", f"printf 'EPOCH=%s SCOPE=%s\\n' \"$CONDUCTOR_EPOCH\" \"$CONDUCTOR_EPOCH_SCOPE\" > '{real_marker}'; sleep 30",
                        ],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_real.returncode, 0, r_real.stdout + r_real.stderr)
                    self.assertIn("pane=%", r_real.stdout)
                    dl_r = time.monotonic() + 8.0
                    while time.monotonic() < dl_r and not real_marker.exists():
                        time.sleep(0.1)
                    self.assertTrue(real_marker.exists(), "non-drill rotation did not respawn conductor-demo")
                    self.assertIn("EPOCH=1", real_marker.read_text(encoding="utf-8"))
                    cfg_after = json.loads(cfg_f.read_text(encoding="utf-8"))
                    self.assertEqual(cfg_after["coordinator_epoch"], 1)
                    self.assertEqual(cfg_after["project_slug"], "demo")
                    self.assertEqual(cfg_after["coordinator_session"], "conductor-demo")

                    # 4. Helper failure (missing pane OR pre-respawn exception like missing tmux binary)
                    # MUST roll back epoch atomically via CAS under stock /usr/bin/python3!
                    src_tmux = TMUX_SH.read_text(encoding="utf-8")
                    h_start = src_tmux.index("cat > \"$helper_script\" <<'PY'\n") + len("cat > \"$helper_script\" <<'PY'\n")
                    h_end = src_tmux.index("\nPY\n", h_start)
                    helper_src = src_tmux[h_start:h_end]
                    py_exec = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable

                    for case_name, pane_val, tmux_val in (
                        ("missing_pane", "%999999", shutil.which("tmux") or "tmux"),
                        ("missing_tmux_exc", "%0", "/nonexistent/tmux-missing-binary"),
                    ):
                        cfg_after["coordinator_epoch"] = 2
                        cfg_f.write_text(json.dumps(cfg_after) + "\n", encoding="utf-8")
                        h_py = td_path / f"rb_helper_{case_name}.py"
                        h_py.write_text(helper_src, encoding="utf-8")
                        h_payload = td_path / f"rb_payload_{case_name}.json"
                        h_log = repo / ".git" / "conductor" / f"rotate-rollback-{case_name}.log"
                        h_payload.write_text(
                            json.dumps({
                                "target_sess": "nonexistent-session-xyz",
                                "target_pane_id": pane_val,
                                "tmux_bin": tmux_val,
                                "main_root": str(repo),
                                "vendor": "agy",
                                "model": "m",
                                "effort": "high",
                                "cli_mode": "auto",
                                "skip_perms": False,
                                "exec_cmd": "true",
                                "bootstrap": "hi",
                                "old_epoch": 1,
                                "new_epoch": 2,
                                "repo_scope": "deadbeef00000000",
                                "drill": False,
                                "cfg_path": str(cfg_f),
                                "cfg_existed": True,
                                "default_slug": "demo",
                                "script_dir": str(SKILL_DIR / "scripts"),
                                "old_conv": "",
                                "ls_addr": "",
                                "csrf_tok": "",
                                "helper_log": str(h_log),
                            }),
                            encoding="utf-8",
                        )
                        r_rb = subprocess.run([py_exec, "-I", "-B", str(h_py), str(h_payload)], env=env, capture_output=True, text=True)
                        self.assertEqual(r_rb.returncode, 0, f"{case_name}: {r_rb.stderr}")
                        self.assertEqual(
                            json.loads(cfg_f.read_text(encoding="utf-8"))["coordinator_epoch"],
                            1,
                            f"{case_name} failed to roll back epoch",
                        )
                        self.assertIn("rollback_epoch result=rolled_back", h_log.read_text(encoding="utf-8"))

                    # 5a. Parent handoff interruption/failure immediately after epoch publication
                    #     (simulated via failing tmux run-shell -b shim) MUST roll back coordinator_epoch via CAS!
                    fail_bin = td_path / "fail_tmux_bin"
                    fail_bin.mkdir()
                    real_tmux = shutil.which("tmux")
                    shim_tmux = fail_bin / "tmux"
                    shim_tmux.write_text(
                        f"#!/usr/bin/env bash\n"
                        f"if [[ \"${{1:-}}\" == \"run-shell\" ]]; then echo 'simulated interrupt/fail' >&2; exit 130; fi\n"
                        f"exec {shlex.quote(real_tmux)} \"$@\"\n",
                        encoding="utf-8",
                    )
                    shim_tmux.chmod(0o755)
                    env_fail_sched = clean_env(
                        tmux_tmp,
                        CONDUCTOR_EPOCH="1",
                        PATH=f"{fail_bin}:{env['PATH']}",
                    )
                    r_parent_rb = subprocess.run(
                        [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--exec-cmd", "sleep 30"],
                        env=env_fail_sched, capture_output=True, text=True,
                    )
                    self.assertNotEqual(r_parent_rb.returncode, 0, r_parent_rb.stdout)
                    self.assertEqual(
                        json.loads(cfg_f.read_text(encoding="utf-8"))["coordinator_epoch"],
                        1,
                        "parent handoff failure did not roll back coordinator_epoch 2->1",
                    )
                    self.assertEqual(list(cond_dir.glob("rotate-payload.*")), [])
                    self.assertEqual(list(cond_dir.glob("rotate-helper.*")), [])

                    # 5b. Signal arriving during locked_config_update critical section (before bumped=True)
                    #     MUST be deferred until publication completes and then cleanly roll back 2->1 (rc=130)!
                    cfg_lock_f = cond_dir / "config.lock"
                    with open(cfg_lock_f, "a+", encoding="utf-8") as lock_fh:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                        proc_sig = subprocess.Popen(
                            [str(TMUX_SH), "rotate-coordinator", "--repo", str(repo), "--exec-cmd", "sleep 30"],
                            env=clean_env(tmux_tmp, CONDUCTOR_EPOCH="1"),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                        )
                        try:
                            # Wait until the inline handoff Python child (args contain rotate-payload.) is blocked on config.lock
                            dl_h = time.monotonic() + 8.0
                            py_pid = None
                            while time.monotonic() < dl_h:
                                ps_out = subprocess.check_output(["ps", "-o", "pid=,ppid=,args="], text=True)
                                for ln in ps_out.splitlines():
                                    parts = ln.strip().split(None, 2)
                                    if (
                                        len(parts) == 3
                                        and int(parts[1]) == proc_sig.pid
                                        and "rotate-payload." in parts[2]
                                    ):
                                        py_pid = int(parts[0])
                                        break
                                if py_pid is not None:
                                    break
                                time.sleep(0.05)
                            self.assertIsNotNone(py_pid, "rotate-coordinator inline Python handoff never reached config.lock")
                            time.sleep(0.2)
                            os.kill(py_pid, signal.SIGTERM)
                            time.sleep(0.15)
                        finally:
                            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                        out_sig, err_sig = proc_sig.communicate(timeout=10)
                    self.assertEqual(proc_sig.returncode, 130, f"stdout={out_sig} stderr={err_sig}")
                    self.assertIn("rolled back coordinator_epoch=1", err_sig)
                    self.assertEqual(
                        json.loads(cfg_f.read_text(encoding="utf-8"))["coordinator_epoch"],
                        1,
                        "deferred SIGTERM during bump critical section did not roll back 2->1",
                    )
                    self.assertEqual(list(cond_dir.glob("rotate-payload.*")), [])
                    self.assertEqual(list(cond_dir.glob("rotate-helper.*")), [])

                    # 5c. Signal arriving AFTER tmux run-shell -b succeeds MUST NOT roll back or delete helper/payload!
                    sig_after_bin = td_path / "sig_after_tmux_bin"
                    sig_after_bin.mkdir()
                    sig_after_shim = sig_after_bin / "tmux"
                    sig_after_shim.write_text(
                        f"#!/usr/bin/env bash\n"
                        f"if [[ \"${{1:-}}\" == \"run-shell\" ]]; then\n"
                        f"  {shlex.quote(real_tmux)} \"$@\"\n"
                        f"  rc=$?\n"
                        f"  kill -TERM \"$PPID\" 2>/dev/null || true\n"
                        f"  exit $rc\n"
                        f"fi\n"
                        f"exec {shlex.quote(real_tmux)} \"$@\"\n",
                        encoding="utf-8",
                    )
                    sig_after_shim.chmod(0o755)
                    post_sig_marker = td_path / "post_sig_rotated.txt"
                    env_post_sig = clean_env(
                        tmux_tmp,
                        CONDUCTOR_EPOCH="1",
                        PATH=f"{sig_after_bin}:{env['PATH']}",
                    )
                    r_post_sig = subprocess.run(
                        [
                            str(TMUX_SH), "rotate-coordinator", "--repo", str(repo),
                            "--exec-cmd", f"printf 'POST_SIG_EPOCH=%s\\n' \"$CONDUCTOR_EPOCH\" > '{post_sig_marker}'; sleep 30",
                        ],
                        env=env_post_sig, capture_output=True, text=True,
                    )
                    self.assertEqual(r_post_sig.returncode, 0, r_post_sig.stdout + r_post_sig.stderr)
                    self.assertIn("ROTATE_SCHEDULED", r_post_sig.stdout)
                    dl_ps = time.monotonic() + 8.0
                    while time.monotonic() < dl_ps and not post_sig_marker.exists():
                        time.sleep(0.1)
                    self.assertTrue(post_sig_marker.exists(), "post-schedule signal broke scheduled rotation")
                    self.assertEqual(post_sig_marker.read_text(encoding="utf-8").strip(), "POST_SIG_EPOCH=2")
                    self.assertEqual(
                        json.loads(cfg_f.read_text(encoding="utf-8"))["coordinator_epoch"],
                        2,
                        "post-schedule signal erroneously rolled back coordinator_epoch 2->1",
                    )

                    # 6. Shared F_RDLCK reader on watch.lock MUST NOT be accepted as exclusive write-lock owner!
                    rd_lock_file = td_path / "rdlock_probe.lock"
                    rd_lock_file.write_text("0\n", encoding="utf-8")
                    rd_ready = td_path / "rdlock_ready"
                    rd_holder = subprocess.Popen(
                        [
                            sys.executable, "-c",
                            "import fcntl, pathlib, sys, time; "
                            "fh = open(sys.argv[1], 'r+'); "
                            "fcntl.lockf(fh.fileno(), fcntl.LOCK_SH); "
                            "pathlib.Path(sys.argv[2]).write_text('ok'); "
                            "time.sleep(30)",
                            str(rd_lock_file), str(rd_ready),
                        ],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    try:
                        dl_rd = time.monotonic() + 5.0
                        while time.monotonic() < dl_rd and not rd_ready.exists():
                            time.sleep(0.05)
                        self.assertTrue(rd_ready.exists())
                        wl_mod = load_watch_module()
                        self.assertIsNone(
                            wl_mod._get_posix_write_lock_owner(rd_lock_file),
                            "shared F_RDLCK reader must NEVER be reported as exclusive F_WRLCK owner",
                        )
                    finally:
                        rd_holder.terminate()
                        try:
                            rd_holder.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            rd_holder.kill()
                            rd_holder.wait()

                    # 7. Effort-level pre-dispatch guard (config default_worker_effort + --require-effort):
                    eff_slug = json.loads(cfg_f.read_text(encoding="utf-8"))["project_slug"]
                    eff_def_sess = f"claude-{eff_slug}-effdef"
                    eff_hi_sess = f"claude-{eff_slug}-effhi"
                    env_eff = dict(env_post_sig)
                    env_eff["CONDUCTOR_EPOCH"] = "2"
                    r_eff_cfg = subprocess.run(
                        [str(TMUX_SH), "config", "--repo", str(repo), "--set-default-effort", "high"],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_cfg.returncode, 0, r_eff_cfg.stdout + r_eff_cfg.stderr)
                    self.assertEqual(
                        json.loads(cfg_f.read_text(encoding="utf-8")).get("default_worker_effort"),
                        "high",
                    )

                    # Spawn a fake Claude worker pane showing default (medium) banner -> send MUST fail closed!
                    r_eff_def = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo),
                            "--suffix", "effdef",
                            "--cmd",
                            "python3 -c 'import time; print(\"▝▜██████▀  Opus 5.6 · Claude Ultra\\n❯\\n  bypass permissions on (shift+tab to cycle)\", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_def.returncode, 0, r_eff_def.stdout + r_eff_def.stderr)
                    time.sleep(0.5)
                    r_blk = subprocess.run(
                        [str(TMUX_SH), "send", "--session", eff_def_sess, "--repo", str(repo), "--text", "hello"],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertNotEqual(r_blk.returncode, 0, "default/medium Claude pane must be blocked when default_worker_effort=high")
                    self.assertIn("effort is 'default' (required '>=high')", r_blk.stderr)

                    # Explicit override --require-effort any MUST allow sending:
                    r_ovr = subprocess.run(
                        [
                            str(TMUX_SH), "send", "--session", eff_def_sess, "--repo", str(repo),
                            "--require-effort", "any", "--text", "hello",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_ovr.returncode, 0, r_ovr.stdout + r_ovr.stderr)

                    # Unsupported/unverified vendor pane MUST fail closed under both configured and explicit effort!
                    eff_unk_sess = f"agy-{eff_slug}-effunk"
                    r_eff_unk = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "agy", "--repo", str(repo),
                            "--suffix", "effunk",
                            "--cmd",
                            "python3 -c 'import time; print(\"Thinking...\", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_unk.returncode, 0, r_eff_unk.stdout + r_eff_unk.stderr)
                    time.sleep(0.5)
                    r_unk_blk = subprocess.run(
                        [
                            str(TMUX_SH), "send", "--session", eff_unk_sess, "--repo", str(repo),
                            "--allow-unknown", "--text", "hello",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertNotEqual(r_unk_blk.returncode, 0, "unsupported vendor must fail closed when effort guard active")
                    self.assertIn("does not expose a verifiable effort banner", r_unk_blk.stderr)

                    # Unsupported vendor (`agy`) showing RATE_LIMITED over historical Codex or Claude high scrollback MUST fail closed under --allow-unknown!
                    eff_rl_sess = f"agy-{eff_slug}-effrl"
                    r_eff_rl = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "agy", "--repo", str(repo),
                            "--suffix", "effrl",
                            "--cmd",
                            "python3 -c 'import time; print(\"› Ask Codex to do anything\\n  GPT-6.3-Astra high · ~/projects/demo\\nERROR: RESOURCE_EXHAUSTED: You have exhausted your capacity\\nGemini 4 Neon · Antigravity\", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_rl.returncode, 0, r_eff_rl.stdout + r_eff_rl.stderr)
                    time.sleep(0.5)
                    r_rl_blk = subprocess.run(
                        [
                            str(TMUX_SH), "send", "--session", eff_rl_sess, "--repo", str(repo),
                            "--allow-unknown", "--text", "hello",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertNotEqual(r_rl_blk.returncode, 0, "agy RATE_LIMITED over historical Codex high must fail closed even with --allow-unknown")
                    self.assertIn("vendor 'agy' does not expose a verifiable effort banner", r_rl_blk.stderr)

                    eff_rlc_sess = f"agy-{eff_slug}-effrlc"
                    r_eff_rlc = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "agy", "--repo", str(repo),
                            "--suffix", "effrlc",
                            "--cmd",
                            "python3 -c 'import time; print(\"▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\\n❯\\n  bypass permissions on (shift+tab to cycle)\\nERROR: RESOURCE_EXHAUSTED: You have exhausted your capacity\\nGemini 4 Neon · Antigravity\", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_rlc.returncode, 0, r_eff_rlc.stdout + r_eff_rlc.stderr)
                    time.sleep(0.5)
                    r_rlc_blk = subprocess.run(
                        [
                            str(TMUX_SH), "send", "--session", eff_rlc_sess, "--repo", str(repo),
                            "--allow-unknown", "--text", "hello",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertNotEqual(r_rlc_blk.returncode, 0, "agy RATE_LIMITED over historical Claude high must fail closed even with --allow-unknown")
                    self.assertIn("vendor 'agy' does not expose a verifiable effort banner", r_rlc_blk.stderr)

                    # Bare quota error (NO Antigravity footer, running under wrapper python3) over historical Claude/Codex high
                    # MUST NOT inherit historical vendor or effort under --allow-unknown!
                    eff_rlb_sess = f"agy-{eff_slug}-effrlb"
                    r_eff_rlb = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "agy", "--repo", str(repo),
                            "--suffix", "effrlb",
                            "--cmd",
                            "python3 -c 'import time; print(\"▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\\n❯\\n  bypass permissions on (shift+tab to cycle)\\nERROR: RESOURCE_EXHAUSTED: You have exhausted your capacity\", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_rlb.returncode, 0, r_eff_rlb.stdout + r_eff_rlb.stderr)
                    time.sleep(0.5)
                    r_rlb_blk = subprocess.run(
                        [
                            str(TMUX_SH), "send", "--session", eff_rlb_sess, "--repo", str(repo),
                            "--allow-unknown", "--text", "hello",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertNotEqual(r_rlb_blk.returncode, 0, "bare quota error over historical Claude high under wrapper cmd must fail closed")
                    self.assertIn("vendor 'unknown' does not expose a verifiable effort banner", r_rlb_blk.stderr)

                    # Claude's own post-quota footer corroborates vendor='claude', yet pre-quota effort MUST be invalidated across wrapped/unwrapped quota boundaries!
                    eff_rlcl_sess = f"claude-{eff_slug}-effrlcl"
                    r_eff_rlcl = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo),
                            "--suffix", "effrlcl",
                            "--cmd",
                            "python3 -c 'import time; print(\"▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\\n✕ You\\x27ve hit your\\nlimit · resets 2pm\\n❯\\n  bypass permissions on (shift+tab to cycle)\", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_rlcl.returncode, 0, r_eff_rlcl.stdout + r_eff_rlcl.stderr)
                    time.sleep(0.5)
                    r_rlcl_blk = subprocess.run(
                        [
                            str(TMUX_SH), "send", "--session", eff_rlcl_sess, "--repo", str(repo),
                            "--allow-unknown", "--text", "hello",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertNotEqual(r_rlcl_blk.returncode, 0, "pre-quota Claude effort must not survive wrapped quota boundary under --allow-unknown")
                    self.assertIn("effort is 'unverified' (required '>=high')", r_rlcl_blk.stderr)

                    # Spawn a fake Claude worker pane showing explicit max effort banner -> ordinal >= high MUST pass!
                    r_eff_hi = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo),
                            "--suffix", "effhi",
                            "--cmd",
                            "python3 -c 'import time; print(\"▝▜██████▀  Opus 5.6 with max effort · Claude Ultra\\n❯\\n  bypass permissions on (shift+tab to cycle)\", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_hi.returncode, 0, r_eff_hi.stdout + r_eff_hi.stderr)
                    time.sleep(0.5)
                    r_ok = subprocess.run(
                        [str(TMUX_SH), "send", "--session", eff_hi_sess, "--repo", str(repo), "--text", "hello"],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
                    self.assertIn("effort=max", r_ok.stdout)

                    # Spawn a fake Codex worker pane showing live footer high effort -> MUST pass!
                    eff_cdx_sess = f"codex-{eff_slug}-effcdx"
                    r_eff_cdx = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "codex", "--repo", str(repo),
                            "--suffix", "effcdx",
                            "--cmd",
                            "python3 -c 'import time; print(\"› Ask Codex to do anything\\n  GPT-6.3-Astra xhigh · ~/projects/demo · ? for shortcuts\", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_cdx.returncode, 0, r_eff_cdx.stdout + r_eff_cdx.stderr)
                    time.sleep(0.5)
                    r_cdx_ok = subprocess.run(
                        [str(TMUX_SH), "send", "--session", eff_cdx_sess, "--repo", str(repo), "--text", "hello"],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_cdx_ok.returncode, 0, r_cdx_ok.stdout + r_cdx_ok.stderr)
                    self.assertIn("effort=xhigh", r_cdx_ok.stdout)

                    # --clear returning to a bare shell MUST fail closed even with --allow-unknown (GPT R2 B1)!
                    eff_clr_sess = f"claude-{eff_slug}-effclr"
                    r_eff_clr = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo),
                            "--suffix", "effclr",
                            "--cmd",
                            "python3 -c 'import sys,time; print(\"▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\\n❯\\n  bypass permissions on (shift+tab to cycle)\", flush=True); line=sys.stdin.readline(); print(\"\\nuser@host ~ % \", flush=True); time.sleep(30)'",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_clr.returncode, 0, r_eff_clr.stdout + r_eff_clr.stderr)
                    time.sleep(0.5)
                    r_clr_blk = subprocess.run(
                        [
                            str(TMUX_SH), "send", "--session", eff_clr_sess, "--repo", str(repo),
                            "--clear", "--allow-unknown", "--text", "hello",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertNotEqual(r_clr_blk.returncode, 0, "--clear returning to non-IDLE/shell MUST fail closed even with --allow-unknown")
                    self.assertIn("did not return to IDLE after /clear", r_clr_blk.stderr)

                    # --clear with delayed readiness (stays WORKING for 1.4s past initial 1.0s sleep, then redraws clean IDLE high in-place) MUST succeed!
                    eff_delay_sess = f"claude-{eff_slug}-effdly"
                    dly_received = td_path / "effdly_received.txt"
                    dly_script = td_path / "effdly.py"
                    dly_script.write_text(
                        "import pathlib, sys, time\n"
                        "sys.stdout.write('\\x1b[H\\x1b[2J▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\\n❯\\n  bypass permissions on (shift+tab to cycle)\\n')\n"
                        "sys.stdout.flush()\n"
                        "_ = sys.stdin.readline()\n"
                        "sys.stdout.write('\\x1b[H\\x1b[2J✳ Clearing… (1s)\\n❯\\n  bypass permissions on · esc to interrupt\\n')\n"
                        "sys.stdout.flush()\n"
                        "time.sleep(1.4)\n"
                        "sys.stdout.write('\\x1b[H\\x1b[2J▝▜██████▀  Opus 5.6 with high effort · Claude Ultra\\n❯\\n  bypass permissions on (shift+tab to cycle)\\n')\n"
                        "sys.stdout.flush()\n"
                        "got = sys.stdin.readline()\n"
                        f"pathlib.Path({json.dumps(str(dly_received))}).write_text(got, encoding='utf-8')\n"
                        "time.sleep(30)\n",
                        encoding="utf-8",
                    )
                    r_eff_dly = subprocess.run(
                        [
                            str(TMUX_SH), "ensure", "--vendor", "claude", "--repo", str(repo),
                            "--suffix", "effdly",
                            "--cmd", f"python3 {shlex.quote(str(dly_script))}",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_eff_dly.returncode, 0, r_eff_dly.stdout + r_eff_dly.stderr)
                    time.sleep(0.5)
                    r_dly_ok = subprocess.run(
                        [
                            str(TMUX_SH), "send", "--session", eff_delay_sess, "--repo", str(repo),
                            "--clear", "--text", "hello-after-delay",
                        ],
                        env=env_eff, capture_output=True, text=True,
                    )
                    self.assertEqual(r_dly_ok.returncode, 0, r_dly_ok.stdout + r_dly_ok.stderr)
                    self.assertIn("effort=high", r_dly_ok.stdout)
                    dl_dly = time.monotonic() + 3.0
                    while time.monotonic() < dl_dly and not dly_received.exists():
                        time.sleep(0.1)
                    self.assertTrue(dly_received.exists(), "delayed-readiness worker never received pasted brief")
                    self.assertIn("hello-after-delay", dly_received.read_text(encoding="utf-8"))

                    # Malformed config.json MUST fail closed rather than silently disabling the effort guard!
                    orig_cfg = cfg_f.read_text(encoding="utf-8")
                    try:
                        cfg_f.write_text("{broken json\n", encoding="utf-8")
                        r_bad_cfg = subprocess.run(
                            [str(TMUX_SH), "send", "--session", eff_hi_sess, "--repo", str(repo), "--text", "hello"],
                            env=env_eff, capture_output=True, text=True,
                        )
                        self.assertNotEqual(r_bad_cfg.returncode, 0, "malformed config.json must fail closed")
                    finally:
                        cfg_f.write_text(orig_cfg, encoding="utf-8")
                finally:
                    subprocess.run(["tmux", "kill-server"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main(verbosity=2)
