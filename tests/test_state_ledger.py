#!/usr/bin/env python3
"""Automated tests for conductor's state-ledger.sh & conductor_lib project scoping."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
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
        # Keep TMUX_TMPDIR short (<104-byte macOS sockaddr_un.sun_path limit)
        self.tmux_tmpdir = Path(tempfile.mkdtemp(prefix="ct-", dir="/tmp"))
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
        shutil.rmtree(self.tmux_tmpdir, ignore_errors=True)

    def _clean_env(self, **extra: str) -> dict[str, str]:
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
        env["TMUX_TMPDIR"] = str(self.tmux_tmpdir)
        env["CONDUCTOR_RSI_HOME"] = ""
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

    def test_rotation_status_rotate_checkpoint_epoch_fence_and_rsi_surface(self) -> None:
        # 1. rotation-status: missing -> UNKNOWN, 0 -> OK, 1 -> ROTATE_SOON, 2 -> ROTATE_NOW
        r_unk = self._run("rotation-status", "--transcript", str(self.tmp / "missing.jsonl"))
        self.assertEqual(r_unk.returncode, 0)
        self.assertIn("ROTATION_STATUS=UNKNOWN", r_unk.stdout)

        tfile = self.tmp / "transcript.jsonl"
        tfile.write_text('{"type":"USER","text":"hi"}\n', encoding="utf-8")
        self.assertIn("ROTATION_STATUS=OK compactions=0", self._run("rotation-status", "--transcript", str(tfile)).stdout)

        tfile.write_text(
            '{"type":"USER","text":"hi"}\n{"type":"COMPACTION","created_at":"2026-12-22T01:00:00Z"}\n',
            encoding="utf-8",
        )
        self.assertIn("ROTATION_STATUS=ROTATE_SOON compactions=1", self._run("rotation-status", "--transcript", str(tfile)).stdout)

        tfile.write_text(
            '{"type":"COMPACTION","created_at":"2026-12-22T01:00:00Z"}\n'
            '{"type":"ASSISTANT","text":"Tool output quoting <CONTEXT_SUMMARY> inside code"}\n'
            '{"type":"USER","text":"<CONTEXT_SUMMARY>..."}\n',
            encoding="utf-8",
        )
        # Assistant/tool quoting <CONTEXT_SUMMARY> must NOT inflate compactions beyond 2!
        self.assertIn("ROTATION_STATUS=ROTATE_NOW compactions=2", self._run("rotation-status", "--transcript", str(tfile)).stdout)

        # 2. checkpoint-check --rotate passes cleanly on fresh init (includes ## 6. In-Flight & Re-arm)
        self.assertEqual(self._run("init", "--project", "demo").returncode, 0)
        r_rot_ok = self._run("checkpoint-check", "--rotate")
        self.assertEqual(r_rot_ok.returncode, 0, r_rot_ok.stdout + r_rot_ok.stderr)
        self.assertIn("CHECKPOINT_OK", r_rot_ok.stdout)

        # 3. Stale unlocked watch.lock passes; live flock-held .runtime/*/watch.lock FAILS and prints in DRIFT_ITEMS!
        rt_lane = self.repo / ".runtime" / "lane-x"
        rt_lane.mkdir(parents=True)
        rt_lock = rt_lane / "watch.lock"
        rt_lock.write_text("pid=999999 started=1\n", encoding="utf-8")
        self.assertEqual(self._run("checkpoint-check", "--rotate").returncode, 0)

        with open(rt_lock, "r+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            r_wl = self._run("checkpoint-check", "--rotate")
            self.assertNotEqual(r_wl.returncode, 0)
            self.assertIn("LEDGER_STATUS=DRIFT", r_wl.stdout)
            self.assertIn("DRIFT_ITEMS:", r_wl.stdout)
            self.assertIn("WATCHER_STILL_RUNNING", r_wl.stdout)
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

        # 4. Real live review_runner.py process holding active-reviews/*.lock FAILS --rotate!
        runner_sh = SKILL_DIR / "scripts" / "run-readonly-review.sh"
        slow_stub = self.tmp / "slow_review_stub.py"
        slow_stub.write_text(
            '#!/usr/bin/env python3\nimport json, time\ntime.sleep(3)\nprint(json.dumps({"result": "VERDICT: PASS\\nDone."}))\n',
            encoding="utf-8",
        )
        slow_stub.chmod(slow_stub.stat().st_mode | stat.S_IXUSR)
        rev_prompt = self.tmp / "rev_p.md"
        rev_prompt.write_text("Review\n", encoding="utf-8")
        rev_out = self.tmp / "rev_out.md"
        p_rev = subprocess.Popen(
            [
                str(runner_sh), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(rev_prompt), "--out", str(rev_out),
                "--cli-bin", str(slow_stub),
            ],
            env=self._clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            ar_dir = self.repo / ".git" / "conductor" / "active-reviews"
            dl_ar = time.monotonic() + 5.0
            while time.monotonic() < dl_ar and not list(ar_dir.glob("*.lock")):
                time.sleep(0.05)
            self.assertTrue(list(ar_dir.glob("*.lock")), "active-reviews lock not created by live review_runner")
            r_ar = self._run("checkpoint-check", "--rotate")
            self.assertNotEqual(r_ar.returncode, 0)
            self.assertIn("ACTIVE_REVIEW_RUNNING", r_ar.stdout)
        finally:
            p_rev.wait(timeout=10)
            if p_rev.stdout:
                p_rev.stdout.close()
            if p_rev.stderr:
                p_rev.stderr.close()
        # Once review finishes, lock is cleaned up and --rotate passes again
        self.assertEqual(self._run("checkpoint-check", "--rotate").returncode, 0)

        # 4b. Active merge.lock FAILS --rotate with MERGE_IN_PROGRESS!
        merge_lock = self.repo / ".git" / "conductor" / "merge.lock"
        merge_lock.parent.mkdir(parents=True, exist_ok=True)
        with open(merge_lock, "w+", encoding="utf-8") as mlf:
            fcntl.flock(mlf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            r_ml = self._run("checkpoint-check", "--rotate")
            self.assertNotEqual(r_ml.returncode, 0)
            self.assertIn("MERGE_IN_PROGRESS", r_ml.stdout)
            fcntl.flock(mlf.fileno(), fcntl.LOCK_UN)

        # 5. Missing ## 6. In-Flight section FAILS --rotate and prints in DRIFT_ITEMS!
        ledger_path = Path(self._run("path").stdout.strip())
        orig_ledger = ledger_path.read_text(encoding="utf-8")
        ledger_path.write_text(orig_ledger.split("## 6. In-Flight")[0], encoding="utf-8")
        r_no6 = self._run("checkpoint-check", "--rotate")
        self.assertNotEqual(r_no6.returncode, 0)
        self.assertIn("MISSING_INFLIGHT_SECTION", r_no6.stdout)
        ledger_path.write_text(orig_ledger, encoding="utf-8")

        # 6. CONDUCTOR_EPOCH split-brain fencing: stale epoch, Gen-0 empty epoch, matching/unrelated scope, leaf exemption
        cfg_p = self.repo / ".git" / "conductor" / "config.json"
        cfg_p.write_text(json.dumps({"protocol_version": 2, "project_slug": "demo", "coordinator_epoch": 2}) + "\n", encoding="utf-8")
        repo_scope = cl.repo_epoch_scope(cfg_p)
        for subcmd in ("audit", "checkpoint-check", "status", "init"):
            r_stale = self._run(subcmd, env_extra={"CONDUCTOR_EPOCH": "1", "CONDUCTOR_EPOCH_SCOPE": repo_scope})
            self.assertEqual(r_stale.returncode, 77, f"{subcmd} stale epoch got {r_stale.returncode}: {r_stale.stderr}")
            self.assertIn("stale CONDUCTOR_EPOCH", r_stale.stderr)
            # Gen-0 unset CONDUCTOR_EPOCH on rotated repo MUST also be fenced (rc=77) with adopt hint!
            r_gen0 = self._run(subcmd)
            self.assertEqual(r_gen0.returncode, 77, f"{subcmd} gen-0 empty epoch must exit 77, got {r_gen0.returncode}")
            self.assertIn("export CONDUCTOR_EPOCH=2", r_gen0.stderr)
        # Matching epoch + scope passes; unrelated repo scope passes; leaf depth=1 retains read-only audit!
        self.assertEqual(self._run("audit", env_extra={"CONDUCTOR_EPOCH": "2", "CONDUCTOR_EPOCH_SCOPE": repo_scope}).returncode, 0)
        self.assertEqual(self._run("audit", env_extra={"CONDUCTOR_EPOCH": "1", "CONDUCTOR_EPOCH_SCOPE": "0000000000000000"}).returncode, 0)
        self.assertEqual(self._run("audit", env_extra={"ORCHESTRATOR_DEPTH": "1"}).returncode, 0)

        # 7. Optional RSI_STATUS=DUE surfacing & crash isolation on malformed RSI JSON under isolated CONDUCTOR_RSI_HOME
        rsi_dir = self.tmp / "fake_rsi"
        rsi_dir.mkdir()
        (rsi_dir / "registry.json").write_text(
            json.dumps({"projects": {"demo": {"path": str(self.repo.resolve())}}}), encoding="utf-8"
        )
        rsi_py = rsi_dir / "rsi.py"
        # Verify probe_rsi passes --home <CONDUCTOR_RSI_HOME> explicitly to isolate override registries!
        rsi_py.write_text(
            'import json, sys\n'
            'assert "--home" in sys.argv and sys.argv[sys.argv.index("--home") + 1] == ' + repr(str(rsi_dir)) + ', sys.argv\n'
            'print(json.dumps({"should_run": True, "reason": "anomaly_interrupt", "per_project_slices": {"demo": 9}, "anomalies": ["demo:serial_gate_burst=3in30m"]}))\n',
            encoding="utf-8",
        )
        rsi_py.chmod(rsi_py.stat().st_mode | stat.S_IXUSR)
        r_rsi = self._run("audit", env_extra={"CONDUCTOR_EPOCH": "2", "CONDUCTOR_RSI_HOME": str(rsi_dir)})
        self.assertEqual(r_rsi.returncode, 0, r_rsi.stderr)
        self.assertIn("RSI_STATUS=DUE reason=anomaly_interrupt", r_rsi.stdout)
        self.assertIn("demo:serial_gate_burst=3in30m", r_rsi.stdout)

        # status surfaces RSI Class A red lights on line 2 (above 40-line cap) and stays silent when healthy!
        r_st_red = self._run("status", env_extra={"CONDUCTOR_EPOCH": "2", "CONDUCTOR_RSI_HOME": str(rsi_dir)})
        self.assertEqual(r_st_red.returncode, 0, r_st_red.stderr)
        st_lines = r_st_red.stdout.splitlines()
        self.assertGreaterEqual(len(st_lines), 2)
        self.assertTrue(st_lines[1].startswith("RED_LIGHTS: "), st_lines[:3])
        self.assertIn("RSI:demo:serial_gate_burst=3in30m", st_lines[1])

        # Routine workload_cadence / initial_calibration / Class B advisories with anomalies=[] MUST stay silent in status!
        for reason in ("workload_cadence", "initial_calibration"):
            rsi_py.write_text(
                f'import json; print(json.dumps({{"should_run": True, "reason": {reason!r}, "anomalies": [], "advisories": ["demo:slice_too_fat=12f/900L"]}}))\n',
                encoding="utf-8",
            )
            r_cad_st = self._run("status", env_extra={"CONDUCTOR_EPOCH": "2", "CONDUCTOR_RSI_HOME": str(rsi_dir)})
            self.assertEqual(r_cad_st.returncode, 0, r_cad_st.stderr)
            self.assertNotIn("RED_LIGHTS:", r_cad_st.stdout)
            # Scheduling visibility still remains in audit!
            r_cad_au = self._run("audit", env_extra={"CONDUCTOR_EPOCH": "2", "CONDUCTOR_RSI_HOME": str(rsi_dir)})
            self.assertIn(f"RSI_STATUS=DUE reason={reason}", r_cad_au.stdout)

        rsi_py.write_text('import json; print(json.dumps({"should_run": False, "anomalies": []}))\n', encoding="utf-8")
        r_st_ok = self._run("status", env_extra={"CONDUCTOR_EPOCH": "2", "CONDUCTOR_RSI_HOME": str(rsi_dir)})
        self.assertEqual(r_st_ok.returncode, 0, r_st_ok.stderr)
        self.assertNotIn("RED_LIGHTS:", r_st_ok.stdout)

        # Malformed/non-dict/non-string RSI outputs MUST NOT crash audit!
        for bad_payload in ("[]", "null", '{"should_run": true, "anomalies": [123, "bad\\nline"]}'):
            rsi_py.write_text(f"print({bad_payload!r})\n", encoding="utf-8")
            r_bad_rsi = self._run("audit", env_extra={"CONDUCTOR_EPOCH": "2", "CONDUCTOR_RSI_HOME": str(rsi_dir)})
            self.assertEqual(r_bad_rsi.returncode, 0, f"RSI crash on {bad_payload}: {r_bad_rsi.stderr}")
            self.assertIn("LEDGER_STATUS=OK", r_bad_rsi.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
