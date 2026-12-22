#!/usr/bin/env python3
"""Supervised, zero-polling, recursion-guarded read-only review/council runner (v2).

Runs claude / codex / agy as direct isolated process groups (no tmux required),
enforces strict single-vendor CLI/model family pairing, read-only sandboxes (including
on resume), process-group timeout reaping independent of leader exit, explicit proxy
hygiene with strict allowlist & credential rejection, content-hashed git read-only
tripwire, isolated private diff packs, strict first-line role-aware verdict parsing,
and same-filesystem atomic report-before-metadata publication.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import conductor_lib as cl  # noqa: E402

PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
)
SUBSCRIPTION_KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
LOOPBACK_NO_PROXY = ("localhost", "127.0.0.1", "::1")

# Positive vendor model-family allowlists (extensible across version suffixes,
# while rejecting empty, unknown, or cross-vendor identifiers).
_POSITIVE_VENDOR_MODEL_RE: dict[str, re.Pattern[str]] = {
    "claude": re.compile(
        r"^(?:claude(?:[-_.0-9a-z]*)?|(?:opus|sonnet|haiku|fable)(?:[-_.0-9a-z]*)?)$",
        re.IGNORECASE,
    ),
    "codex": re.compile(
        r"^(?:gpt[-_.0-9a-z]*|o[134](?:[-_.0-9a-z]*)?|codex(?:[-_.0-9a-z]*)?|astra(?:[-_.0-9a-z]*)?)$",
        re.IGNORECASE,
    ),
    "agy": re.compile(
        r"^(?:gemini[-_.0-9a-z]*|(?:neon|carbon)(?:[-_.0-9a-z]*)?)$",
        re.IGNORECASE,
    ),
}

_REVIEWER_VERDICTS = frozenset(("PASS", "PASS_WITH_MINOR", "BLOCK", "INCOMPLETE"))
_COUNCIL_VERDICTS = frozenset(("APPROVE", "APPROVE_WITH_CONDITIONS", "PASS", "PASS_WITH_MINOR", "BLOCK", "INCOMPLETE"))
_COUNCIL_OPTION_RE = re.compile(r"^OPTION_[A-Z0-9]+(?:_[A-Z0-9]+)*$")
_VERDICT_LINE_RE = re.compile(
    r"^\s*(?:\*\*)?VERDICT(?:\*\*)?\s*[:：]\s*([A-Za-z][A-Za-z0-9_-]*)(?:\*\*)?\s*$",
    re.IGNORECASE,
)
_ANY_VERDICT_DECL_RE = re.compile(
    r"^\s*(?:\*\*)?VERDICT(?:\*\*)?\s*[:：]",
    re.IGNORECASE,
)


def validate_vendor_model_pairing(vendor: str, model: str, flag_name: str = "--model") -> None:
    """Require positive membership in the selected vendor's recognized model family."""
    m = (model or "").strip()
    if not m:
        raise ValueError(f"{flag_name} must be a non-empty {vendor} model identifier")
    pat = _POSITIVE_VENDOR_MODEL_RE.get(vendor)
    if pat is None:
        raise ValueError(f"unsupported vendor: {vendor}")
    if not pat.match(m):
        raise ValueError(
            f"vendor/model mismatch on {flag_name}: --vendor {vendor} requires a recognized {vendor} model family, got {model!r} "
            "(single-vendor CLI invariant)"
        )


def check_recursion_depth() -> None:
    """Fail-closed depth guard: only unset, empty, or literal '0' may dispatch."""
    raw = os.environ.get("ORCHESTRATOR_DEPTH", "")
    if raw not in ("", "0"):
        sys.stderr.write(
            f"BLOCKED: ORCHESTRATOR_DEPTH={raw!r} (only empty or '0' allowed). "
            "Dispatched workers/reviewers may not spawn cross-vendor lanes.\n"
        )
        sys.exit(77)


def merge_no_proxy(env: dict[str, str]) -> None:
    existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
    items = [x.strip() for x in existing.split(",") if x.strip()]
    for host in LOOPBACK_NO_PROXY:
        if host not in items:
            items.append(host)
    merged = ",".join(items)
    env["NO_PROXY"] = merged
    env["no_proxy"] = merged


def load_env_file(path: Path) -> dict[str, str]:
    """Load ONLY approved network/CA keys from host.env and reject embedded proxy credentials."""
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[len("export "):].strip()
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        if k not in cl.APPROVED_PROXY_ENV_SET:
            raise ValueError(f"disallowed variable {k!r} in env file {path} (only approved network/CA keys allowed)")
        try:
            parts = shlex.split(v)
            val = parts[0] if parts else ""
        except ValueError:
            val = v.strip().strip("'\"")
        if k in cl.PROXY_URL_KEYS and cl.has_embedded_url_credentials(val):
            raise ValueError(f"proxy variable {k} in {path} contains embedded credentials; refusing to load")
        loaded[k] = val
    return loaded


def resolve_coordinator_identity(workdir: Path, explicit: str) -> str:
    if explicit:
        return cl.sanitize_single_line(explicit)
    env_val = os.environ.get("CONDUCTOR_COORDINATOR", "").strip()
    if env_val:
        return cl.sanitize_single_line(env_val)
    common = cl.resolve_git_common_dir(workdir)
    if common is not None:
        cfg_p = common / "conductor" / "config.json"
        if cfg_p.is_file():
            try:
                cfg = cl.load_config(cfg_p, strict=False)
                if cfg.get("coordinator_session"):
                    return str(cfg["coordinator_session"])
            except ValueError:
                pass
    return "conductor"


def build_env(args: argparse.Namespace, run_id: str, coordinator: str) -> dict[str, str]:
    env = dict(os.environ)
    state_home = Path(env.get("CONDUCTOR_STATE_HOME", str(Path.home() / ".agents/state/conductor")))
    host_env_path = state_home / "host.env"

    if args.proxy_mode == "direct":
        for var in PROXY_VARS:
            env.pop(var, None)
    elif args.proxy_mode == "env-file":
        if not args.env_file:
            raise ValueError("--proxy-mode env-file requires --env-file")
        ef = Path(args.env_file).expanduser().resolve()
        if not ef.is_file():
            raise ValueError(f"--env-file not found: {ef}")
        for var in PROXY_VARS:
            env.pop(var, None)
        env.update(load_env_file(ef))
    elif args.proxy_mode == "auto":
        if host_env_path.is_file():
            for var in PROXY_VARS:
                env.pop(var, None)
            env.update(load_env_file(host_env_path))

    if args.subscription_only:
        for var in SUBSCRIPTION_KEY_VARS:
            env.pop(var, None)

    merge_no_proxy(env)
    for coord_var in (
        "CONDUCTOR_EPOCH",
        "CONDUCTOR_EPOCH_SCOPE",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        env.pop(coord_var, None)
    env["ORCHESTRATOR_DEPTH"] = "1"
    env["ORCHESTRATOR_PARENT"] = args.parent or env.get("ORCHESTRATOR_PARENT", "") or f"pid-{os.getppid()}"
    env["CONDUCTOR_RUN_ID"] = run_id
    env["CONDUCTOR_ROLE"] = args.role
    env["CONDUCTOR_COORDINATOR"] = coordinator
    return env


def _fingerprint_path(p: Path) -> str:
    """Content-hash a dirty/untracked path; fail closed on unreadable files instead of reusable error strings."""
    try:
        st = p.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise RuntimeError(f"cannot stat {p}: {exc}") from exc

    try:
        if p.is_symlink():
            return f"symlink:{os.readlink(p)}"
        if p.is_file():
            h = hashlib.sha256()
            with p.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
            return f"file:{st.st_mode}:{st.st_size}:{h.hexdigest()}"
        if p.is_dir():
            return "dir"
        return f"special:{st.st_mode}"
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise RuntimeError(f"cannot read {p} for git snapshot: {exc}") from exc


def git_snapshot(workdir: Path) -> tuple[bool, str]:
    """Capture (is_git_repo, content-hashed state). Fails closed on git discovery or file-hashing errors."""
    git_env = dict(os.environ)
    git_env["LC_ALL"] = "C"
    try:
        top = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--is-inside-work-tree"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=git_env,
        )
    except OSError as exc:
        raise RuntimeError(f"git discovery failed to execute: {exc}") from exc
    if top.returncode == 0:
        if top.stdout.strip() != "true":
            return False, ""
    elif top.returncode == 128 and "not a git repository" in (top.stderr or "").lower():
        return False, ""
    else:
        raise RuntimeError(
            f"git discovery failed (rc={top.returncode}): {(top.stderr or top.stdout).strip()}"
        )
    root_res = subprocess.run(
        ["git", "-C", str(workdir), "rev-parse", "--show-toplevel"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=git_env,
    )
    if root_res.returncode != 0 or not root_res.stdout.strip():
        raise RuntimeError(f"git rev-parse --show-toplevel failed: {root_res.stderr.strip()}")
    repo_root = Path(root_res.stdout.strip()).resolve()

    head = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "rev-parse", "--verify", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=git_env,
    )
    if head.returncode != 0:
        raise RuntimeError(f"git rev-parse HEAD failed: {head.stderr.strip()}")

    # Read full-repo index strictly read-only from repo_root without taking .git/index.lock
    # or writing tree objects, so concurrent council reviewers never collide on index.lock
    # and subdirectory --cwd runs still cover staged mutations anywhere in the repository.
    index_ls = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "ls-files", "--stage", "-z"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=git_env,
    )
    if index_ls.returncode != 0:
        raise RuntimeError(f"git ls-files --stage failed: {index_ls.stderr.decode('utf-8', errors='replace').strip()}")
    index_digest = hashlib.sha256(index_ls.stdout).hexdigest()

    st = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(repo_root),
            "-c",
            "core.quotePath=false",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=git_env,
    )
    if st.returncode != 0:
        raise RuntimeError(f"git status failed: {st.stderr.decode('utf-8', errors='replace').strip()}")

    entries: list[str] = []
    tokens = st.stdout.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        code = tok[:2].decode("utf-8", errors="replace")
        rel = tok[3:].decode("utf-8", errors="surrogateescape")
        # For rename/copy entries in -z mode, the next NUL token is the original path.
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            if i < len(tokens):
                i += 1
        fp = _fingerprint_path(repo_root / rel)
        entries.append(f"{code}|{rel}|{fp}")

    entries.sort()
    snap = f"HEAD={head.stdout.strip()}\nINDEX={index_digest}\n" + "\n".join(entries)
    return True, snap


def build_prompt_payload(
    args: argparse.Namespace,
    prompt_path: Path,
    diff_file: Path | None,
    coordinator: str,
) -> str:
    body = prompt_path.read_text(encoding="utf-8")
    if not body.strip():
        raise ValueError(f"prompt file is empty: {prompt_path}")

    header_lines = [
        f"[CONDUCTOR-LEAF depth=1 role={args.role} proto=2 coordinator={coordinator}]",
        "Rules: You are a leaf read-only reviewer. Never invoke `conductor`, never spawn claude/codex/agy/sub-orchestrators, never modify repository files.",
        "Emit your complete, self-contained report in your FINAL message (headless capture reads only the final result).",
    ]
    if args.role == "reviewer":
        header_lines.append(
            "Mandatory Architecture Veto (BLOCK-eligible): Explicitly verify (1) this change advances/closes the target architecture rather than layering local case-by-case patches onto an overloaded seam, and (2) during active development without external compatibility contracts, it does not add or expand unnecessary dual-track/legacy fallback glue instead of migrating cleanly and deleting superseded code."
        )
    if args.vendor == "agy":
        header_lines.append(
            "Tool constraint: Shell/command execution (`run_command`) is disabled in read-only headless mode and calling it aborts the turn with empty output. Use ONLY `read_file` to inspect files; NEVER call `run_command`, `write_file`, or `edit_file`."
        )
    if diff_file is not None:
        header_lines.append(f"Pre-generated git diff context pack is available at: {diff_file}")
    return "\n".join(header_lines) + "\n\n" + body


def build_vendor_cmd(
    args: argparse.Namespace,
    cli_bin: str,
    codex_out: Path,
    schema_path: Path | None,
    is_git_repo: bool,
    extra_read_dirs: list[Path],
    payload: str = "",
) -> list[str]:
    if args.vendor == "claude":
        cmd = [
            cli_bin,
            "-p",
            "--model", args.model,
            "--effort", args.effort,
            "--restricted",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--tools", "Read,Grep,Glob",
            "--disallowedTools", "mcp__*",
            "--permission-mode", "dontAsk",
            "--allowedTools", "Read,Grep,Glob",
            "--exclude-dynamic-system-prompt-sections",
            "--output-format", "json",
        ]
        if not args.keep_session:
            cmd.append("--no-session-persistence")
        if args.resume:
            cmd.extend(["--resume", args.resume])
        if args.max_turns:
            cmd.extend(["--max-turns", str(args.max_turns)])
        if args.fallback_model:
            cmd.extend(["--fallback-model", args.fallback_model])
        if schema_path is not None:
            cmd.extend(["--json-schema", schema_path.read_text(encoding="utf-8")])
        for d in extra_read_dirs:
            cmd.extend(["--add-dir", str(d)])
        return cmd

    if args.vendor == "codex":
        if args.fallback_model:
            raise ValueError("--fallback-model is not supported for --vendor codex")
        if args.resume:
            # Enforce read-only sandbox & single-agent isolation explicitly on resumed sessions too!
            cmd = [
                cli_bin,
                "-s", "read-only",
                "-a", "never",
                "exec", "resume", args.resume,
                "-m", args.model,
                "-c", f"model_reasoning_effort={args.effort}",
                "-c", 'sandbox_mode="read-only"',
                "--disable", "multi_agent",
                "--json",
                "-o", str(codex_out),
            ]
            if not is_git_repo:
                if not args.allow_non_git:
                    raise ValueError(
                        "--cwd is not inside a git repository; pass --allow-non-git to run codex outside git."
                    )
                cmd.append("--skip-git-repo-check")
            if schema_path is not None:
                cmd.extend(["--output-schema", str(schema_path)])
            cmd.append("-")
            return cmd
        cmd = [
            cli_bin,
            "-a", "never",
            "exec",
            "-m", args.model,
            "-c", f"model_reasoning_effort={args.effort}",
            "-s", "read-only",
            "--disable", "multi_agent",
            "--json",
            "-o", str(codex_out),
        ]
        if not args.keep_session:
            cmd.append("--ephemeral")
        if not is_git_repo:
            if not args.allow_non_git:
                raise ValueError(
                    "--cwd is not inside a git repository; pass --allow-non-git to run codex outside git."
                )
            cmd.append("--skip-git-repo-check")
        if schema_path is not None:
            cmd.extend(["--output-schema", str(schema_path)])
        cmd.append("-")
        return cmd

    if args.vendor == "agy":
        if args.fallback_model:
            raise ValueError("--fallback-model is not supported for --vendor agy")
        deny_settings = json.dumps(
            {
                "permissions": {
                    "deny": [
                        "write_file(*)",
                        "edit_file(*)",
                        "run_command(*)",
                        "mcp(*)",
                    ]
                }
            },
            separators=(",", ":"),
        )
        cmd = [
            cli_bin,
            "--model", args.model,
            "--effort", args.effort,
            "--mode", "plan",
            "--disable-slash-commands",
            "--print-timeout", f"{args.timeout}s",
            "--output-format", "json",
            "--settings", deny_settings,
        ]
        if args.resume:
            cmd.extend(["--conversation", args.resume])
        if schema_path is not None:
            cmd.extend(["--json-schema", str(schema_path)])
        for d in extra_read_dirs:
            cmd.extend(["--add-dir", str(d)])
        # agy requires a prompt argument attached to -p (not stdin).
        cmd.append(f"-p={payload}")
        return cmd

    raise ValueError(f"unsupported vendor: {args.vendor}")


def parse_vendor_output(
    vendor: str,
    stdout_text: str,
    codex_out: Path,
) -> tuple[str, dict[str, Any], str | None]:
    """Return (final_text, metadata_dict, error_reason_or_none)."""
    meta: dict[str, Any] = {}

    if vendor == "claude":
        raw = stdout_text.strip()
        if not raw:
            return "", meta, "empty_stdout"
        try:
            obj = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
        except json.JSONDecodeError:
            return raw, meta, None
        except ValueError as exc:
            return "", meta, f"duplicate_json_key:{exc}"
        if isinstance(obj, dict):
            meta["session_id"] = obj.get("session_id")
            meta["subtype"] = obj.get("subtype")
            meta["is_error"] = bool(obj.get("is_error"))
            if "usage" in obj:
                meta["usage"] = obj["usage"]
            if obj.get("is_error"):
                return "", meta, f"claude_error:{obj.get('subtype') or obj.get('result') or 'unknown'}"
            structured = obj.get("structured_output")
            result_text = obj.get("result")
            if structured is not None and not result_text:
                return json.dumps(structured, ensure_ascii=False, indent=2), meta, None
            if not isinstance(result_text, str) or not result_text.strip():
                return "", meta, f"empty_result:{obj.get('subtype') or 'none'}"
            return result_text, meta, None
        return raw, meta, None

    if vendor == "codex":
        for line in stdout_text.splitlines():
            s = line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "thread.started" and ev.get("thread_id"):
                meta["session_id"] = ev["thread_id"]
            elif ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
                meta["usage"] = ev["usage"]
            elif ev.get("type") == "error":
                meta["event_error"] = ev.get("message") or str(ev)
        if not codex_out.is_file():
            return "", meta, "missing_output_file"
        text = codex_out.read_text(encoding="utf-8")
        if not text.strip():
            return "", meta, "empty_output_file"
        return text, meta, None

    if vendor == "agy":
        raw = stdout_text.strip()
        if not raw:
            return "", meta, "empty_stdout"
        try:
            obj = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
        except json.JSONDecodeError:
            return raw, meta, None
        except ValueError as exc:
            return "", meta, f"duplicate_json_key:{exc}"
        if isinstance(obj, dict):
            meta["session_id"] = obj.get("conversation_id") or obj.get("session_id")
            meta["status"] = obj.get("status")
            if "usage" in obj:
                meta["usage"] = obj["usage"]
            if obj.get("status") and str(obj.get("status")).upper() not in ("SUCCESS", "OK", "COMPLETED"):
                return "", meta, f"agy_status:{obj.get('status')}"
            res = obj.get("result") or obj.get("response") or obj.get("text")
            if not isinstance(res, str) or not res.strip():
                return "", meta, "empty_result"
            return res, meta, None
        return raw, meta, None

    return "", meta, f"unknown_vendor:{vendor}"


def _normalize_verdict_token(raw: str, role: str) -> str | None:
    stripped = raw.strip()
    if not stripped or re.search(r"\s", stripped):
        return None
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", stripped):
        return None
    tok = stripped.upper().replace("-", "_")
    if role == "council":
        if tok in _COUNCIL_VERDICTS or _COUNCIL_OPTION_RE.match(tok):
            return tok
        return None
    if tok in _REVIEWER_VERDICTS:
        return tok
    return None


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    seen_verdict = False
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate JSON key: {k!r}")
        if k.lower() == "verdict":
            if seen_verdict:
                raise ValueError(f"duplicate case-insensitive verdict key: {k!r}")
            seen_verdict = True
        obj[k] = v
    return obj


def extract_verdict(text: str, role: str = "reviewer") -> str:
    """Strictly parse standalone verdict from JSON `verdict` field or exact FIRST non-empty line only."""
    s = text.strip()
    if not s:
        return "INCOMPLETE"
    if s.startswith("{"):
        try:
            obj = json.loads(s, object_pairs_hook=_reject_duplicate_json_keys)
        except ValueError:
            return "INCOMPLETE"
        if isinstance(obj, dict):
            verdict_keys = [k for k in obj.keys() if k.lower() == "verdict"]
            if len(verdict_keys) == 1 and isinstance(obj[verdict_keys[0]], str):
                norm = _normalize_verdict_token(obj[verdict_keys[0]], role)
                return norm if norm is not None else "INCOMPLETE"
            return "INCOMPLETE"

    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if not lines:
        return "INCOMPLETE"
    first = lines[0]
    m = _VERDICT_LINE_RE.match(first)
    if not m:
        return "INCOMPLETE"
    first_verdict = _normalize_verdict_token(m.group(1), role)
    if first_verdict is None:
        return "INCOMPLETE"

    # Reject reports containing ANY subsequent malformed or conflicting top-level VERDICT declaration.
    for ln in lines[1:]:
        if _ANY_VERDICT_DECL_RE.match(ln):
            m2 = _VERDICT_LINE_RE.match(ln)
            if not m2:
                return "INCOMPLETE"
            other = _normalize_verdict_token(m2.group(1), role)
            if other is None or other != first_verdict:
                return "INCOMPLETE"
    return first_verdict


def _is_passing_verdict(verdict: str, role: str) -> bool:
    if verdict in ("PASS", "PASS_WITH_MINOR"):
        return True
    if role == "council" and (verdict in ("APPROVE", "APPROVE_WITH_CONDITIONS") or _COUNCIL_OPTION_RE.match(verdict)):
        return True
    return False


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_process_group(pgid: int | None, proc: subprocess.Popen[bytes] | None = None) -> None:
    """Terminate and reap the entire process group reliably on macOS & Linux without zombie EPERM crashes."""
    if pgid is None:
        return
    if proc is not None:
        proc.poll()
    if not _pgid_alive(pgid):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        if proc is not None:
            proc.poll()
        return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc is not None:
            proc.poll()
        if not _pgid_alive(pgid):
            break
        time.sleep(0.05)
    if _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if proc is not None:
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass


def atomic_write_bytes(dest: Path, content: bytes) -> None:
    """Atomically publish bytes on the SAME filesystem as dest without following symlinks."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, stage_name = tempfile.mkstemp(prefix=f".conductor-{dest.name}-", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        os.replace(stage_name, dest)
    except Exception:
        try:
            os.unlink(stage_name)
        except OSError:
            pass
        raise


def atomic_write_text(dest: Path, content: str) -> None:
    """Atomically publish text on the SAME filesystem as dest without following symlinks."""
    atomic_write_bytes(dest, content.encode("utf-8"))


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Supervised read-only review/council runner for conductor.")
    p.add_argument("--vendor", required=True, choices=("claude", "codex", "agy"))
    p.add_argument("--model", required=True)
    p.add_argument("--prompt", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--cwd", default=".")
    p.add_argument("--effort", default="high")
    p.add_argument("--tag", default="review")
    p.add_argument("--role", default="reviewer")
    p.add_argument("--coordinator", default="")
    p.add_argument("--parent", default="")
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--max-turns", type=int, default=0)
    p.add_argument("--fallback-model", default="")
    p.add_argument("--schema", default="")
    p.add_argument("--diff", default="", help="Optional git diff range (e.g. BASE..SRC) written to isolated diff pack & published to <out>.diff")
    p.add_argument("--add-dir", action="append", default=[], help="Extra read-only directory accessible to claude/agy reviewers (repeatable)")
    p.add_argument("--keep-session", action="store_true")
    p.add_argument("--resume", default="")
    p.add_argument("--proxy-mode", choices=("auto", "inherit", "direct", "env-file"), default="auto")
    p.add_argument("--env-file", default="")
    p.add_argument("--subscription-only", action="store_true")
    p.add_argument("--allow-non-git", action="store_true")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--strict-verdict", action="store_true")
    p.add_argument("--cli-bin", default="", help="Override vendor CLI binary path (for testing)")
    return p.parse_args()


def main() -> int:
    check_recursion_depth()
    args = parse_args()

    if args.timeout <= 0:
        sys.stderr.write("ERROR: --timeout must be > 0\n")
        return 2

    try:
        validate_vendor_model_pairing(args.vendor, args.model, "--model")
        if args.fallback_model:
            validate_vendor_model_pairing(args.vendor, args.fallback_model, "--fallback-model")
    except ValueError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2

    caller_cwd = Path.cwd().resolve()
    workdir = Path(args.cwd).expanduser()
    workdir = (caller_cwd / workdir).resolve() if not workdir.is_absolute() else workdir.resolve()
    if not workdir.is_dir():
        sys.stderr.write(f"ERROR: --cwd is not an existing directory: {workdir}\n")
        return 2

    common_dir_for_epoch = cl.resolve_git_common_dir(workdir)
    if common_dir_for_epoch is not None:
        ok_ep, err_ep = cl.check_epoch_fence(common_dir_for_epoch / "conductor" / "config.json")
        if not ok_ep:
            sys.stderr.write(err_ep + "\n")
            return 77

    prompt_path = Path(args.prompt).expanduser()
    prompt_path = (caller_cwd / prompt_path).resolve() if not prompt_path.is_absolute() else prompt_path.resolve()
    if not prompt_path.is_file():
        sys.stderr.write(f"ERROR: --prompt file not found: {prompt_path}\n")
        return 2

    schema_path: Path | None = None
    if args.schema:
        sp = Path(args.schema).expanduser()
        schema_path = (caller_cwd / sp).resolve() if not sp.is_absolute() else sp.resolve()
        if not schema_path.is_file():
            sys.stderr.write(f"ERROR: --schema file not found: {schema_path}\n")
            return 2

    out_path_raw = Path(args.out).expanduser()
    out_path_abs = (caller_cwd / out_path_raw) if not out_path_raw.is_absolute() else out_path_raw
    out_path = out_path_abs.parent.resolve() / out_path_abs.name

    err_path = Path(f"{out_path}.err")
    meta_path = Path(f"{out_path}.meta.json")
    diff_out_path = Path(f"{out_path}.diff")
    raw_path = Path(f"{out_path}.raw.md")
    # Track ALL derived artifacts unconditionally (including .diff & .raw.md) so input collisions & stale sidecars never slip through.
    artifact_paths = [out_path, meta_path, err_path, diff_out_path, raw_path]
    input_paths: list[tuple[str, Path]] = [("--prompt", prompt_path)]
    if schema_path is not None:
        input_paths.append(("--schema", schema_path))
    if args.env_file:
        ep = Path(args.env_file).expanduser()
        env_file_path = (caller_cwd / ep).resolve() if not ep.is_absolute() else ep.resolve()
        input_paths.append(("--env-file", env_file_path))

    for ap in artifact_paths:
        if ap.is_symlink():
            sys.stderr.write(f"ERROR: refusing to write artifact over symlink: {ap}\n")
            return 2
        for flag_name, ip in input_paths:
            same = (ap == ip) or (ap.resolve() == ip)
            if not same and ap.exists() and ip.exists():
                try:
                    same = os.path.samefile(ap, ip)
                except OSError:
                    same = False
            if same:
                sys.stderr.write(f"ERROR: artifact path {ap} collides with {flag_name} input {ip}\n")
                return 2
        if ap.exists() and not args.overwrite:
            sys.stderr.write(f"ERROR: artifact already exists (pass --overwrite to replace): {ap}\n")
            return 2

    cli_bin = args.cli_bin or os.environ.get("CONDUCTOR_CLI_BIN") or shutil.which(args.vendor)
    if not cli_bin:
        sys.stderr.write(f"ERROR: vendor CLI not found on PATH: {args.vendor}\n")
        return 127

    os.umask(0o077)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    run_id = f"{re.sub(r'[^A-Za-z0-9_-]', '_', args.tag)}-{args.vendor}-{uuid.uuid4().hex[:8]}"
    coordinator = resolve_coordinator_identity(workdir, args.coordinator)

    try:
        is_git_repo, before_snap = git_snapshot(workdir)
    except RuntimeError as exc:
        sys.stderr.write(f"ERROR: failed to capture git read-only baseline: {exc}\n")
        return 2
    if not is_git_repo and not args.allow_non_git:
        sys.stderr.write(
            f"ERROR: --cwd {workdir} is not inside a git repository; pass --allow-non-git explicitly to waive the git read-only tripwire\n"
        )
        return 2

    tmpdir = Path(tempfile.mkdtemp(prefix=f"conductor-{run_id}-"))
    os.chmod(tmpdir, 0o700)
    codex_out = tmpdir / "codex_last.txt"
    active_lock_path: Path | None = None
    active_lock_fh: Any = None
    proc: subprocess.Popen[bytes] | None = None
    pgid: int | None = None
    canceled_sig: list[int] = []
    in_spawn = False

    def handle_sig(signum: int, _frame: Any) -> None:
        canceled_sig.append(signum)
        if not in_spawn:
            kill_process_group(pgid, proc)

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGHUP, handle_sig)

    try:
        if common_dir_for_epoch is not None:
            ar_dir = common_dir_for_epoch / "conductor" / "active-reviews"
            ar_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(ar_dir, 0o700)
            except OSError:
                pass
            cfg_for_epoch = common_dir_for_epoch / "conductor" / "config.json"
            # Serialize epoch validation, lock-file creation + flock acquisition, AND stale-lock
            # pruning inside config.lock so:
            # 1) concurrent runners can NEVER unlink a sibling's newly created lock before flock;
            # 2) rotate-coordinator (which probes active-reviews/*.lock with LOCK_EX|LOCK_NB inside
            #    config.lock) can NEVER race past review admission or deadlock.
            with cl.with_config_lock(cfg_for_epoch):
                ok_ep2, err_ep2 = cl.check_epoch_fence(cfg_for_epoch)
                if not ok_ep2:
                    sys.stderr.write(err_ep2 + "\n")
                    return 77
                active_lock_path = ar_dir / f"{run_id}.lock"
                fd_ar = os.open(str(active_lock_path), os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
                active_lock_fh = os.fdopen(fd_ar, "r+", encoding="utf-8")
                fcntl.flock(active_lock_fh.fileno(), fcntl.LOCK_EX)
                active_lock_fh.write(f"pid={os.getpid()} vendor={args.vendor} role={args.role} out={out_path}\n")
                active_lock_fh.flush()
                for stale_lock in ar_dir.glob("*.lock"):
                    if stale_lock == active_lock_path:
                        continue
                    try:
                        with open(stale_lock, "r+", encoding="utf-8") as sf:
                            try:
                                fcntl.flock(sf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                continue
                            try:
                                stale_lock.unlink(missing_ok=True)
                            finally:
                                fcntl.flock(sf.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        extra_read_dirs: list[Path] = []
        for raw_dir in args.add_dir:
            ad = Path(raw_dir).expanduser()
            ad = (caller_cwd / ad).resolve() if not ad.is_absolute() else ad.resolve()
            if not ad.is_dir():
                sys.stderr.write(f"ERROR: --add-dir is not an existing directory: {ad}\n")
                return 2
            if ad not in extra_read_dirs:
                extra_read_dirs.append(ad)

        diff_content: str | None = None
        diff_file_for_agent: Path | None = None
        if args.diff:
            if not is_git_repo:
                sys.stderr.write("ERROR: --diff requires --cwd to be inside a git repository\n")
                return 2
            stat_res = subprocess.run(
                ["git", "-C", str(workdir), "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--stat", args.diff],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            diff_res = subprocess.run(
                ["git", "-C", str(workdir), "diff", "--no-ext-diff", "--no-textconv", "--no-color", args.diff],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            if stat_res.returncode != 0 or diff_res.returncode != 0:
                sys.stderr.write(f"ERROR: git diff {args.diff} failed: {diff_res.stderr}\n")
                return 2
            diff_content = f"# git diff --stat {args.diff}\n{stat_res.stdout}\n# git diff {args.diff}\n{diff_res.stdout}"
            # Private dedicated directory exposed to restricted reviewer (never exposes /tmp or sibling files!).
            diff_dir = tmpdir / "diff_pack"
            diff_dir.mkdir(mode=0o700)
            diff_file_for_agent = diff_dir / "review.diff"
            diff_file_for_agent.write_text(diff_content, encoding="utf-8")
            extra_read_dirs.append(diff_dir)

        try:
            payload = build_prompt_payload(args, prompt_path, diff_file_for_agent, coordinator)
            agy_payload = payload
            if args.vendor == "agy" and len(payload.encode("utf-8")) > 96_000:
                # Guard against Linux MAX_ARG_STRLEN (128 KiB per argv element) on oversized agy prompts.
                prompt_dir = tmpdir / "prompt_pack"
                prompt_dir.mkdir(mode=0o700, exist_ok=True)
                prompt_spill = prompt_dir / "prompt.md"
                prompt_spill.write_text(payload, encoding="utf-8")
                extra_read_dirs.append(prompt_dir)
                agy_payload = (
                    "Tool constraint: Use ONLY `read_file` (NEVER `run_command`, `write_file`, or `edit_file`). "
                    f"Read and follow the complete review instructions in {prompt_spill}"
                )
            env = build_env(args, run_id, coordinator)
            cmd = build_vendor_cmd(args, cli_bin, codex_out, schema_path, is_git_repo, extra_read_dirs, agy_payload)
        except ValueError as exc:
            sys.stderr.write(f"ERROR: {exc}\n")
            return 2

        # With --overwrite, remove stale artifacts BEFORE launching so a failed/canceled rerun
        # never leaves an older SUCCESS/PASS report on disk (and refresh baseline if inside repo).
        if args.overwrite:
            removed_any = False
            for ap in artifact_paths:
                if ap.exists() and not ap.is_symlink():
                    try:
                        ap.unlink()
                        removed_any = True
                    except OSError as exc:
                        sys.stderr.write(f"ERROR: failed to clear stale artifact {ap}: {exc}\n")
                        return 2
            if removed_any and is_git_repo:
                try:
                    _, before_snap = git_snapshot(workdir)
                except RuntimeError as exc:
                    sys.stderr.write(f"ERROR: failed to refresh git baseline after --overwrite cleanup: {exc}\n")
                    return 2

        t0 = time.monotonic()
        execution_status = "ERROR"
        rc = 1
        stdout_bytes = b""
        stderr_bytes = b""
        err_reason: str | None = None

        in_spawn = True
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(workdir),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            pgid = proc.pid
        finally:
            in_spawn = False
        try:
            if canceled_sig:
                kill_process_group(pgid, proc)
                rc = 128 + canceled_sig[0]
                execution_status = "CANCELED"
                err_reason = f"signal_{canceled_sig[0]}"
            else:
                stdin_data = b"" if args.vendor == "agy" else payload.encode("utf-8")
                stdout_bytes, stderr_bytes = proc.communicate(input=stdin_data, timeout=args.timeout)
                rc = proc.returncode if proc.returncode is not None else 1
                if canceled_sig:
                    execution_status = "CANCELED"
                    rc = 128 + canceled_sig[0]
                    err_reason = f"signal_{canceled_sig[0]}"
                else:
                    execution_status = "SUCCESS" if rc == 0 else "ERROR"
        except subprocess.TimeoutExpired:
            kill_process_group(pgid, proc)
            try:
                stdout_bytes, stderr_bytes = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                stdout_bytes, stderr_bytes = b"", b""
            rc = 124
            execution_status = "TIMEOUT"
            err_reason = f"timeout_after_{args.timeout}s"
        finally:
            # Always reap any surviving background descendants even if leader exited cleanly.
            kill_process_group(pgid, proc)

        # Capture AFTER-snapshot BEFORE writing any runner-owned files (.diff/.err/.md/.meta.json)
        # so runner artifacts in --out dir NEVER cause false READONLY_VIOLATION!
        if is_git_repo:
            try:
                _, after_snap = git_snapshot(workdir)
                if after_snap != before_snap:
                    execution_status = "READONLY_VIOLATION"
                    err_reason = "git_tree_mutated_during_readonly_review"
                    rc = 78
            except RuntimeError as exc:
                execution_status = "ERROR"
                err_reason = f"post_snapshot_failed:{exc}"
                rc = 65

        if diff_content is not None and diff_out_path is not None:
            atomic_write_text(diff_out_path, diff_content)

        atomic_write_bytes(err_path, stderr_bytes)

        final_text = ""
        vendor_meta: dict[str, Any] = {}
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        if execution_status == "SUCCESS" or stdout_text.strip() or (codex_out and codex_out.exists()):
            parsed_text, parsed_meta, parse_err = parse_vendor_output(args.vendor, stdout_text, codex_out)
            vendor_meta = parsed_meta
            if execution_status == "SUCCESS":
                final_text = parsed_text
                if parse_err:
                    execution_status = "ERROR"
                    err_reason = parse_err
                    rc = 65
            elif not err_reason:
                err_reason = parse_err or (parsed_text[:200] if parsed_text else None)
        if execution_status != "SUCCESS" and not stderr_bytes and stdout_bytes:
            atomic_write_bytes(err_path, stdout_bytes)

        verdict = extract_verdict(final_text, role=args.role) if execution_status == "SUCCESS" else "INCOMPLETE"
        wrote_raw = False
        if execution_status == "SUCCESS" and args.role in ("reviewer", "council") and verdict == "INCOMPLETE":
            # Malformed/missing/conflicting verdict must NEVER report execution_status=SUCCESS or pass council quorum.
            execution_status = "ERROR"
            err_reason = "malformed_or_missing_verdict"
            rc = 65
            if final_text:
                atomic_write_text(raw_path, final_text if final_text.endswith("\n") else (final_text + "\n"))
                wrote_raw = True
                if not stderr_bytes:
                    atomic_write_text(err_path, final_text)
        dur = round(time.monotonic() - t0, 2)

        meta: dict[str, Any] = {
            "run_id": run_id,
            "vendor": args.vendor,
            "model": args.model,
            "effort": args.effort,
            "role": args.role,
            "coordinator": coordinator,
            "cwd": str(workdir),
            "execution_status": execution_status,
            "review_verdict": verdict,
            "exit_code": rc,
            "duration_sec": dur,
            "error_reason": err_reason,
            "out_file": str(out_path),
            "err_file": str(err_path),
            **({"raw_file": str(raw_path)} if wrote_raw else {}),
            **vendor_meta,
        }

        if execution_status != "SUCCESS":
            atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
            sys.stderr.write(
                f"READONLY_REVIEW_FAILED status={execution_status} vendor={args.vendor} "
                f"model={args.model} rc={rc} reason={err_reason or 'nonzero_exit'} meta={meta_path}\n"
            )
            return rc if rc != 0 else 65

        # Publish report FIRST, then metadata (both atomic on destination filesystem!).
        out_text = final_text if final_text.endswith("\n") else (final_text + "\n")
        atomic_write_text(out_path, out_text)
        atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

        line_count = out_text.count("\n")
        print(
            f"READONLY_REVIEW_OK status=SUCCESS verdict={verdict} vendor={args.vendor} "
            f"model={args.model} dur={dur}s lines={line_count} out={out_path} meta={meta_path}"
        )
        if args.strict_verdict:
            if verdict == "BLOCK":
                return 10
            if not _is_passing_verdict(verdict, args.role):
                return 65
        return 0
    finally:
        kill_process_group(pgid, proc)
        if active_lock_fh is not None:
            try:
                if active_lock_path is not None:
                    active_lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                active_lock_fh.close()
            except OSError:
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
