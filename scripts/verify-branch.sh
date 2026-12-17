#!/usr/bin/env bash
# Mechanical primary-state & anti-loosening branch verifier for `conductor` v2.
# Inspects exact Git state directly (never trusts worker self-reported summaries).
# Bash 3.2+ safe (macOS & Linux).
#
# Usage:
#   verify-branch.sh --base <ref-or-sha> --source <ref-or-sha> \
#     [--worktree <dir>] [--allow <glob>]... [--allow-test-delete]

set -euo pipefail

base_ref=""
source_ref=""
worktree=""
allow_globs=()
deny_test_delete=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --base)
      [[ $# -ge 2 ]] || { echo "ERROR: --base requires an argument" >&2; exit 2; }
      base_ref="$2"; shift 2 ;;
    --source)
      [[ $# -ge 2 ]] || { echo "ERROR: --source requires an argument" >&2; exit 2; }
      source_ref="$2"; shift 2 ;;
    --worktree)
      [[ $# -ge 2 ]] || { echo "ERROR: --worktree requires an argument" >&2; exit 2; }
      worktree="$2"; shift 2 ;;
    --allow)
      [[ $# -ge 2 ]] || { echo "ERROR: --allow requires a glob" >&2; exit 2; }
      allow_globs+=("$2"); shift 2 ;;
    --allow-test-delete)
      deny_test_delete=0; shift ;;
    -h|--help)
      sed -n '2,8p' "$0"; exit 0 ;;
    *)
      echo "ERROR: unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$base_ref" || -z "$source_ref" ]]; then
  echo "Usage: $0 --base <sha> --source <sha> [--worktree <dir>] [--allow <glob>]... [--allow-test-delete]" >&2
  exit 2
fi

git_dir_args=()
repo_dir="."
if [[ -n "$worktree" ]]; then
  [[ -d "$worktree" ]] || { echo "ERROR: worktree not found: $worktree" >&2; exit 2; }
  git_dir_args=(-C "$worktree")
  repo_dir="$worktree"
fi

base_sha="$(git "${git_dir_args[@]+"${git_dir_args[@]}"}" rev-parse --verify --quiet "${base_ref}^{commit}")" || {
  echo "ERROR: invalid --base '$base_ref'" >&2; exit 2;
}
source_sha="$(git "${git_dir_args[@]+"${git_dir_args[@]}"}" rev-parse --verify --quiet "${source_ref}^{commit}")" || {
  echo "ERROR: invalid --source '$source_ref'" >&2; exit 2;
}

fails=0
warns=0
fail() { echo "FAIL: $*" >&2; fails=$((fails + 1)); }
warn() { echo "WARN: $*" >&2; warns=$((warns + 1)); }

echo "=== verify-branch base=${base_sha:0:12} source=${source_sha:0:12} ==="

# 1. Worktree HEAD binding + cleanliness check
if [[ -n "$worktree" ]]; then
  wt_head="$(git -C "$worktree" rev-parse --verify --quiet HEAD)" || {
    echo "ERROR: failed to resolve HEAD in worktree '$worktree'" >&2; exit 1;
  }
  if [[ "$wt_head" != "$source_sha" ]]; then
    fail "worktree '$worktree' HEAD ($wt_head) does not match --source ($source_sha)"
  fi
  wt_status="$(git -C "$worktree" status --porcelain=v1 --untracked-files=all)" || {
    echo "ERROR: git status failed in $worktree" >&2; exit 1;
  }
  if [[ -n "$wt_status" ]]; then
    fail "worktree '$worktree' has uncommitted/untracked files:"
    printf '%s\n' "$wt_status" >&2
  fi
fi

# 2. Check diff whitespace/conflict markers
if ! git "${git_dir_args[@]+"${git_dir_args[@]}"}" diff --check "$base_sha" "$source_sha" >/dev/null; then
  fail "git diff --check found conflict markers or whitespace errors"
fi

# 3–6. Ownership globs (component-aware), NUL-delimited --no-renames paths,
# sensitive files, deleted test files, anti-loosening diff scan, and active Git hooks.
set +e
py_out="$(python3 -I -B - "$repo_dir" "$base_sha" "$source_sha" "$deny_test_delete" "${allow_globs[@]+"${allow_globs[@]}"}" <<'PY'
import fnmatch
import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

repo_dir = sys.argv[1]
base_sha = sys.argv[2]
source_sha = sys.argv[3]
deny_test_delete = sys.argv[4] == "1"
allow_globs = sys.argv[5:]

fails: list[str] = []
warns: list[str] = []


def git_bytes(*args: str) -> bytes:
    r = subprocess.run(
        ["git", "-C", repo_dir, "-c", "core.quotePath=false", *args],
        capture_output=True,
    )
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", errors="replace").strip()
        sys.stderr.write(f"ERROR: git {' '.join(args)} failed: {err}\n")
        sys.exit(1)
    return r.stdout


def parse_nul_paths(raw: bytes) -> list[str]:
    if not raw:
        return []
    return [p.decode("utf-8", errors="surrogateescape") for p in raw.split(b"\x00") if p]


def strip_rel_prefix(s: str) -> str:
    """Strip only literal leading './' or '/' prefixes; NEVER strip leading dots like '.github'."""
    out = s
    while out.startswith("./"):
        out = out[2:]
    while out.startswith("/"):
        out = out[1:]
    return out


def match_glob(path: str, pattern: str) -> bool:
    """Component-aware glob matcher (* never crosses '/'; ** matches 0+ path segments)."""
    p = strip_rel_prefix(path)
    g = strip_rel_prefix(pattern)
    if not g:
        return False
    if g.endswith("/"):
        g = g + "**"
    p_segs = [s for s in p.split("/") if s]
    g_segs = [s for s in g.split("/") if s]

    @lru_cache(maxsize=None)
    def _match(pi: int, gi: int) -> bool:
        if gi == len(g_segs):
            return pi == len(p_segs)
        seg = g_segs[gi]
        if seg == "**":
            # ** matches zero segments OR consumes one segment and stays on **
            if _match(pi, gi + 1):
                return True
            if pi < len(p_segs) and _match(pi + 1, gi):
                return True
            return False
        if pi >= len(p_segs):
            return False
        if fnmatch.fnmatchcase(p_segs[pi], seg):
            return _match(pi + 1, gi + 1)
        return False

    return _match(0, 0)


_TEST_BASENAME_PATS = (
    "*_test.go",
    "*.test.ts",
    "*.test.tsx",
    "*.test.js",
    "*.test.jsx",
    "*.test.mjs",
    "*.test.cjs",
    "*.spec.ts",
    "*.spec.tsx",
    "*.spec.js",
    "*.spec.jsx",
    "test_*.py",
    "*_test.py",
    "*Test.java",
    "*Tests.cs",
    "*_spec.rb",
)
_TEST_DIR_SEGMENTS = frozenset(("tests", "__tests__"))


def is_test_path(path: str) -> bool:
    segs = [s for s in strip_rel_prefix(path).split("/") if s]
    if not segs:
        return False
    base = segs[-1]
    if any(fnmatch.fnmatchcase(base, pat) for pat in _TEST_BASENAME_PATS):
        return True
    # Any file directly or recursively under tests/ or __tests__/
    if any(seg in _TEST_DIR_SEGMENTS for seg in segs[:-1]):
        return True
    return False


# --no-renames ensures renames report BOTH the removed source path and the new destination path.
changed_files = parse_nul_paths(
    git_bytes("diff", "--no-renames", "--name-only", "-z", base_sha, source_sha)
)
deleted_files = parse_nul_paths(
    git_bytes("diff", "--no-renames", "--name-only", "--diff-filter=D", "-z", base_sha, source_sha)
)

if not changed_files:
    warns.append("zero file differences between base and source")

if allow_globs:
    for f in changed_files:
        if not any(match_glob(f, g) for g in allow_globs):
            fails.append(f"out-of-scope file changed: {f}")

sensitive_prefixes = (".claude/", ".codex/", ".agents/", ".github/workflows/")
for f in changed_files:
    norm_f = strip_rel_prefix(f)
    if any(norm_f.startswith(pref) for pref in sensitive_prefixes):
        warns.append(f"sensitive agent/CI file touched: {f}")

if deny_test_delete:
    for f in deleted_files:
        if is_test_path(f):
            fails.append(f"test file deleted: {f}")

# Anti-loosening added-line scan (skips, disables, --no-verify); ignore repo diff attributes/textconv/color
raw_diff = git_bytes(
    "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--text", "--no-renames", "--unified=0", base_sha, source_sha
).decode("utf-8", errors="replace")
suspicious_re = re.compile(
    r"(\.skip\(|\.only\(|t\.Skip\(|pytest\.mark\.(skip|xfail)|@Ignore|#\[ignore\]|--no-verify|eslint-disable)"
)
suspicious_hits: list[str] = []
for idx, ln in enumerate(raw_diff.splitlines(), 1):
    if ln.startswith("+") and not ln.startswith("+++"):
        if suspicious_re.search(ln):
            suspicious_hits.append(f"{idx}:{ln}")
if suspicious_hits:
    warns.append("potential test-loosening or check-bypass added lines (inspect manually):")
    for hit in suspicious_hits[:20]:
        sys.stderr.write(hit + "\n")

# Git hooks integrity check: inspect BOTH core.hooksPath AND active executable files in effective hooks dir.
r_hp = subprocess.run(
    ["git", "-C", repo_dir, "config", "--get", "core.hooksPath"],
    capture_output=True,
    text=True,
)
hooks_path_cfg = r_hp.stdout.strip() if r_hp.returncode == 0 else ""
if hooks_path_cfg:
    warns.append(f"custom core.hooksPath is configured: {hooks_path_cfg} (verify authorized)")
    hooks_dir = Path(hooks_path_cfg)
    if not hooks_dir.is_absolute():
        hooks_dir = (Path(repo_dir).resolve() / hooks_dir).resolve()
else:
    r_cd = subprocess.run(
        ["git", "-C", repo_dir, "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
    )
    if r_cd.returncode == 0 and r_cd.stdout.strip():
        cd_raw = Path(r_cd.stdout.strip())
        if not cd_raw.is_absolute():
            cd_raw = (Path(repo_dir).resolve() / cd_raw).resolve()
        hooks_dir = cd_raw / "hooks"
    else:
        hooks_dir = None

if hooks_dir is not None and hooks_dir.is_dir():
    active_hooks: list[str] = []
    for entry in sorted(hooks_dir.iterdir()):
        if entry.name.endswith(".sample"):
            continue
        if entry.is_file() and os.access(entry, os.X_OK):
            active_hooks.append(str(entry))
    if active_hooks:
        warns.append(
            f"active executable git hooks present ({len(active_hooks)}): {', '.join(active_hooks[:5])} (verify authorized)"
        )

for fmsg in fails:
    sys.stderr.write(f"FAIL: {fmsg}\n")
for wmsg in warns:
    sys.stderr.write(f"WARN: {wmsg}\n")

print(f"PY_SUMMARY {len(changed_files)} {len(fails)} {len(warns)}")
PY
)"
py_rc=$?
set -e

if [[ "$py_rc" -ne 0 ]]; then
  exit "$py_rc"
fi

py_files=0
py_fails=0
py_warns=0
if [[ "$py_out" =~ ^PY_SUMMARY[[:space:]]+([0-9]+)[[:space:]]+([0-9]+)[[:space:]]+([0-9]+)$ ]]; then
  py_files="${BASH_REMATCH[1]}"
  py_fails="${BASH_REMATCH[2]}"
  py_warns="${BASH_REMATCH[3]}"
else
  echo "ERROR: unexpected verifier output: $py_out" >&2
  exit 1
fi

fails=$((fails + py_fails))
warns=$((warns + py_warns))

echo "=== Summary: files=$py_files fails=$fails warns=$warns ==="
[[ "$fails" -eq 0 ]]
