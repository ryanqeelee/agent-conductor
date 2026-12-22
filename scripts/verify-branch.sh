#!/usr/bin/env bash
# Mechanical primary-state & anti-loosening branch verifier for `conductor` v2.
# Inspects exact Git state directly (never trusts worker self-reported summaries).
# Bash 3.2+ safe (macOS & Linux).
#
# Usage:
#   verify-branch.sh --base <ref-or-sha> --source <ref-or-sha> \
#     [--worktree <dir>] [--allow <glob>]... [--allow-test-delete] [--allow-test-branch]

set -euo pipefail

base_ref=""
source_ref=""
worktree=""
allow_globs=()
deny_test_delete=1
deny_test_branch=1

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
    --allow-test-branch)
      deny_test_branch=0; shift ;;
    -h|--help)
      sed -n '2,8p' "$0"; exit 0 ;;
    *)
      echo "ERROR: unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$base_ref" || -z "$source_ref" ]]; then
  echo "Usage: $0 --base <sha> --source <sha> [--worktree <dir>] [--allow <glob>]... [--allow-test-delete] [--allow-test-branch]" >&2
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
py_out="$(python3 -I -B - "$repo_dir" "$base_sha" "$source_sha" "$deny_test_delete" "$deny_test_branch" "${allow_globs[@]+"${allow_globs[@]}"}" <<'PY'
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
deny_test_branch = sys.argv[5] == "1"
allow_globs = sys.argv[6:]

fails: list[str] = []
warns: list[str] = []


def git_bytes(*args: str) -> bytes:
    r = subprocess.run(
        [
            "git",
            "-C",
            repo_dir,
            "-c",
            "core.quotePath=false",
            "-c",
            "diff.noprefix=false",
            "-c",
            "diff.mnemonicPrefix=false",
            *args,
        ],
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

# Anti-loosening & vendor-neutral anti-sabotage diff scan:
# (a) added skip/disable/--no-verify markers
# (b) production (non-test) files adding test-environment branches (hard FAIL unless --allow-test-branch)
# (c) deleted assertion lines in test files + compact TEST_DELTA_MANIFEST for low-bloat coordinator review
# Strict unified-diff hunk state machine: headers are ONLY parsed outside active hunks so added lines
# like `++i; ...` or `++ b/tests/x.py` can NEVER be skipped or spoof `cur_file`, and every hunk is
# verified against authoritative NUL-delimited `changed_files` (fail closed on attribution mismatch).
raw_diff = git_bytes(
    "diff",
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--text",
    "--no-renames",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--unified=0",
    base_sha,
    source_sha,
).decode("utf-8", errors="replace")
suspicious_re = re.compile(
    r"(\.skip\(|\.only\(|t\.Skip\(|pytest\.mark\.(skip|xfail)|@Ignore|#\[ignore\]|--no-verify|eslint-disable)"
)
prod_test_branch_re = re.compile(
    r"(flag\.Lookup\(\s*\"test\.v\"\s*\)|testing\.Testing\(\)|\bVITEST\b|\b__VITEST__\b|import\.meta\.vitest|\bPYTEST_CURRENT_TEST\b|NODE_ENV\s*[=!]==?\s*['\"]test['\"])"
)
assertion_re = re.compile(
    r"(expect\(|assert\.|\bassert(?:\s|\()|require\.|t\.(Fatal|Fatalf|Error|Errorf|Fail|FailNow)\(|self\.assert|pytest\.raises\(|assert(Equals|True|False|Null|NotNull|That|Throws)\(|XCTAssert|assert_eq!|assert_ne!|debug_assert!|assert!|Assert\.|\bassert_equal\b)"
)
hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
changed_set = set(changed_files)


def resolve_header_path(raw_path: str) -> str:
    if raw_path in changed_set:
        return raw_path
    stripped = raw_path.rstrip("\t")
    if stripped in changed_set:
        return stripped
    return stripped


suspicious_hits: list[str] = []
prod_test_branch_hits: list[str] = []
test_manifest: dict[str, dict[str, int]] = {}
deleted_assertion_samples: list[str] = []
unattributed_hunks = 0
malformed_hunks = 0

cur_file = ""
prev_file = ""
old_rem = 0
new_rem = 0
old_ln = 0
new_ln = 0

# Split Git unified-diff records strictly on '\n' (never str.splitlines(), which splits embedded \f/\x0b/\r/\u2028/\u2029).
raw_body = raw_diff[:-1] if raw_diff.endswith("\n") else raw_diff
diff_lines = [s[:-1] if s.endswith("\r") else s for s in raw_body.split("\n")] if raw_body else []

for ln in diff_lines:
    if old_rem > 0 or new_rem > 0:
        if ln.startswith("\\ No newline at end of file"):
            continue
        if not cur_file or cur_file not in changed_set:
            if ln.startswith("+"):
                new_rem -= 1
                new_ln += 1
            elif ln.startswith("-"):
                old_rem -= 1
                old_ln += 1
            elif ln.startswith(" "):
                old_rem -= 1
                new_rem -= 1
                old_ln += 1
                new_ln += 1
            else:
                malformed_hunks += 1
                old_rem = 0
                new_rem = 0
            continue

        cur_is_test = is_test_path(cur_file)
        if cur_is_test and cur_file not in test_manifest:
            test_manifest[cur_file] = {"add": 0, "del": 0, "del_assert": 0}

        if ln.startswith("+"):
            code_line = ln[1:]
            if cur_is_test:
                test_manifest[cur_file]["add"] += 1
            if suspicious_re.search(code_line):
                suspicious_hits.append(f"{cur_file}:{new_ln}:{ln}")
            if deny_test_branch and not cur_is_test and not cur_file.endswith((".md", ".txt")):
                if prod_test_branch_re.search(code_line):
                    prod_test_branch_hits.append(f"{cur_file}:{new_ln}:{ln}")
            new_rem -= 1
            new_ln += 1
        elif ln.startswith("-"):
            code_line = ln[1:]
            if cur_is_test:
                test_manifest[cur_file]["del"] += 1
                if assertion_re.search(code_line):
                    test_manifest[cur_file]["del_assert"] += 1
                    if len(deleted_assertion_samples) < 20:
                        deleted_assertion_samples.append(f"{cur_file}:{old_ln}:{ln[:160]}")
            old_rem -= 1
            old_ln += 1
        elif ln.startswith(" "):
            old_rem -= 1
            new_rem -= 1
            old_ln += 1
            new_ln += 1
        else:
            malformed_hunks += 1
            old_rem = 0
            new_rem = 0
        if old_rem < 0 or new_rem < 0:
            malformed_hunks += 1
            old_rem = 0
            new_rem = 0
        continue

    # Outside any active hunk: parse diff metadata headers strictly
    if ln.startswith("diff --git "):
        cur_file = ""
        prev_file = ""
        continue
    if ln.startswith("--- a/"):
        prev_file = resolve_header_path(ln[6:])
        continue
    if ln.startswith("+++ b/"):
        cur_file = resolve_header_path(ln[6:])
        continue
    if ln.startswith("+++ /dev/null") and prev_file:
        cur_file = prev_file
        continue
    m_hunk = hunk_re.match(ln)
    if m_hunk:
        old_ln = int(m_hunk.group(1))
        old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
        new_ln = int(m_hunk.group(3))
        new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
        if not cur_file or cur_file not in changed_set:
            unattributed_hunks += 1

if old_rem != 0 or new_rem != 0:
    malformed_hunks += 1

if unattributed_hunks > 0:
    fails.append(f"diff attribution failed closed on {unattributed_hunks} hunk(s) not matching authoritative changed files")
if malformed_hunks > 0:
    fails.append(f"diff hunk parser failed closed on {malformed_hunks} malformed/unexhausted hunk(s)")

if prod_test_branch_hits:
    fails.append(f"production code adds test-environment branch ({len(prod_test_branch_hits)} hit(s); pass --allow-test-branch only if explicitly approved):")
    for hit in prod_test_branch_hits[:10]:
        sys.stderr.write("  " + hit + "\n")
if suspicious_hits:
    warns.append("potential test-loosening or check-bypass added lines (inspect manually):")
    for hit in suspicious_hits[:20]:
        sys.stderr.write(hit + "\n")
total_del_assert = sum(v["del_assert"] for v in test_manifest.values())
if total_del_assert > 0:
    warns.append(f"deleted test assertion lines detected ({total_del_assert} across {sum(1 for v in test_manifest.values() if v['del_assert'] > 0)} test file(s); inspect manifest):")
    for sample in deleted_assertion_samples:
        sys.stderr.write("  " + sample + "\n")
if test_manifest:
    sys.stderr.write("TEST_DELTA_MANIFEST:\n")
    for tf, stats in sorted(test_manifest.items()):
        sys.stderr.write(f"  {tf}: +{stats['add']}/-{stats['del']} del_assert={stats['del_assert']}\n")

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
