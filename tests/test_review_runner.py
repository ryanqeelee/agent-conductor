#!/usr/bin/env python3
"""Automated unit & failure-mode tests for conductor's review_runner.py & run-readonly-review.sh.
Uses local stub CLIs only — zero real LLM calls or network access.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parent.parent
WRAPPER = SKILL_DIR / "scripts" / "run-readonly-review.sh"
RUNNER = SKILL_DIR / "scripts" / "review_runner.py"


def make_stub(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestReviewRunner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="conductor-test-"))
        self.repo = self.tmp / "repo with space"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.test"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo, check=True)
        (self.repo / "app.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.txt"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        self.base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        self.prompt = self.tmp / "prompt.md"
        self.prompt.write_text("Review carefully.\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def clean_env(self, **extra: str) -> dict[str, str]:
        env = dict(os.environ)
        for k in (
            "ORCHESTRATOR_DEPTH",
            "CONDUCTOR_EPOCH",
            "CONDUCTOR_EPOCH_SCOPE",
            "ANTIGRAVITY_CONVERSATION_ID",
            "ANTIGRAVITY_LS_ADDRESS",
            "ANTIGRAVITY_CSRF_TOKEN",
        ):
            env.pop(k, None)
        env.update(extra)
        return env

    def test_recursion_guard_fail_closed(self) -> None:
        out = self.tmp / "out.md"
        for bad_depth in ("1", "2", "1-1", "true", "yes"):
            res = subprocess.run(
                [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--prompt", str(self.prompt), "--out", str(out)],
                env=self.clean_env(ORCHESTRATOR_DEPTH=bad_depth),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(res.returncode, 77, f"depth={bad_depth!r} must exit 77, got {res.returncode}: {res.stderr}")
            self.assertFalse(out.exists())

    def test_no_clobber_prompt_or_existing_out(self) -> None:
        stub = make_stub(self.tmp / "stub.py", 'import json; print(json.dumps({"result":"VERDICT: PASS"}))\n')
        res = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--prompt", str(self.prompt), "--out", str(self.prompt), "--cli-bin", str(stub)],
            env=self.clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(res.returncode, 2)
        self.assertEqual(self.prompt.read_text(encoding="utf-8"), "Review carefully.\n")

        existing = self.tmp / "existing.md"
        existing.write_text("keep-me\n", encoding="utf-8")
        res2 = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--prompt", str(self.prompt), "--out", str(existing), "--cli-bin", str(stub)],
            env=self.clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(res2.returncode, 2)
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep-me\n")

    def test_relative_paths_proto2_header_private_diff_dir_and_out_inside_repo(self) -> None:
        (self.repo / "app.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-q", "-am", "update"], cwd=self.repo, check=True)
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        stub = make_stub(
            self.tmp / "claude_stub.py",
            """
import json, os, sys
stdin_text = sys.stdin.read()
assert "[CONDUCTOR-LEAF depth=1 role=reviewer proto=2 coordinator=" in stdin_text, stdin_text[:200]
assert os.environ.get("ORCHESTRATOR_DEPTH") == "1"
assert os.environ.get("CONDUCTOR_COORDINATOR"), "missing CONDUCTOR_COORDINATOR"
assert "--restricted" in sys.argv
assert "--strict-mcp-config" in sys.argv
assert "--add-dir" in sys.argv
add_idx = sys.argv.index("--add-dir")
add_val = sys.argv[add_idx + 1]
assert add_val != "/tmp" and add_val.endswith("/diff_pack"), f"diff dir not isolated: {add_val}"
assert "bypassPermissions" not in sys.argv
print(json.dumps({
    "result": "VERDICT: PASS\\nAll clean.",
    "is_error": False,
    "session_id": "sess-123",
    "usage": {"cache_read_input_tokens": 500}
}))
""",
        )
        # Put --out INSIDE the reviewed git repo to verify runner artifacts never trigger false READONLY_VIOLATION!
        res = subprocess.run(
            [
                str(WRAPPER),
                "--vendor", "claude",
                "--model", "claude-fable-5-2",
                "--cwd", str(self.repo),
                "--prompt", str(self.prompt),
                "--out", str(self.repo / "review_out" / "rev.md"),
                "--diff", f"{self.base_sha}..{head_sha}",
                "--cli-bin", str(stub),
            ],
            env=self.clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = self.repo / "review_out" / "rev.md"
        diff_pack = self.repo / "review_out" / "rev.md.diff"
        meta = json.loads((self.repo / "review_out" / "rev.md.meta.json").read_text(encoding="utf-8"))
        self.assertTrue(out.is_file())
        self.assertIn("VERDICT: PASS", out.read_text(encoding="utf-8"))
        self.assertIn("+v2", diff_pack.read_text(encoding="utf-8"))
        self.assertEqual(meta["execution_status"], "SUCCESS")
        self.assertEqual(meta["review_verdict"], "PASS")
        self.assertEqual(meta["session_id"], "sess-123")

    def test_claude_error_and_empty_output_never_pass(self) -> None:
        err_stub = make_stub(
            self.tmp / "claude_err.py",
            'import json; print(json.dumps({"is_error": True, "subtype": "error_max_turns", "result": ""}))\n',
        )
        out = self.tmp / "fail.md"
        res = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out), "--cli-bin", str(err_stub)],
            env=self.clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(res.returncode, 65)
        self.assertFalse(out.exists())
        meta = json.loads((self.tmp / "fail.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["execution_status"], "ERROR")
        self.assertEqual(meta["review_verdict"], "INCOMPLETE")

    def test_codex_fresh_and_resumed_both_enforce_readonly_and_single_agent(self) -> None:
        bad_stub = make_stub(self.tmp / "codex_bad.py", "import sys; sys.exit(0)\n")
        out1 = self.tmp / "codex_empty.md"
        res1 = subprocess.run(
            [str(WRAPPER), "--vendor", "codex", "--model", "gpt-6.3-astra", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out1), "--cli-bin", str(bad_stub)],
            env=self.clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(res1.returncode, 65)
        self.assertFalse(out1.exists())

        ok_stub = make_stub(
            self.tmp / "codex_ok.py",
            """
import json, sys
argv = sys.argv[1:]
assert "-a" in argv and "never" in argv, argv
assert "-s" in argv and "read-only" in argv, argv
assert "--disable" in argv and "multi_agent" in argv, argv
if "resume" in argv:
    assert any("sandbox_mode" in a and "read-only" in a for a in argv), f"resume missing sandbox_mode=read-only: {argv}"
idx = argv.index("-o")
out_p = argv[idx + 1]
with open(out_p, "w", encoding="utf-8") as f:
    if "resume" in argv:
        f.write("VERDICT: PASS\\nResumed cleanly.\\n")
    else:
        f.write("VERDICT: BLOCK\\n[B1] app.txt:1 — bad\\n")
print(json.dumps({"type": "thread.started", "thread_id": "thr-99"}))
print(json.dumps({"type": "turn.completed", "usage": {"cached_input_tokens": 1200}}))
""",
        )
        out2 = self.tmp / "codex_ok.md"
        res2 = subprocess.run(
            [str(WRAPPER), "--vendor", "codex", "--model", "gpt-6.3-astra", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out2), "--keep-session", "--strict-verdict", "--cli-bin", str(ok_stub)],
            env=self.clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(res2.returncode, 10, res2.stderr)
        meta = json.loads((self.tmp / "codex_ok.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["execution_status"], "SUCCESS")
        self.assertEqual(meta["review_verdict"], "BLOCK")
        self.assertEqual(meta["session_id"], "thr-99")

        # Now resume the session and verify read-only + multi_agent disable flags are enforced on resume!
        out3 = self.tmp / "codex_resumed.md"
        res3 = subprocess.run(
            [str(WRAPPER), "--vendor", "codex", "--model", "gpt-6.3-astra", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out3), "--resume", "thr-99", "--cli-bin", str(ok_stub)],
            env=self.clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(res3.returncode, 0, res3.stderr)
        meta3 = json.loads((self.tmp / "codex_resumed.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta3["execution_status"], "SUCCESS")
        self.assertEqual(meta3["review_verdict"], "PASS")

    def test_strict_first_line_verdict_and_council_decisions(self) -> None:
        # 1. Body-buried VERDICT: PASS must NOT pass
        buried_stub = make_stub(
            self.tmp / "buried.py",
            'import json; print(json.dumps({"result": "Unable to review. Example only:\\nVERDICT: PASS\\n"}))\n',
        )
        out1 = self.tmp / "buried.md"
        r1 = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out1), "--cli-bin", str(buried_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r1.returncode, 65, r1.stderr)
        meta1 = json.loads((self.tmp / "buried.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta1["review_verdict"], "INCOMPLETE")

        # 2. Trailing prose on verdict line must NOT pass
        prose_stub = make_stub(
            self.tmp / "prose.py",
            'import json; print(json.dumps({"result": "VERDICT: PASS subject to checking\\n"}))\n',
        )
        out2 = self.tmp / "prose.md"
        r2 = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out2), "--cli-bin", str(prose_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r2.returncode, 65, r2.stderr)
        meta2 = json.loads((self.tmp / "prose.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta2["review_verdict"], "INCOMPLETE")

        # 3. Council verdicts APPROVE / APPROVE_WITH_CONDITIONS / OPTION_A succeed under --role council
        for verdict in ("APPROVE", "APPROVE_WITH_CONDITIONS", "OPTION_A"):
            c_stub = make_stub(
                self.tmp / f"council_{verdict}.py",
                f'import json; print(json.dumps({{"result": "VERDICT: {verdict}\\nRationale.\\n"}}))\n',
            )
            out_c = self.tmp / f"council_{verdict}.md"
            rc = subprocess.run(
                [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--role", "council", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out_c), "--cli-bin", str(c_stub)],
                env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.assertEqual(rc.returncode, 0, f"verdict={verdict} failed: {rc.stderr}")
            mc = json.loads((self.tmp / f"council_{verdict}.md.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(mc["execution_status"], "SUCCESS")
            self.assertEqual(mc["review_verdict"], verdict)

        # 4. Malformed council option token with trailing prose MUST be rejected
        bad_opt = make_stub(
            self.tmp / "council_bad_opt.py",
            'import json; print(json.dumps({"result": "VERDICT: OPTION_A subject to checking\\n"}))\n',
        )
        out_bo = self.tmp / "council_bad_opt.md"
        r_bo = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--role", "council", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out_bo), "--cli-bin", str(bad_opt)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_bo.returncode, 65, r_bo.stderr)
        self.assertFalse(out_bo.exists())

        # 5. Initial approval followed by conflicting/malformed second VERDICT line MUST be rejected
        conflict_stub = make_stub(
            self.tmp / "council_conflict.py",
            'import json; print(json.dumps({"result": "VERDICT: APPROVE\\nWait...\\nVERDICT: BLOCK due to errors\\n"}))\n',
        )
        out_cf = self.tmp / "council_conflict.md"
        r_cf = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--role", "council", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out_cf), "--cli-bin", str(conflict_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_cf.returncode, 65, r_cf.stderr)
        self.assertFalse(out_cf.exists())

    def test_proxy_mode_direct_and_env_file_allowlist_and_credential_rejection(self) -> None:
        stub = make_stub(
            self.tmp / "proxy_stub.py",
            """
import json, os
for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE"):
    assert k not in os.environ, f"{k} leaked!"
np = os.environ.get("NO_PROXY", "")
assert "example.test" in np and "127.0.0.1" in np and "localhost" in np
print(json.dumps({"result": "VERDICT: PASS"}))
""",
        )
        out = self.tmp / "proxy.md"
        res = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out), "--proxy-mode", "direct", "--cli-bin", str(stub)],
            env=self.clean_env(
                HTTP_PROXY="http://127.0.0.1:9999",
                HTTPS_PROXY="http://127.0.0.1:9999",
                http_proxy="http://127.0.0.1:9999",
                https_proxy="http://127.0.0.1:9999",
                NODE_EXTRA_CA_CERTS="/tmp/fake.pem",
                SSL_CERT_FILE="/tmp/fake.pem",
                NO_PROXY="example.test",
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        # env-file must reject non-allowlisted vars AND credential-bearing proxy URLs
        bad_env1 = self.tmp / "bad1.env"
        bad_env1.write_text("export ARBITRARY_INJECTED_VAR=evil\n", encoding="utf-8")
        r_bad1 = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "e1.md"), "--proxy-mode", "env-file", "--env-file", str(bad_env1), "--cli-bin", str(stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_bad1.returncode, 2)
        self.assertIn("disallowed variable", r_bad1.stderr)

        bad_env2 = self.tmp / "bad2.env"
        bad_env2.write_text("export HTTP_PROXY='http://user:topsecret@proxy.example.test:8080'\n", encoding="utf-8")
        r_bad2 = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "e2.md"), "--proxy-mode", "env-file", "--env-file", str(bad_env2), "--cli-bin", str(stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_bad2.returncode, 2)
        self.assertIn("embedded credentials", r_bad2.stderr)
        self.assertNotIn("topsecret", r_bad2.stderr)

    def test_timeout_and_early_leader_exit_reap_surviving_descendants(self) -> None:
        # Case A: timeout kills grandchild that ignores SIGTERM
        pid_file = self.tmp / "grandchild.pid"
        hang_stub = make_stub(
            self.tmp / "hang_stub.py",
            f"""
import signal, subprocess, time
p = subprocess.Popen(["python3", "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
open({str(pid_file)!r}, "w").write(str(p.pid))
time.sleep(60)
""",
        )
        out = self.tmp / "timeout.md"
        res = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out), "--timeout", "2", "--cli-bin", str(hang_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(res.returncode, 124)
        self.assertFalse(out.exists())
        gc_pid = int(pid_file.read_text().strip())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(gc_pid, 0)

        # Case B: leader exits cleanly early while grandchild survives -> runner still reaps grandchild!
        pid_file2 = self.tmp / "orphan.pid"
        early_stub = make_stub(
            self.tmp / "early_stub.py",
            f"""
import json, subprocess
p = subprocess.Popen(
    ["python3", "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
open({str(pid_file2)!r}, "w").write(str(p.pid))
print(json.dumps({{"result": "VERDICT: PASS"}}))
""",
        )
        out2 = self.tmp / "early.md"
        res2 = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-opus-5-5", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out2), "--cli-bin", str(early_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        gc_pid2 = int(pid_file2.read_text().strip())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(gc_pid2, 0)

    def test_git_readonly_tripwire_catches_new_and_already_dirty_mutations(self) -> None:
        # 1. Untracked file creation
        mut_stub = make_stub(
            self.tmp / "mut_stub.py",
            'import json\nopen("dirty_leak.txt", "w").write("oops")\nprint(json.dumps({"result": "VERDICT: PASS"}))\n',
        )
        out = self.tmp / "trip.md"
        res = subprocess.run(
            [str(WRAPPER), "--vendor", "agy", "--model", "gemini-4-neon", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out), "--cli-bin", str(mut_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(res.returncode, 78, res.stderr)
        self.assertFalse(out.exists())
        meta = json.loads((self.tmp / "trip.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["execution_status"], "READONLY_VIOLATION")
        (self.repo / "dirty_leak.txt").unlink()

        # 2. In-place edit of ALREADY-modified tracked file (identical porcelain status, different content hash!)
        (self.repo / "app.txt").write_text("dirty-before\n", encoding="utf-8")
        mut_dirty_stub = make_stub(
            self.tmp / "mut_dirty_stub.py",
            'import json\nopen("app.txt", "w").write("dirty-mutated-by-reviewer\\n")\nprint(json.dumps({"result": "VERDICT: PASS"}))\n',
        )
        out2 = self.tmp / "trip_dirty.md"
        res2 = subprocess.run(
            [str(WRAPPER), "--vendor", "agy", "--model", "gemini-4-neon", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out2), "--cli-bin", str(mut_dirty_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(res2.returncode, 78, res2.stderr)
        self.assertFalse(out2.exists())
        meta2 = json.loads((self.tmp / "trip_dirty.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta2["execution_status"], "READONLY_VIOLATION")

        # 3. Subdirectory --cwd MUST still catch staged-only mutations in a sibling directory
        #    even when porcelain status (MM) and worktree content hash stay identical!
        sub_dir = self.repo / "sub"
        sib_dir = self.repo / "sibling"
        sub_dir.mkdir()
        sib_dir.mkdir()
        sib_file = sib_dir / "foo.txt"
        sib_file.write_text("base\n", encoding="utf-8")
        (sub_dir / "keep.txt").write_text("ok\n", encoding="utf-8")
        subprocess.run(["git", "add", "sub/keep.txt", "sibling/foo.txt"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add sub and sibling"], cwd=self.repo, check=True)
        # Put sibling/foo.txt into MM state (staged-v1 in index, wt-keep in working tree)
        sib_file.write_text("staged-v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "sibling/foo.txt"], cwd=self.repo, check=True)
        sib_file.write_text("wt-keep\n", encoding="utf-8")
        mut_stage_stub = make_stub(
            self.tmp / "mut_stage_stub.py",
            f"""import json, pathlib, subprocess
repo = pathlib.Path({str(self.repo)!r})
sib = repo / "sibling" / "foo.txt"
sib.write_text("staged-v2\\n", encoding="utf-8")
subprocess.run(["git", "-C", str(repo), "add", "sibling/foo.txt"], check=True)
sib.write_text("wt-keep\\n", encoding="utf-8")
print(json.dumps({{"result": "VERDICT: PASS"}}))
""",
        )
        out3 = self.tmp / "trip_subdir_stage.md"
        res3 = subprocess.run(
            [str(WRAPPER), "--vendor", "agy", "--model", "gemini-4-neon", "--cwd", str(sub_dir), "--prompt", str(self.prompt), "--out", str(out3), "--cli-bin", str(mut_stage_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(res3.returncode, 78, res3.stderr)
        self.assertFalse(out3.exists())
        meta3 = json.loads((self.tmp / "trip_subdir_stage.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta3["execution_status"], "READONLY_VIOLATION")

    def test_positive_vendor_model_validation_and_fallback_enforcement(self) -> None:
        stub = make_stub(self.tmp / "noop_stub.py", 'import json; print(json.dumps({"result":"VERDICT: PASS"}))\n')
        bad_cases = [
            ("claude", "gpt-6.3-astra", ""),
            ("claude", "gpt4o", ""),
            ("claude", "gemini2.5", ""),
            ("claude", "llama-3", ""),
            ("claude", "", ""),
            ("claude", "claude-opus-5-5", "gemini-4-neon"),
            ("claude", "claude-opus-5-5", "llama-3"),
            ("codex", "claude-fable-5-2", ""),
            ("codex", "llama-3", ""),
            ("codex", "gpt-6.3-astra", "gpt-5.4"),  # --fallback-model unsupported on codex
            ("agy", "gpt-6.3-astra", ""),
            ("agy", "llama-3", ""),
            ("agy", "gemini-4-neon", "gemini-3-pro"),  # --fallback-model unsupported on agy
        ]
        for idx, (vendor, model, fb) in enumerate(bad_cases):
            out = self.tmp / f"bad_pair_{idx}.md"
            cmd = [
                str(WRAPPER), "--vendor", vendor, "--model", model,
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out),
                "--cli-bin", str(stub),
            ]
            if fb:
                cmd.extend(["--fallback-model", fb])
            res = subprocess.run(cmd, env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertEqual(res.returncode, 2, f"case {(vendor, model, fb)} should fail rc=2, got {res.returncode}: {res.stderr}")
            self.assertFalse(out.exists())

    def test_add_dir_forwarded_to_claude_and_agy_not_codex(self) -> None:
        extra_dir = self.tmp / "extra_materials"
        extra_dir.mkdir()
        claude_stub = make_stub(
            self.tmp / "add_dir_claude.py",
            f'import json, sys; assert "--add-dir" in sys.argv and {str(extra_dir.resolve())!r} in sys.argv; print(json.dumps({{"result": "VERDICT: PASS"}}))\n',
        )
        out_c = self.tmp / "add_dir_c.md"
        res_c = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out_c), "--add-dir", str(extra_dir), "--cli-bin", str(claude_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(res_c.returncode, 0, res_c.stderr)

        codex_stub = make_stub(
            self.tmp / "add_dir_codex.py",
            """
import json, sys
assert "--add-dir" not in sys.argv, "codex --add-dir is writable and must never be passed in read-only mode"
out_p = sys.argv[sys.argv.index("-o") + 1]
open(out_p, "w", encoding="utf-8").write("VERDICT: PASS\\n")
print(json.dumps({"type": "thread.started", "thread_id": "t1"}))
""",
        )
        out_x = self.tmp / "add_dir_x.md"
        res_x = subprocess.run(
            [str(WRAPPER), "--vendor", "codex", "--model", "gpt-6.3-astra", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out_x), "--add-dir", str(extra_dir), "--cli-bin", str(codex_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(res_x.returncode, 0, res_x.stderr)

    def test_plain_sleep_timeout_and_sigterm_cancel_clean_on_macos(self) -> None:
        # Regression for macOS zombie-only pgid EPERM crash on ordinary SIGTERM exit + direct runner cancel.
        sleep_stub = make_stub(self.tmp / "plain_sleep.py", "import time; time.sleep(60)\n")
        out_to = self.tmp / "plain_timeout.md"
        r_to = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out_to), "--timeout", "1", "--cli-bin", str(sleep_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_to.returncode, 124, r_to.stderr)
        self.assertNotIn("Traceback", r_to.stderr)
        self.assertFalse(out_to.exists())
        meta_to = json.loads((self.tmp / "plain_timeout.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_to["execution_status"], "TIMEOUT")

        # Direct SIGTERM cancellation of runner writes CANCELED metadata and cleans up cleanly
        ready_cn = self.tmp / "plain_cancel.ready"
        cancel_stub = make_stub(
            self.tmp / "plain_cancel_sleep.py",
            f"import time\nopen({str(ready_cn)!r}, 'w').write('1')\ntime.sleep(60)\n",
        )
        out_cn = self.tmp / "plain_cancel.md"
        p = subprocess.Popen(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out_cn), "--timeout", "30", "--cli-bin", str(cancel_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        dl_cn = time.monotonic() + 10.0
        while time.monotonic() < dl_cn and not ready_cn.exists():
            time.sleep(0.05)
        self.assertTrue(ready_cn.exists(), "cancel_stub never reached ready state before SIGTERM")
        p.send_signal(signal.SIGTERM)
        _, stderr_cn = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 143, stderr_cn)
        self.assertNotIn("Traceback", stderr_cn)
        self.assertFalse(out_cn.exists())
        meta_cn = json.loads((self.tmp / "plain_cancel.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_cn["execution_status"], "CANCELED")

    def test_non_git_admission_symlink_protection_unreadable_file_and_overwrite_clears_stale(self) -> None:
        pass_stub = make_stub(self.tmp / "pass_stub.py", 'import json; print(json.dumps({"result":"VERDICT: PASS"}))\n')
        fail_stub = make_stub(self.tmp / "fail_stub.py", 'import sys; sys.stderr.write("boom\\n"); sys.exit(1)\n')

        # 1. Non-git dir MUST require explicit --allow-non-git for ALL vendors (not just codex)
        non_git = self.tmp / "not_a_repo"
        non_git.mkdir()
        r_ng = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--cwd", str(non_git), "--prompt", str(self.prompt), "--out", str(self.tmp / "ng.md"), "--cli-bin", str(pass_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_ng.returncode, 2, r_ng.stderr)
        self.assertIn("--allow-non-git", r_ng.stderr)

        # 2. Symlink at .err sidecar MUST be refused without touching target
        victim = self.repo / "app.txt"
        before_victim = victim.read_text(encoding="utf-8")
        sym_out = self.tmp / "sym_rev.md"
        (self.tmp / "sym_rev.md.err").symlink_to(victim)
        r_sym = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(sym_out), "--overwrite", "--cli-bin", str(pass_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_sym.returncode, 2, r_sym.stderr)
        self.assertIn("symlink", r_sym.stderr)
        self.assertEqual(victim.read_text(encoding="utf-8"), before_victim)

        # 3. --overwrite clears stale SUCCESS/PASS report BEFORE launching so a failed rerun leaves NO stale report!
        stale_out = self.tmp / "stale.md"
        r_ok = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(stale_out), "--cli-bin", str(pass_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertTrue(stale_out.is_file())
        r_fail = subprocess.run(
            [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(stale_out), "--overwrite", "--cli-bin", str(fail_stub)],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertNotEqual(r_fail.returncode, 0)
        self.assertFalse(stale_out.exists(), "stale PASS report survived failed --overwrite rerun!")
        meta_fail = json.loads((self.tmp / "stale.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_fail["execution_status"], "ERROR")

        # 4. Unreadable dirty file in repo fails closed (if not running as root)
        if os.geteuid() != 0:
            unreadable = self.repo / "unreadable.txt"
            unreadable.write_text("secret\n", encoding="utf-8")
            unreadable.chmod(0o000)
            try:
                r_unr = subprocess.run(
                    [str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "unr.md"), "--cli-bin", str(pass_stub)],
                    env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                self.assertEqual(r_unr.returncode, 2, r_unr.stderr)
                self.assertIn("baseline", r_unr.stderr)
            finally:
                unreadable.chmod(0o600)
                unreadable.unlink()

        # 5. Conflicting duplicate JSON verdict keys MUST yield INCOMPLETE, nonzero exit, and NO published report!
        dup_json_stub = make_stub(
            self.tmp / "dup_json_stub.py",
            'import json; print(json.dumps({"result": \'{"verdict":"BLOCK","verdict":"PASS"}\'}))\n',
        )
        dup_out = self.tmp / "dup_verdict.md"
        r_dup = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--role", "council",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(dup_out),
                "--strict-verdict", "--cli-bin", str(dup_json_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_dup.returncode, 65, r_dup.stderr)
        self.assertFalse(dup_out.exists(), "conflicting duplicate JSON verdict MUST NOT publish .out report!")
        dup_meta = json.loads((self.tmp / "dup_verdict.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(dup_meta["execution_status"], "ERROR")
        self.assertEqual(dup_meta["review_verdict"], "INCOMPLETE")

        # 5b. Claude envelope structured_output with duplicate verdict keys MUST also fail closed (no .out published)!
        dup_struct_stub = make_stub(
            self.tmp / "dup_struct_stub.py",
            'print(\'{"structured_output":{"verdict":"BLOCK","verdict":"PASS"}}\')\n',
        )
        dup_s_out = self.tmp / "dup_struct.md"
        r_ds = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2", "--role", "council",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(dup_s_out),
                "--strict-verdict", "--cli-bin", str(dup_struct_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_ds.returncode, 65, r_ds.stderr)
        self.assertFalse(dup_s_out.exists(), "duplicate JSON verdict inside structured_output MUST NOT publish .out!")
        ds_meta = json.loads((self.tmp / "dup_struct.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(ds_meta["execution_status"], "ERROR")
        self.assertEqual(ds_meta["review_verdict"], "INCOMPLETE")

        # 6. Derived sidecar collision with --prompt, --schema, or --env-file MUST fail rc=2 WITHOUT deleting inputs!
        col_out = self.tmp / "col_result"
        for suffix in (".err", ".meta.json", ".diff"):
            p_col = self.tmp / f"col_result{suffix}"
            p_col.write_text("KEEP_ME_PROMPT\n", encoding="utf-8")
            r_pc = subprocess.run(
                [
                    str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                    "--cwd", str(self.repo), "--prompt", str(p_col), "--out", str(col_out),
                    "--overwrite", "--cli-bin", str(pass_stub),
                ],
                env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.assertEqual(r_pc.returncode, 2, f"prompt collision on {suffix} must exit 2: {r_pc.stderr}")
            self.assertIn("collides with --prompt", r_pc.stderr)
            self.assertEqual(p_col.read_text(encoding="utf-8"), "KEEP_ME_PROMPT\n")
            p_col.unlink()

        s_col = self.tmp / "col_result.err"
        s_col.write_text('{"type":"object"}\n', encoding="utf-8")
        r_sc = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--schema", str(s_col),
                "--out", str(col_out), "--overwrite", "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_sc.returncode, 2, r_sc.stderr)
        self.assertIn("collides with --schema", r_sc.stderr)
        self.assertTrue(s_col.is_file())
        s_col.unlink()

        e_col = self.tmp / "col_result.err"
        e_col.write_text("NO_PROXY=localhost\n", encoding="utf-8")
        r_ec = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--proxy-mode", "env-file",
                "--env-file", str(e_col), "--out", str(col_out), "--overwrite", "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_ec.returncode, 2, r_ec.stderr)
        self.assertIn("collides with --env-file", r_ec.stderr)
        self.assertTrue(e_col.is_file())
        e_col.unlink()

        # 7. --overwrite removes pre-existing stale .diff sidecar even when new invocation omits --diff!
        stale_diff_out = self.tmp / "nodiff.md"
        stale_diff_sidecar = self.tmp / "nodiff.md.diff"
        stale_diff_sidecar.write_text("OLD STALE DIFF\n", encoding="utf-8")
        r_nd = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(stale_diff_out),
                "--overwrite", "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_nd.returncode, 0, r_nd.stderr)
        self.assertFalse(stale_diff_sidecar.exists(), "stale .diff sidecar survived --overwrite rerun without --diff!")

        # 8. --diff across both binary (NUL) AND non-UTF8 Latin-1 text hunks MUST NOT raise UnicodeDecodeError!
        base_sha = subprocess.check_output(["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()
        (self.repo / "blob.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff\xfe\xfd\x80\x81")
        (self.repo / "latin1.txt").write_bytes(b"caf\xe9 = 1\nna\xefve = 2\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "blob.bin", "latin1.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "add binary and latin1 text"], check=True)
        bin_out = self.tmp / "bindiff.md"
        r_bin = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--diff", f"{base_sha}..HEAD",
                "--out", str(bin_out), "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_bin.returncode, 0, r_bin.stderr)
        self.assertTrue(bin_out.is_file())
        diff_sidecar = (self.tmp / "bindiff.md.diff").read_text(encoding="utf-8")
        self.assertIn("latin1.txt", diff_sidecar)
        self.assertIn("\ufffd", diff_sidecar)

    def test_agy_flag_oversized_spill_raw_sidecar_and_epoch_fence(self) -> None:
        # 1. agy passes -p=<payload> (not stdin) and includes read-only tool constraint
        agy_stub = make_stub(
            self.tmp / "agy_stub.py",
            """
import json, os, sys
for secret_var in ("CONDUCTOR_EPOCH", "CONDUCTOR_EPOCH_SCOPE", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CONVERSATION_ID"):
    assert os.environ.get(secret_var) in (None, ""), f"{secret_var} leaked into leaf reviewer!"
p_args = [a for a in sys.argv[1:] if a.startswith("-p=")]
assert len(p_args) == 1, f"expected -p= arg: {sys.argv}"
assert "Use ONLY `read_file`" in p_args[0] or "Read and follow the complete review instructions" in p_args[0], p_args[0][:200]
assert sys.stdin.read() == "", "agy must receive empty stdin"
print(json.dumps({"response": "VERDICT: PASS\\nLooks good."}))
""",
        )
        out_agy = self.tmp / "agy_ok.md"
        r_agy = subprocess.run(
            [
                str(WRAPPER), "--vendor", "agy", "--model", "gemini-4-carbon",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(out_agy),
                "--cli-bin", str(agy_stub),
            ],
            env=self.clean_env(
                ANTIGRAVITY_CSRF_TOKEN="tok-secret",
                ANTIGRAVITY_LS_ADDRESS="127.0.0.1:1",
                ANTIGRAVITY_CONVERSATION_ID="conv-123",
            ),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_agy.returncode, 0, r_agy.stderr)
        self.assertIn("VERDICT: PASS", out_agy.read_text(encoding="utf-8"))

        # 2. Oversized agy prompt (>96 KB) spills to private --add-dir prompt_pack/prompt.md instead of blowing MAX_ARG_STRLEN!
        big_prompt = self.tmp / "big_prompt.md"
        big_prompt.write_text("Review:\n" + ("X" * 100_000) + "\n", encoding="utf-8")
        agy_big_stub = make_stub(
            self.tmp / "agy_big_stub.py",
            """
import json, pathlib, sys
p_args = [a for a in sys.argv[1:] if a.startswith("-p=")]
assert len(p_args) == 1 and len(p_args[0]) < 1000, f"oversized prompt not spilled: len={len(p_args[0])}"
assert "Use ONLY `read_file`" in p_args[0], f"spill stub dropped read-only constraint: {p_args[0]}"
assert "--add-dir" in sys.argv
add_dir = pathlib.Path(sys.argv[sys.argv.index("--add-dir") + 1])
spilled = add_dir / "prompt.md"
assert spilled.is_file() and len(spilled.read_text(encoding="utf-8")) > 100_000
print(json.dumps({"response": "VERDICT: PASS\\nBig prompt ok."}))
""",
        )
        out_big = self.tmp / "agy_big.md"
        r_big = subprocess.run(
            [
                str(WRAPPER), "--vendor", "agy", "--model", "gemini-4-carbon",
                "--cwd", str(self.repo), "--prompt", str(big_prompt), "--out", str(out_big),
                "--cli-bin", str(agy_big_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_big.returncode, 0, r_big.stderr)

        # 3. Malformed verdict writes <out>.raw.md, rejects symlink/collision, and --overwrite clears stale .raw.md!
        bad_v_stub = make_stub(
            self.tmp / "bad_v_stub.py",
            'import json; print(json.dumps({"result": "Missing verdict line completely."}))\n',
        )
        pass_stub = make_stub(
            self.tmp / "pass_v_stub.py",
            'import json; print(json.dumps({"result": "VERDICT: PASS\\nFixed."}))\n',
        )
        raw_out = self.tmp / "raw_case.md"
        raw_sidecar = self.tmp / "raw_case.md.raw.md"
        r_mal = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(raw_out),
                "--cli-bin", str(bad_v_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_mal.returncode, 65)
        self.assertFalse(raw_out.exists())
        self.assertTrue(raw_sidecar.is_file())
        self.assertIn("Missing verdict line completely", raw_sidecar.read_text(encoding="utf-8"))
        mal_meta = json.loads((self.tmp / "raw_case.md.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(mal_meta.get("raw_file"), str(raw_sidecar.resolve()))

        # Rerunning with --overwrite and passing stub MUST clear stale .raw.md!
        r_fix = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(raw_out),
                "--overwrite", "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_fix.returncode, 0, r_fix.stderr)
        self.assertFalse(raw_sidecar.exists(), "stale .raw.md survived passing --overwrite rerun!")

        # Symlink at .raw.md MUST be refused (rc=2)
        sym_out = self.tmp / "sym_raw.md"
        (self.tmp / "sym_raw.md.raw.md").symlink_to(self.repo / "app.txt")
        r_sym = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(sym_out),
                "--overwrite", "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_sym.returncode, 2, r_sym.stderr)
        self.assertIn("symlink", r_sym.stderr)

        # 4. Unconfigured repo without config.json is NOT false-blocked by an unrelated repo's CONDUCTOR_EPOCH,
        #    while a configured repo with a newer coordinator_epoch fails closed with rc=77!
        r_unconf = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "ep_unconf.md"),
                "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(CONDUCTOR_EPOCH="4"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_unconf.returncode, 0, r_unconf.stderr)

        cfg_p = self.repo / ".git" / "conductor" / "config.json"
        cfg_p.parent.mkdir(parents=True, exist_ok=True)
        cfg_p.write_text(json.dumps({"protocol_version": 2, "project_slug": "demo", "coordinator_epoch": 2}) + "\n", encoding="utf-8")
        r_ep = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "ep.md"),
                "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(CONDUCTOR_EPOCH="1"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_ep.returncode, 77, r_ep.stderr)

        # 5. Concurrent review startup: lock creation, flock, and stale-lock pruning are serialized
        #    under config.lock so neither runner can unlink its sibling's active lock before flock!
        gate_file = self.tmp / "conc_release.gate"
        slow_stub = make_stub(
            self.tmp / "claude_slow_concurrent.py",
            f"""
import json, pathlib, time
gate = pathlib.Path({str(gate_file)!r})
deadline = time.monotonic() + 10.0
while time.monotonic() < deadline and not gate.exists():
    time.sleep(0.05)
print(json.dumps({{"type": "result", "result": "VERDICT: PASS\\n\\nConcurrent ok.", "session_id": "s-conc"}}))
""",
        )
        ar_dir = self.repo / ".git" / "conductor" / "active-reviews"
        ar_dir.mkdir(parents=True, exist_ok=True)
        stale_f = ar_dir / "stale-dead.lock"
        stale_f.write_text("pid=999999\n", encoding="utf-8")
        p1 = subprocess.Popen(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "conc1.md"),
                "--cli-bin", str(slow_stub),
            ],
            env=self.clean_env(CONDUCTOR_EPOCH="2"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        p2 = subprocess.Popen(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "conc2.md"),
                "--cli-bin", str(slow_stub),
            ],
            env=self.clean_env(CONDUCTOR_EPOCH="2"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            sys.path.insert(0, str(SKILL_DIR / "scripts"))
            import conductor_lib as cl
            seen_both = False
            dl = time.monotonic() + 8.0
            while time.monotonic() < dl:
                ops = cl.probe_active_operations(self.repo / ".git")
                if len([o for o in ops if o.startswith("ACTIVE_REVIEW_RUNNING:")]) >= 2:
                    seen_both = True
                    break
                time.sleep(0.05)
            self.assertTrue(seen_both, "expected both concurrent reviews to hold visible active-review locks simultaneously")
            self.assertFalse(stale_f.exists(), "stale unlocked lock should have been pruned cleanly under config.lock")
        finally:
            gate_file.write_text("go\n", encoding="utf-8")
            o1, e1 = p1.communicate(timeout=15)
            o2, e2 = p2.communicate(timeout=15)
        self.assertEqual(p1.returncode, 0, o1 + e1)
        self.assertEqual(p2.returncode, 0, o2 + e2)
        self.assertIn("stale CONDUCTOR_EPOCH", r_ep.stderr)
        # Gen-0 unset CONDUCTOR_EPOCH on rotated repo MUST also be fenced (rc=77)
        r_gen0 = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "ep0.md"),
                "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_gen0.returncode, 77, r_gen0.stderr)
        # Unrelated CONDUCTOR_EPOCH_SCOPE passes
        r_other_scope = subprocess.run(
            [
                str(WRAPPER), "--vendor", "claude", "--model", "claude-fable-5-2",
                "--cwd", str(self.repo), "--prompt", str(self.prompt), "--out", str(self.tmp / "ep_other.md"),
                "--cli-bin", str(pass_stub),
            ],
            env=self.clean_env(CONDUCTOR_EPOCH="1", CONDUCTOR_EPOCH_SCOPE="0000000000000000"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(r_other_scope.returncode, 0, r_other_scope.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
