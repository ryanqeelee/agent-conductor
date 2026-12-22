#!/usr/bin/env bash
# Verified single-squash merge from a reviewed branch onto the main branch.
# Coordinator-only (ORCHESTRATOR_DEPTH guard), Bash 3.2+ safe (macOS & Linux).
# Binds landing to exact full 40-hex reviewed SHAs (--expected-base & --expected-source),
# checks clean main AND clean source worktree, serializes under a fail-closed Python fcntl.flock
# merge lock, preserves --no-overwrite-ignore, adds Squashed-From trailer, and optionally performs
# atomic conditional branch cleanup.
#
# NOTE: Uses git commit-tree + merge --ff-only (plumbing), which bypasses pre-commit hooks.
# Only run after explicit user landing authorization and full verification on --expected-source.
#
# Usage:
#   squash-to-main.sh --branch <name> --expected-base <40-hex-sha> --expected-source <40-hex-sha> \
#     (--message <subject> | --message-file <file>) [--main <branch>] \
#     [--require-gate <label>] [--cleanup]

set -euo pipefail

# Strict fail-closed coordinator-only recursion circuit breaker.
case "${ORCHESTRATOR_DEPTH-}" in
  ""|0) ;;
  *)
    echo "BLOCKED: ORCHESTRATOR_DEPTH=${ORCHESTRATOR_DEPTH} (only empty or 0 allowed). Leaf workers/reviewers may not land onto main." >&2
    exit 77
    ;;
esac

SCRIPT_DIR="$(cd -P -- "$(dirname -- "$0")" && pwd -P)"

branch=""
expected_base=""
expected_source=""
main_branch="${CONDUCTOR_MAIN:-main}"
msg_subject=""
msg_file=""
require_gate=""
do_cleanup=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --branch)
      [[ $# -ge 2 ]] || { echo "ERROR: --branch requires a name" >&2; exit 2; }
      branch="$2"; shift 2 ;;
    --expected-base)
      [[ $# -ge 2 ]] || { echo "ERROR: --expected-base requires a 40-hex SHA" >&2; exit 2; }
      expected_base="$2"; shift 2 ;;
    --expected-source)
      [[ $# -ge 2 ]] || { echo "ERROR: --expected-source requires a 40-hex SHA" >&2; exit 2; }
      expected_source="$2"; shift 2 ;;
    --main)
      [[ $# -ge 2 ]] || { echo "ERROR: --main requires a branch name" >&2; exit 2; }
      main_branch="$2"; shift 2 ;;
    --message|-m)
      [[ $# -ge 2 ]] || { echo "ERROR: --message requires text" >&2; exit 2; }
      msg_subject="$2"; shift 2 ;;
    --message-file|-F)
      [[ $# -ge 2 ]] || { echo "ERROR: --message-file requires a path" >&2; exit 2; }
      msg_file="$2"; shift 2 ;;
    --require-gate)
      [[ $# -ge 2 ]] || { echo "ERROR: --require-gate requires a heavy-lock label" >&2; exit 2; }
      require_gate="$2"; shift 2 ;;
    --cleanup)
      do_cleanup=1; shift ;;
    -h|--help)
      sed -n '2,15p' "$0"; exit 0 ;;
    *)
      echo "ERROR: unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$branch" || -z "$expected_base" || -z "$expected_source" ]]; then
  echo "Usage: $0 --branch <name> --expected-base <40-hex-sha> --expected-source <40-hex-sha> (--message <text> | --message-file <path>) [--main main] [--require-gate <label>] [--cleanup]" >&2
  exit 2
fi
if [[ ! "$expected_base" =~ ^[0-9a-fA-F]{40}$ ]]; then
  echo "ERROR: --expected-base must be a full immutable 40-hex commit SHA (got '$expected_base')" >&2
  exit 2
fi
if [[ ! "$expected_source" =~ ^[0-9a-fA-F]{40}$ ]]; then
  echo "ERROR: --expected-source must be a full immutable 40-hex commit SHA (got '$expected_source')" >&2
  exit 2
fi
if [[ -n "$msg_subject" && -n "$msg_file" ]] || [[ -z "$msg_subject" && -z "$msg_file" ]]; then
  echo "ERROR: specify exactly one of --message or --message-file" >&2
  exit 2
fi
if [[ -n "$msg_file" && ! -s "$msg_file" ]]; then
  echo "ERROR: --message-file missing or empty: $msg_file" >&2
  exit 2
fi
if ! git check-ref-format "refs/heads/${branch}" >/dev/null 2>&1; then
  echo "ERROR: invalid branch name: $branch" >&2
  exit 2
fi

raw_common="$(git rev-parse --git-common-dir 2>/dev/null)" || { echo "ERROR: not inside a git repo" >&2; exit 2; }
if [[ "$raw_common" == /* ]]; then
  common_dir="$(cd -P -- "$raw_common" && pwd -P)"
else
  common_dir="$(cd -P -- "$PWD/$raw_common" && pwd -P)"
fi

main_root="$(dirname -- "$common_dir")"
if [[ "$(basename -- "$common_dir")" != ".git" || ! -d "$main_root" ]]; then
  main_root="$(git rev-parse --show-toplevel 2>/dev/null || echo "$main_root")"
fi

umask 077
mkdir -p "$common_dir/conductor"
python3 -I -B "$SCRIPT_DIR/conductor_lib.py" check-epoch "$common_dir/conductor/config.json" || exit $?
merge_lock="$common_dir/conductor/merge.lock"

# Fail-closed, un-bypassable, cancellation-safe repo-wide merge lock via inherited fcntl.flock FD.
# Verifies any claimed inherited FD points to the exact merge.lock inode AND has an active kernel LOCK_EX.
# Otherwise acquires LOCK_EX and execs this script directly (same PID owns the lock until exit/SIGKILL).
lock_verified=0
if [[ -n "${CONDUCTOR_MERGE_LOCK_FD:-}" && "${CONDUCTOR_MERGE_LOCK_FD}" =~ ^[0-9]+$ ]]; then
  if python3 -I -B - "$merge_lock" "$CONDUCTOR_MERGE_LOCK_FD" <<'PY'
import fcntl
import os
import sys

lock_path = sys.argv[1]
fd = int(sys.argv[2])
if fd <= 2:
    sys.exit(1)
try:
    st_fd = os.fstat(fd)
    st_path = os.stat(lock_path)
except OSError:
    sys.exit(1)
if st_fd.st_dev != st_path.st_dev or st_fd.st_ino != st_path.st_ino:
    sys.exit(1)
# Two-step OFD ownership proof:
# 1) Fresh open creates a distinct open file description: LOCK_EX|LOCK_NB MUST fail with BlockingIOError
#    (proves some OFD currently holds an exclusive lock on this inode).
# 2) Re-locking inherited fd itself with LOCK_EX|LOCK_NB MUST succeed (proves fd's OFD does not
#    conflict with the holder, rejecting spoofed unlocked FDs pointing at merge.lock while another
#    process owns the lock).
probe_fd = os.open(lock_path, os.O_RDWR)
try:
    try:
        fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        fcntl.flock(probe_fd, fcntl.LOCK_UN)
        sys.exit(1)
finally:
    os.close(probe_fd)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
sys.exit(0)
PY
  then
    lock_verified=1
  fi
fi

if [[ "$lock_verified" -ne 1 ]]; then
  reexec_args=(
    "$0"
    --branch "$branch"
    --expected-base "$expected_base"
    --expected-source "$expected_source"
    --main "$main_branch"
  )
  if [[ -n "$msg_subject" ]]; then
    reexec_args+=(--message "$msg_subject")
  else
    reexec_args+=(--message-file "$msg_file")
  fi
  if [[ -n "$require_gate" ]]; then
    reexec_args+=(--require-gate "$require_gate")
  fi
  if [[ "$do_cleanup" -eq 1 ]]; then
    reexec_args+=(--cleanup)
  fi
  exec python3 -I -B - "$merge_lock" "${reexec_args[@]}" <<'PY'
import fcntl
import os
import sys
import time

lock_path = sys.argv[1]
child_cmd = sys.argv[2:]
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
deadline = time.monotonic() + 60.0
acquired = False
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = True
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)

if not acquired:
    os.close(fd)
    sys.stderr.write(f"ERROR: failed to acquire merge lock {lock_path} within 60s\n")
    sys.exit(124)

# Bind the locked FD to fixed FD 9 so Bash 3.2 can close 9>&- on git children (preventing lock FD leak to detached maintenance).
if fd != 9:
    os.dup2(fd, 9)
    os.close(fd)
    fd = 9
os.set_inheritable(fd, True)
env = dict(os.environ)
env["CONDUCTOR_MERGE_LOCK_FD"] = str(fd)
env.pop("CONDUCTOR_MERGE_LOCK_HELD", None)
os.execve("/bin/bash", ["/bin/bash", *child_cmd], env)
PY
fi

# Revalidate epoch under config.lock AFTER holding merge.lock so rotation cannot race past merge admission
# (rotate-coordinator probes merge.lock non-blockingly under config.lock -> zero deadlock, zero TOCTOU race).
python3 -I -B "$SCRIPT_DIR/conductor_lib.py" check-epoch-locked "$common_dir/conductor/config.json" || exit $?

# 1. Exact branch and clean working tree checks on target main checkout.
cur_ref="$(git symbolic-ref -q HEAD || true)"
if [[ "$cur_ref" != "refs/heads/${main_branch}" ]]; then
  echo "ERROR: must run from refs/heads/${main_branch} (current: ${cur_ref:-DETACHED})" >&2
  exit 1
fi

main_status="$(git -c core.fsmonitor=false status --porcelain=v1 --untracked-files=all 9>&-)" || {
  echo "ERROR: git status failed on main checkout" >&2; exit 1;
}
if [[ -n "$main_status" ]]; then
  echo "ERROR: ${main_branch} working tree is dirty; commit or clean first." >&2
  exit 1
fi

# 2. Pin BASE and SRC and bind strictly to immutable reviewed SHAs.
BASE="$(git rev-parse --verify --quiet "refs/heads/${main_branch}^{commit}")" || {
  echo "ERROR: branch refs/heads/${main_branch} not found" >&2; exit 1;
}
EXP_BASE="$(git rev-parse --verify --quiet "${expected_base}^{commit}")" || {
  echo "ERROR: invalid --expected-base commit: $expected_base" >&2; exit 1;
}
if [[ "$BASE" != "$EXP_BASE" ]]; then
  echo "ERROR: ${main_branch} moved since acceptance (expected=$EXP_BASE actual=$BASE). Re-integrate and re-verify." >&2
  exit 1
fi

SRC="$(git rev-parse --verify --quiet "refs/heads/${branch}^{commit}")" || {
  echo "ERROR: source branch refs/heads/${branch} not found" >&2; exit 1;
}
EXP_SRC="$(git rev-parse --verify --quiet "${expected_source}^{commit}")" || {
  echo "ERROR: invalid --expected-source commit: $expected_source" >&2; exit 1;
}
if [[ "$SRC" != "$EXP_SRC" ]]; then
  echo "ERROR: branch '${branch}' moved since review (expected=$EXP_SRC actual=$SRC). Re-review before landing." >&2
  exit 1
fi

# 3. Verify linked worktree (if checked out) has zero uncommitted changes that would be dropped.
src_wt="$(git worktree list --porcelain | awk -v b="refs/heads/${branch}" '$1=="worktree"{w=substr($0,10)} $1=="branch"&&$2==b{print w}')"
if [[ -n "$src_wt" ]]; then
  wt_status="$(git -C "$src_wt" -c core.fsmonitor=false status --porcelain=v1 --untracked-files=all 9>&-)" || {
    echo "ERROR: git status failed in source worktree $src_wt" >&2; exit 1;
  }
  if [[ -n "$wt_status" ]]; then
    echo "ERROR: source worktree '$src_wt' has uncommitted changes that would be silently dropped!" >&2
    exit 1
  fi
fi

# 4. Ancestor check (distinguish exit 1 = not ancestor vs other git errors).
set +e
git merge-base --is-ancestor "$BASE" "$SRC"
anc_rc=$?
set -e
if [[ "$anc_rc" -eq 1 ]]; then
  echo "ERROR: ${main_branch} ($BASE) is NOT an ancestor of ${branch} ($SRC). Merge ${main_branch} into ${branch} and rerun tests." >&2
  exit 1
elif [[ "$anc_rc" -ne 0 ]]; then
  echo "ERROR: git merge-base failed (rc=$anc_rc)" >&2
  exit 1
fi

# 5. Optional heavy-lock gate verification on exact clean SRC SHA.
# Honors repo-native heavy_lock_cmd log (.runtime/heavy.log) if configured in config.json.
if [[ -n "$require_gate" ]]; then
  hlog="$common_dir/conductor/heavy.log"
  if [[ -f "$common_dir/conductor/config.json" ]]; then
    set +e
    hlog="$(python3 -I -B - "$SCRIPT_DIR" "$common_dir/conductor/config.json" "$common_dir/conductor/heavy.log" "$main_root/.runtime/heavy.log" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

try:
    cfg = cl.load_config(Path(sys.argv[2]), strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)

hc = cfg.get("heavy_lock_cmd", "")
if hc and hc != "heavy-lock.sh":
    print(sys.argv[4])
else:
    print(sys.argv[3])
PY
)"
    cfg_rc=$?
    set -e
    if [[ "$cfg_rc" -ne 0 ]]; then
      exit 2
    fi
  fi
  if [[ ! -f "$hlog" ]] || ! awk -v gate="$require_gate" -v sha="sha=${SRC}" '
    ($3 "" == "end") && ($4 "" == gate "") {
      has_sha=0; has_clean=0
      for (i=6; i<=NF; i++) {
        if ($i "" == sha "") has_sha=1
        if ($i "" == "dirty=0") has_clean=1
      }
      if (has_sha) {
        seen=1
        last_ok = ($5 "" == "rc=0" && has_clean) ? 1 : 0
      }
    }
    END { exit((seen && last_ok) ? 0 : 1) }
  ' "$hlog"; then
    echo "ERROR: latest completed heavy-lock record for gate='${require_gate}' on sha=${SRC} is missing, failed, or dirty in $hlog" >&2
    exit 1
  fi
fi

# 6. Check for actual tree delta.
BASE_TREE="$(git rev-parse --verify "${BASE}^{tree}")" || exit 1
SRC_TREE="$(git rev-parse --verify "${SRC}^{tree}")" || exit 1
if [[ "$BASE_TREE" == "$SRC_TREE" ]]; then
  echo "ERROR: no tree delta between ${main_branch} ($BASE) and ${branch} ($SRC)." >&2
  exit 1
fi

# 7. Build commit message with Squashed-From trailer.
tmp_msg="$(mktemp "${common_dir}/conductor/squash-msg.XXXXXX")"
trap 'rm -f "$tmp_msg"' EXIT
if [[ -n "$msg_file" ]]; then
  cat "$msg_file" > "$tmp_msg"
else
  printf '%s\n' "$msg_subject" > "$tmp_msg"
fi
printf '\nSquashed-From: %s (%s)\n' "$SRC" "$branch" >> "$tmp_msg"

# Respect commit.gpgsign if enabled (Bash 3.2 safe empty-array expansion).
sign_args=()
if [[ "$(git config --bool --get commit.gpgsign 2>/dev/null || echo false)" == "true" ]]; then
  sign_args=(-S)
fi

SQUASH_COMMIT="$(git -c maintenance.auto=false -c gc.auto=0 commit-tree "$SRC_TREE" -p "$BASE" "${sign_args[@]+"${sign_args[@]}"}" -F "$tmp_msg" 9>&-)" || {
  echo "ERROR: git commit-tree failed" >&2; exit 1;
}

# 8. Fast-forward main safely without clobbering ignored files (close lock FD 9 in git child).
git -c maintenance.auto=false -c gc.auto=0 merge --ff-only --no-overwrite-ignore "$SQUASH_COMMIT" 9>&-

# 9. Post-merge invariant verification (HEAD, single parent, exact tree).
NEW_HEAD="$(git rev-parse --verify HEAD)"
NEW_PARENT="$(git rev-parse --verify HEAD^)"
NEW_TREE="$(git rev-parse --verify 'HEAD^{tree}')"
PARENT_COUNT="$(git cat-file -p HEAD | awk '/^parent /{c++} END{print c+0}')"

if [[ "$NEW_HEAD" != "$SQUASH_COMMIT" || "$NEW_PARENT" != "$BASE" || "$NEW_TREE" != "$SRC_TREE" || "$PARENT_COUNT" -ne 1 ]]; then
  echo "ERROR: post-merge verification failed (head=$NEW_HEAD parent=$NEW_PARENT parents=$PARENT_COUNT tree=$NEW_TREE)" >&2
  exit 1
fi

echo "SQUASH_OK main=$NEW_HEAD base=$BASE source=$SRC tree=$NEW_TREE"
git diff --stat "$BASE" "$NEW_HEAD" || echo "WARN: git diff --stat display failed (landing already succeeded at $NEW_HEAD)" >&2

# 10. Optional verified atomic cleanup (removes worktree without --force, then conditionally deletes ref at exact SRC).
if [[ "$do_cleanup" -eq 1 ]]; then
  cur_src="$(git rev-parse --verify "refs/heads/${branch}^{commit}" 2>/dev/null || true)"
  if [[ "$cur_src" != "$SRC" ]]; then
    echo "WARN: CLEANUP_SKIPPED — branch '${branch}' moved during merge (${cur_src:-missing} != $SRC)" >&2
    exit 0
  fi
  if [[ -n "$src_wt" ]]; then
    git -c maintenance.auto=false -c gc.auto=0 worktree remove "$src_wt" 9>&-
  fi
  if git -c maintenance.auto=false -c gc.auto=0 update-ref -d "refs/heads/${branch}" "$SRC" 9>&-; then
    echo "CLEANUP_OK DELETED_SHA=$SRC branch=$branch worktree=${src_wt:-none}"
  else
    echo "WARN: CLEANUP_SKIPPED — conditional branch delete failed because refs/heads/${branch} moved from $SRC" >&2
  fi
fi
