#!/usr/bin/env python3
"""Automated tests for conductor's state-ledger.sh & conductor_lib project scoping."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parent.parent
LEDGER_SH = SKILL_DIR / "scripts" / "state-ledger.sh"
sys.path.insert(0, str(SKILL_DIR / "scripts"))
import conductor_lib as cl  # noqa: E402


class StateLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="conductor-ledger-test-"))
        self.repo = self.tmp / "my repo"
        self.repo.mkdir()
        self.tmux_tmpdir = self.tmp / "tmux-sock"
        self.tmux_tmpdir.mkdir()
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "test@example.test")
        self._git("config", "user.name", "Test")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-q", "-m", "init")
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(".worktrees/\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _clean_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCHESTRATOR_DEPTH", "TMUX", "TMUX_PANE")}
        env["TMUX_TMPDIR"] = str(self.tmux_tmpdir)
        env.update(extra)
        return env

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        r = subprocess.run(
            ["git", *args], cwd=cwd or self.repo, check=True, capture_output=True, text=True
        )
        return r.stdout.strip()

    def _run(self, *args: str, cwd: Path | None = None, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(LEDGER_SH), *args],
            cwd=cwd or self.repo,
            env=self._clean_env(**(env_extra or {})),
            capture_output=True,
            text=True,
        )

    def test_init_honest_unverified_idempotent_depth_guarded_and_git_invisible(self) -> None:
        # Depth=1 must fail closed on init (rc=77)
        p_d1 = self._run("init", "--project", "demo", env_extra={"ORCHESTRATOR_DEPTH": "1"})
        self.assertEqual(p_d1.returncode, 77, p_d1.stderr)

        p1 = self._run("init", "--project", "demo")
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertIn("INITIALIZED ", p1.stdout)

        ledger_path = Path(self._run("path").stdout.strip())
        self.assertTrue(ledger_path.is_file())
        self.assertEqual(self._git("status", "--porcelain"), "")

        # Must NOT fabricate north-star or Pareto verification timestamps on init!
        orig = ledger_path.read_text(encoding="utf-8")
        self.assertIn("north_star_sha: UNVERIFIED", orig)
        self.assertIn("north_star_verified_at: NEVER", orig)
        self.assertIn("pareto_audit_at: NEVER", orig)

        # Strict pareto audit must fail until real verification is recorded
        r_strict = self._run("audit", "--strict-pareto")
        self.assertNotEqual(r_strict.returncode, 0)
        self.assertIn("PARETO_STATUS=STALE", r_strict.stdout)
        self.assertIn("NORTH_STAR_UNVERIFIED", r_strict.stdout)

        # Depth=1 must not overwrite via --force
        p_d1f = self._run("init", "--project", "evil", "--force", env_extra={"ORCHESTRATOR_DEPTH": "1"})
        self.assertEqual(p_d1f.returncode, 77)
        self.assertIn("project: demo", ledger_path.read_text(encoding="utf-8"))

        # Idempotent second init does not clobber edits
        ledger_path.write_text(orig + "\n- custom ruling: keep concise\n", encoding="utf-8")
        p2 = self._run("init", "--project", "demo")
        self.assertEqual(p2.returncode, 0)
        self.assertIn("EXISTS ", p2.stdout)
        self.assertIn("custom ruling: keep concise", ledger_path.read_text(encoding="utf-8"))

        # Linked worktree resolves the exact same state.md path
        wt = self.repo / ".worktrees" / "feat-a"
        self._git("worktree", "add", "-q", str(wt), "-b", "feat-a")
        wt_path = Path(self._run("path", "--repo", str(wt)).stdout.strip())
        self.assertEqual(wt_path.resolve(), ledger_path.resolve())

    def test_audit_and_checkpoint_detect_drift_naive_ts_malformed_cfg_and_dual_logs(self) -> None:
        r_miss = self._run("checkpoint-check")
        self.assertNotEqual(r_miss.returncode, 0)
        self.assertIn("LEDGER_STATUS=MISSING", r_miss.stdout)

        self.assertEqual(self._run("init", "--project", "demo").returncode, 0)
        r_ok = self._run("checkpoint-check")
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertIn("LEDGER_STATUS=OK", r_ok.stdout)
        self.assertIn("CHECKPOINT_OK", r_ok.stdout)

        # Naive ISO timestamps (without Z/+00:00) must NOT crash audit with TypeError
        ledger_path = Path(self._run("path").stdout.strip())
        head_sha = self._git("rev-parse", "--short=12", "main")
        txt = ledger_path.read_text(encoding="utf-8")
        txt = re.sub(r"^north_star_sha:.*$", f"north_star_sha: {head_sha}", txt, flags=re.M)
        txt = re.sub(r"^north_star_verified_at:.*$", "north_star_verified_at: 2026-01-01T00:00:00", txt, flags=re.M)
        txt = re.sub(r"^pareto_audit_at:.*$", "pareto_audit_at: 2026-01-01T00:00:00", txt, flags=re.M)
        ledger_path.write_text(txt, encoding="utf-8")
        r_naive = self._run("audit")
        self.assertEqual(r_naive.returncode, 0, r_naive.stderr)
        self.assertIn("LEDGER_STATUS=OK", r_naive.stdout)

        # Dual heavy logs: two ANCIENT logs (>48h old) must NOT trigger DUAL_HEAVY_LOGS; two fresh logs MUST
        c_hlog = self.repo / ".git" / "conductor" / "heavy.log"
        r_hlog = self.repo / ".runtime" / "heavy.log"
        r_hlog.parent.mkdir(parents=True, exist_ok=True)
        c_hlog.write_text("12-01 00:00:00 end a rc=0\n", encoding="utf-8")
        r_hlog.write_text("12-01 00:00:05 end b rc=0\n", encoding="utf-8")
        old_t = time.time() - (72 * 3600)
        os.utime(c_hlog, (old_t, old_t))
        os.utime(r_hlog, (old_t + 5, old_t + 5))
        r_old_logs = self._run("audit")
        self.assertNotIn("DUAL_HEAVY_LOGS", r_old_logs.stdout)

        now_t = time.time()
        os.utime(c_hlog, (now_t, now_t))
        os.utime(r_hlog, (now_t, now_t))
        r_fresh_logs = self._run("audit")
        self.assertIn("DUAL_HEAVY_LOGS", r_fresh_logs.stdout)

        # Advance main -> MAIN_DRIFT detected
        (self.repo / "README.md").write_text("v2\n", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-q", "-m", "v2")
        new_sha = self._git("rev-parse", "--short=12", "main")

        r_drift = self._run("checkpoint-check")
        self.assertNotEqual(r_drift.returncode, 0)
        self.assertIn("MAIN_DRIFT", r_drift.stdout)

        # Create untracked worktree -> UNTRACKED_WORKTREE detected
        wt = self.repo / ".worktrees" / "feat-b"
        self._git("worktree", "add", "-q", str(wt), "-b", "feat-b")
        r_wt = self._run("checkpoint-check")
        self.assertNotEqual(r_wt.returncode, 0)
        self.assertIn("UNTRACKED_WORKTREE: feat-b", r_wt.stdout)

        # Fix main_sha & add feat-b -> passes again
        txt = ledger_path.read_text(encoding="utf-8")
        txt = re.sub(r"^main_sha:.*$", f"main_sha: {new_sha}", txt, flags=re.M)
        txt += "\n| feat-b | codex | .worktrees/feat-b (feat-b) | " + new_sha + " | RUNNING | - | - |\n"
        ledger_path.write_text(txt, encoding="utf-8")
        r_fixed = self._run("checkpoint-check")
        self.assertEqual(r_fixed.returncode, 0, r_fixed.stdout + r_fixed.stderr)
        self.assertIn("CHECKPOINT_OK", r_fixed.stdout)

        # Malformed config.json must surface CONFIG_ERROR drift (never silently ignored)
        cfg = self.repo / ".git" / "conductor" / "config.json"
        cfg.write_text("{broken json", encoding="utf-8")
        r_bad_cfg = self._run("checkpoint-check")
        self.assertNotEqual(r_bad_cfg.returncode, 0)
        self.assertIn("CONFIG_ERROR", r_bad_cfg.stdout)
        cfg.unlink()

        # External worktree outside .worktrees/ is surfaced as [EXT]
        ext_wt = self.tmp / "ext-cache" / "my repo"
        self._git("worktree", "add", "-q", "--detach", str(ext_wt))
        r_ext = self._run("checkpoint-check")
        self.assertEqual(r_ext.returncode, 0, r_ext.stdout + r_ext.stderr)
        self.assertIn("[EXT] ext-cache/my repo", r_ext.stdout)

        # Over line budget -> fails checkpoint-check and warns on recite
        r_over = self._run("checkpoint-check", "--max-lines", "5")
        self.assertNotEqual(r_over.returncode, 0)
        self.assertIn("OVER_BUDGET", r_over.stdout)

        r_rec = self._run("recite", "--max-lines", "5")
        self.assertEqual(r_rec.returncode, 0)
        self.assertIn("LEDGER_BUDGET_WARNING", r_rec.stderr)

    def test_recite_fails_cleanly_when_missing(self) -> None:
        r = self._run("recite")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MISSING ", r.stderr)

    def test_status_bounded_physical_lines_and_exact_project_scoping(self) -> None:
        self.assertEqual(self._run("init", "--project", "demo-proj").returncode, 0)
        cfg = self.repo / ".git" / "conductor" / "config.json"
        # Include embedded newline in heavy_lock_cmd to test physical line cap & sanitization
        cfg.write_text(
            '{"protocol_version":2,"project_slug":"demo-proj","coordinator_session":"conductor-demo-proj","coordinator_vendor":"agy","heavy_lock_cmd":"tools/heavy.sh\\nFAKE_LINE"}\n',
            encoding="utf-8",
        )
        r = self._run("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertLessEqual(len(lines), 40, f"status exceeded 40 physical lines: {len(lines)}")
        self.assertIn("coord=conductor-demo-proj (agy)", r.stdout)
        self.assertNotIn("\nFAKE_LINE\n", r.stdout)
        self.assertIn("(none matching project slug)", r.stdout)

    def test_exact_project_session_membership_prevents_hyphenated_slug_collisions(self) -> None:
        specs = {"claude-demo-eval"}
        self.assertEqual(cl.classify_project_session("conductor-demo", "demo", "conductor-demo", specs), "COORD")
        self.assertEqual(cl.classify_project_session("claude-demo", "demo", "conductor-demo", specs), "WORKER")
        self.assertEqual(cl.classify_project_session("codex-demo", "demo", "conductor-demo", specs), "WORKER")
        self.assertEqual(cl.classify_project_session("agy-demo", "demo", "conductor-demo", specs), "WORKER")
        self.assertEqual(cl.classify_project_session("claude-demo-eval", "demo", "conductor-demo", specs), "SPEC")
        # Hyphenated sibling project `demo-api` MUST NOT match project `demo`!
        self.assertIsNone(cl.classify_project_session("codex-demo-api", "demo", "conductor-demo", specs))
        self.assertIsNone(cl.classify_project_session("claude-demo-web", "demo", "conductor-demo", specs))
        # Unless tmux session explicitly declares CONDUCTOR_COORDINATOR == conductor-demo
        self.assertEqual(
            cl.classify_project_session("codex-demo-s2", "demo", "conductor-demo", specs, env_coordinator="conductor-demo"),
            "WORKER",
        )
        # Conversely, project `demo-api` MUST reject `codex-demo-api` if its CONDUCTOR_COORDINATOR is `conductor-demo`!
        self.assertEqual(
            cl.classify_project_session("codex-demo-api", "demo", "conductor-demo", specs, env_coordinator="conductor-demo"),
            "WORKER",
        )
        self.assertIsNone(
            cl.classify_project_session("codex-demo-api", "demo-api", "conductor-demo-api", set(), env_coordinator="conductor-demo")
        )

    def test_strict_config_rejects_malformed_types_and_diverged_north_star(self) -> None:
        cfg_p = self.repo / ".git" / "conductor" / "config.json"
        cfg_p.parent.mkdir(parents=True, exist_ok=True)
        for bad_json in (
            '{"heavy_lock_cmd": false}',
            '{"heavy_lock_cmd": []}',
            '{"heavy_lock_cmd": null}',
            '{"protocol_version": true}',
            '{"specialists": [123]}',
            '{"specialists": null}',
            '{"project_slug": null}',
            '{"coordinator_vendor": "unknown"}',
        ):
            cfg_p.write_text(bad_json + "\n", encoding="utf-8")
            with self.assertRaises(ValueError, msg=f"strict load_config must reject {bad_json}"):
                cl.load_config(cfg_p, strict=True)
        cfg_p.unlink()

        # Divergent north_star_sha on an unrelated side branch MUST warn NORTH_STAR_DIVERGED
        self.assertEqual(self._run("init", "--project", "demo").returncode, 0)
        self._git("checkout", "-q", "-b", "side-branch")
        (self.repo / "side.txt").write_text("side\n", encoding="utf-8")
        self._git("add", "side.txt")
        self._git("commit", "-q", "-m", "side commit")
        side_sha = self._git("rev-parse", "--short=12", "HEAD")
        self._git("checkout", "-q", "main")
        ledger_path = Path(self._run("path").stdout.strip())
        txt = ledger_path.read_text(encoding="utf-8")
        txt = re.sub(r"^north_star_sha:.*$", f"north_star_sha: {side_sha}", txt, flags=re.M)
        txt = re.sub(r"^north_star_verified_at:.*$", "north_star_verified_at: 2026-12-17T00:00:00Z", txt, flags=re.M)
        txt = re.sub(r"^pareto_audit_at:.*$", "pareto_audit_at: 2026-12-17T00:00:00Z", txt, flags=re.M)
        ledger_path.write_text(txt, encoding="utf-8")
        r_div = self._run("audit", "--strict-pareto")
        self.assertNotEqual(r_div.returncode, 0)
        self.assertIn("NORTH_STAR_DIVERGED", r_div.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
