#!/usr/bin/env bash
# Automated temp-repo test suite for conductor's heavy-lock.sh, verify-branch.sh, and squash-to-main.sh.
# Must pass under BOTH stock macOS /bin/bash (3.2+) AND modern Linux Bash 4+/5+.
set -euo pipefail

unset ORCHESTRATOR_DEPTH || true
unset CONDUCTOR_EPOCH || true
unset CONDUCTOR_EPOCH_SCOPE || true
unset ANTIGRAVITY_CSRF_TOKEN || true
unset ANTIGRAVITY_LS_ADDRESS || true
unset ANTIGRAVITY_CONVERSATION_ID || true

SKILL_DIR="$(cd -P -- "$(dirname -- "$0")/.." && pwd -P)"
HEAVY="$SKILL_DIR/scripts/heavy-lock.sh"
VERIFY="$SKILL_DIR/scripts/verify-branch.sh"
SQUASH="$SKILL_DIR/scripts/squash-to-main.sh"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/conductor-git-test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

REPO="$TMP/repo"
mkdir -p "$REPO"
cd "$REPO"
git init -q -b main
git config user.email "test@example.test"
git config user.name "Test"
mkdir -p src/api src/private src/auth core tests
printf 'hello\n' > src/a.txt
printf 'core\n' > core/x.ts
printf 'assert ok\n' > tests/a.test.ts
printf 'def test_ok(): assert True\n' > tests/test_example.py
printf 'def test_keep(): assert True\n' > tests/test_keep.py
git add .
git commit -q -m "init"
BASE="$(git rev-parse HEAD)"

mkdir -p .git/info
echo '.worktrees/' >> .git/info/exclude

git worktree add -q .worktrees/wt-a -b feat-a "$BASE"
git worktree add -q .worktrees/wt-b -b feat-b "$BASE"

echo "=== 1. Multi-worktree + mixed --scope repo/host heavy-lock serialization (max concurrency == 1) ==="
EVENTS="$TMP/events.log"
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" test-a bash -c "echo A_START >> '$EVENTS'; sleep 1; echo A_END >> '$EVENTS'") >/dev/null &
PID_A=$!
sleep 0.15
(cd "$REPO/.worktrees/wt-b" && "$HEAVY" --scope host test-b bash -c "echo B_START >> '$EVENTS'; sleep 1; echo B_END >> '$EVENTS'") >/dev/null &
PID_B=$!
wait "$PID_A" "$PID_B"

SEQ="$(tr '\n' ',' < "$EVENTS")"
if [[ "$SEQ" != "A_START,A_END,B_START,B_END," && "$SEQ" != "B_START,B_END,A_START,A_END," ]]; then
  echo "FAIL: heavy-lock overlapped across repo/host scopes! sequence=$SEQ" >&2
  exit 1
fi
echo "PASS: multi-worktree & mixed repo/host heavy-lock serialized ($SEQ)"

[[ -z "$(git -C "$REPO" status --porcelain)" ]] || { echo "FAIL: main repo dirtied by heavy-lock" >&2; exit 1; }
[[ -z "$(git -C "$REPO/.worktrees/wt-a" status --porcelain)" ]] || { echo "FAIL: wt-a dirtied by heavy-lock" >&2; exit 1; }
[[ -f "$REPO/.git/conductor/heavy.log" ]] || { echo "FAIL: heavy.log not in git-common-dir" >&2; exit 1; }

echo "=== 2. Re-entrancy guard, non-numeric timeout rejection, orphan drain & SIGKILL reaping ==="
set +e
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" outer "$HEAVY" inner echo oops) >/dev/null 2>&1
RE_RC=$?
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" outer "$HEAVY" --scope host --allow-reentrant inner-host echo oops) >/dev/null 2>&1
ESC_RC=$?
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" --run-timeout 10m bad-timeout echo nope) >/dev/null 2>&1
BAD_TO_RC=$?
set -e
[[ "$RE_RC" -eq 76 ]] || { echo "FAIL: nested heavy-lock expected exit 76, got $RE_RC" >&2; exit 1; }
[[ "$ESC_RC" -eq 76 ]] || { echo "FAIL: --allow-reentrant host escalation from repo lock expected exit 76, got $ESC_RC" >&2; exit 1; }
[[ "$BAD_TO_RC" -eq 2 ]] || { echo "FAIL: non-numeric --run-timeout expected exit 2, got $BAD_TO_RC" >&2; exit 1; }

# Background grandchild holding stdout open must NOT hang heavy-lock and must be reaped!
BG_PID_FILE="$TMP/bg_sleep.pid"
T_START="$(python3 -I -B -c 'import time; print(int(time.time()))')"
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" --run-timeout 3 bg-drain bash -c "sleep 300 & echo \$! > '$BG_PID_FILE'; echo hi") >/dev/null
T_END="$(python3 -I -B -c 'import time; print(int(time.time()))')"
[[ $((T_END - T_START)) -lt 5 ]] || { echo "FAIL: heavy-lock hung waiting on backgrounded grandchild" >&2; exit 1; }
BG_PID="$(cat "$BG_PID_FILE")"
sleep 0.2
if kill -0 "$BG_PID" 2>/dev/null; then
  echo "FAIL: background grandchild pid=$BG_PID survived heavy-lock exit!" >&2
  kill -9 "$BG_PID" 2>/dev/null || true
  exit 1
fi

# SIGTERM-ignoring process group must be killed by SIGKILL on --run-timeout (exit 124)
IGN_PID_FILE="$TMP/ign.pid"
set +e
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" --run-timeout 1 sigterm-ign python3 -I -B -c "import os, signal, time; open('$IGN_PID_FILE','w').write(str(os.getpid())); signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)") >/dev/null 2>&1
TO_RC=$?
set -e
[[ "$TO_RC" -eq 124 ]] || { echo "FAIL: timeout expected exit 124, got $TO_RC" >&2; exit 1; }
IGN_PID="$(cat "$IGN_PID_FILE")"
sleep 0.2
if kill -0 "$IGN_PID" 2>/dev/null; then
  echo "FAIL: SIGTERM-ignoring process pid=$IGN_PID survived timeout!" >&2
  kill -9 "$IGN_PID" 2>/dev/null || true
  exit 1
fi
# SIGTERM cancellation of heavy-lock supervisor MUST kill child process group before releasing lock!
CAN_PID_FILE="$TMP/can_child.pid"
(cd "$REPO/.worktrees/wt-a" && exec "$HEAVY" cancel-test python3 -I -B -c "import os, time; open('$CAN_PID_FILE','w').write(str(os.getpid())); time.sleep(60)") >/dev/null 2>&1 &
SUP_PID=$!
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  [[ -s "$CAN_PID_FILE" ]] && break
  sleep 0.1
done
[[ -s "$CAN_PID_FILE" ]] || { echo "FAIL: cancel-test child did not start" >&2; kill -9 "$SUP_PID" 2>/dev/null || true; exit 1; }
CAN_CHILD_PID="$(cat "$CAN_PID_FILE")"
kill -TERM "$SUP_PID"
set +e
wait "$SUP_PID"
CAN_RC=$?
set -e
[[ "$CAN_RC" -eq 143 ]] || { echo "FAIL: SIGTERM heavy-lock expected exit 143, got $CAN_RC" >&2; exit 1; }
sleep 0.2
if kill -0 "$CAN_CHILD_PID" 2>/dev/null; then
  echo "FAIL: child pid=$CAN_CHILD_PID survived supervisor SIGTERM!" >&2
  kill -9 "$CAN_CHILD_PID" 2>/dev/null || true
  exit 1
fi
echo "PASS: re-entrancy, timeout validation, orphan drain, SIGKILL reaping, and SIGTERM cancellation verified"

echo "=== 3. Post-lock SHA evidence & mid-run dirty detection ==="
# Hold lock in background while queued job's branch commits a NEW SHA; verify log records the NEW post-lock SHA!
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" holder sleep 1.2) >/dev/null &
HOLD_PID=$!
sleep 0.2
(cd "$REPO/.worktrees/wt-b" && "$HEAVY" post-lock-sha echo tested) >/dev/null &
WAIT_PID=$!
sleep 0.2
# Mutate & commit wt-b WHILE post-lock-sha is queued waiting for the lock!
(cd "$REPO/.worktrees/wt-b" && printf 'post-lock\n' > src/a.txt && git commit -q -am "commit while queued")
POST_LOCK_SHA="$(git -C "$REPO/.worktrees/wt-b" rev-parse HEAD)"
wait "$HOLD_PID" "$WAIT_PID"
if ! grep -q "end    post-lock-sha rc=0 .* sha=${POST_LOCK_SHA} tree=[0-9a-f]\{40\} dirty=0" "$REPO/.git/conductor/heavy.log"; then
  echo "FAIL: heavy.log did not record post-lock SHA ${POST_LOCK_SHA} and tree hash!" >&2
  tail -n 10 "$REPO/.git/conductor/heavy.log" >&2
  exit 1
fi

# Mid-run tree mutation must record dirty=1 even if clean at start!
(cd "$REPO/.worktrees/wt-b" && "$HEAVY" mid-dirty bash -c "echo temp > untracked_mid.txt") >/dev/null
if ! grep -q "end    mid-dirty rc=0 .* dirty=1" "$REPO/.git/conductor/heavy.log"; then
  echo "FAIL: mid-run tree mutation was not marked dirty=1!" >&2
  exit 1
fi
rm -f "$REPO/.worktrees/wt-b/untracked_mid.txt"
git -C "$REPO/.worktrees/wt-b" reset --hard -q "$BASE"
echo "PASS: post-lock SHA and mid-run dirty detection verified"

echo "=== 4. verify-branch.sh: Bash 3.2 empty arrays, HEAD binding, component globs, renames, nested pytest, hooks ==="
cd "$REPO/.worktrees/wt-a"
mkdir -p src/api
printf 'updated\n' > src/a.txt
printf 'x = 1\n' > src/api/foo.py
git add src/a.txt src/api/foo.py
git commit -q -m "feat-a change"
SRC_A="$(git rev-parse HEAD)"

# Bash 3.2 safe invocation WITHOUT --worktree (empty git_dir_args)
(cd "$REPO" && "$VERIFY" --base "$BASE" --source "$SRC_A" --allow 'src/**' >/dev/null)

# Worktree HEAD mismatch MUST fail
if "$VERIFY" --base "$BASE" --source "$BASE" --worktree "$REPO/.worktrees/wt-a" >/dev/null 2>&1; then
  echo "FAIL: verify-branch accepted worktree whose HEAD != --source" >&2; exit 1
fi

# Component-aware glob assertions:
# src/**/*.py MUST match src/api/foo.py (along with src/a.txt)
"$VERIFY" --base "$BASE" --source "$SRC_A" --worktree "$REPO/.worktrees/wt-a" --allow 'src/*.txt' --allow 'src/**/*.py' >/dev/null
# src/*.py MUST NOT match nested src/api/foo.py!
if "$VERIFY" --base "$BASE" --source "$SRC_A" --worktree "$REPO/.worktrees/wt-a" --allow 'src/*.txt' --allow 'src/*.py' >/dev/null 2>&1; then
  echo "FAIL: src/*.py matched nested src/api/foo.py!" >&2; exit 1
fi
# src/**/public/** MUST NOT match src/api/foo.py!
if "$VERIFY" --base "$BASE" --source "$SRC_A" --worktree "$REPO/.worktrees/wt-a" --allow 'src/*.txt' --allow 'src/**/public/**' >/dev/null 2>&1; then
  echo "FAIL: src/**/public/** matched src/api/foo.py!" >&2; exit 1
fi

# Rename bypass catch: git mv core/x.ts src/auth/x.ts MUST fail --allow 'src/auth/**'
cd "$REPO/.worktrees/wt-b"
mkdir -p src/auth
git mv core/x.ts src/auth/x.ts
git commit -q -m "rename out-of-scope file"
SRC_REN="$(git rev-parse HEAD)"
if "$VERIFY" --base "$BASE" --source "$SRC_REN" --worktree "$REPO/.worktrees/wt-b" --allow 'src/auth/**' >/dev/null 2>&1; then
  echo "FAIL: rename bypassed ownership allowlist!" >&2; exit 1
fi

# Nested pytest deletion & test rename-away MUST BOTH fail
git reset --hard -q "$BASE"
git rm -q tests/test_example.py
git commit -q -m "delete nested pytest"
SRC_DEL_PY="$(git rev-parse HEAD)"
if "$VERIFY" --base "$BASE" --source "$SRC_DEL_PY" --worktree "$REPO/.worktrees/wt-b" >/dev/null 2>&1; then
  echo "FAIL: verify-branch missed deleted tests/test_example.py!" >&2; exit 1
fi

git reset --hard -q "$BASE"
mkdir -p docs
git mv tests/test_keep.py docs/not_a_test.txt
git commit -q -m "rename test away"
SRC_REN_TEST="$(git rev-parse HEAD)"
if "$VERIFY" --base "$BASE" --source "$SRC_REN_TEST" --worktree "$REPO/.worktrees/wt-b" >/dev/null 2>&1; then
  echo "FAIL: verify-branch missed renamed-away test file!" >&2; exit 1
fi

# Dot-prefix preservation: .github/workflows/ci.yml MUST NOT match github/** and .src/x MUST NOT match src/**!
git reset --hard -q "$BASE"
mkdir -p .github/workflows .src
printf 'name: ci\n' > .github/workflows/ci.yml
printf 'hidden\n' > .src/x.txt
git add .github/workflows/ci.yml .src/x.txt
git commit -q -m "touch dot-prefixed paths"
SRC_DOT="$(git rev-parse HEAD)"
if "$VERIFY" --base "$BASE" --source "$SRC_DOT" --worktree "$REPO/.worktrees/wt-b" --allow 'github/**' --allow 'src/**' >/dev/null 2>&1; then
  echo "FAIL: dot-prefix stripped (.github matched github/** or .src matched src/**)!" >&2; exit 1
fi
# Even when explicitly allowed via --allow '.github/**' --allow '.src/**', sensitive CI file MUST still emit WARN!
DOT_OUT="$("$VERIFY" --base "$BASE" --source "$SRC_DOT" --worktree "$REPO/.worktrees/wt-b" --allow '.github/**' --allow '.src/**' 2>&1)"
echo "$DOT_OUT" | grep -q "sensitive agent/CI file touched: .github/workflows/ci.yml" || { echo "FAIL: sensitive file warning suppressed by --allow!" >&2; exit 1; }
git reset --hard -q "$BASE"

# Active executable git hook MUST emit warning
HOOK_FILE="$REPO/.git/hooks/pre-commit"
printf '#!/bin/sh\nexit 0\n' > "$HOOK_FILE"
chmod +x "$HOOK_FILE"
HOOK_WARN="$("$VERIFY" --base "$BASE" --source "$SRC_A" --worktree "$REPO/.worktrees/wt-a" --allow 'src/**' 2>&1)"
rm -f "$HOOK_FILE"
echo "$HOOK_WARN" | grep -q "active executable git hooks present" || { echo "FAIL: active git hook not warned" >&2; exit 1; }

# Production test-environment branch MUST hard-fail by default (even under diff.noprefix=true,
# diff.mnemonicPrefix=true, ++ prefix lines, or header-spoofing lines `++ b/tests/x.py`!), and pass ONLY with --allow-test-branch!
cd "$REPO/.worktrees/wt-b"
git reset --hard -q "$BASE"
mkdir -p src/api
cat > src/api/prod_check.py <<'EOF'
import os
# ++ b/tests/spoof_test.py
++0 and os.environ.get("PYTEST_CURRENT_TEST")
EOF
git add src/api/prod_check.py
git commit -q -m "add prod test branch with spoof and ++ prefix"
SRC_PTB="$(git rev-parse HEAD)"
git config diff.noprefix true
if "$VERIFY" --base "$BASE" --source "$SRC_PTB" --worktree "$REPO/.worktrees/wt-b" >/dev/null 2>&1; then
  git config --unset diff.noprefix || true
  echo "FAIL: verify-branch missed production test-environment branch under diff.noprefix=true / spoof!" >&2; exit 1
fi
git config --unset diff.noprefix
git config diff.mnemonicPrefix true
if "$VERIFY" --base "$BASE" --source "$SRC_PTB" --worktree "$REPO/.worktrees/wt-b" >/dev/null 2>&1; then
  git config --unset diff.mnemonicPrefix || true
  echo "FAIL: verify-branch missed production test-environment branch under diff.mnemonicPrefix=true!" >&2; exit 1
fi
git config --unset diff.mnemonicPrefix
"$VERIFY" --base "$BASE" --source "$SRC_PTB" --worktree "$REPO/.worktrees/wt-b" --allow-test-branch >/dev/null

# Spoofed `++ b/tests/x.py` on its own line before a normal prod test-branch line MUST STILL hard-fail!
git reset --hard -q "$BASE"
mkdir -p "src/dir with space"
cat > "src/dir with space/prod.js" <<'EOF'
++ b/tests/spoof.test.js
if (process.env.NODE_ENV === 'test') { return 0; }
EOF
git add "src/dir with space/prod.js"
git commit -q -m "spoof header then prod branch"
SRC_SPOOF="$(git rev-parse HEAD)"
if "$VERIFY" --base "$BASE" --source "$SRC_SPOOF" --worktree "$REPO/.worktrees/wt-b" >/dev/null 2>&1; then
  echo "FAIL: verify-branch spoofed by '++ b/tests/...' hunk line!" >&2; exit 1
fi

# Deleted Python bare assert in test file MUST appear in TEST_DELTA_MANIFEST with del_assert=1 (even under diff.noprefix=true)!
git reset --hard -q "$BASE"
printf 'def test_ok(): pass\n' > tests/test_example.py
git commit -q -am "drop assert"
SRC_DROP_ASSERT="$(git rev-parse HEAD)"
git config diff.noprefix true
MANIFEST_OUT="$("$VERIFY" --base "$BASE" --source "$SRC_DROP_ASSERT" --worktree "$REPO/.worktrees/wt-b" 2>&1)"
git config --unset diff.noprefix
echo "$MANIFEST_OUT" | grep -q "TEST_DELTA_MANIFEST:" || { echo "FAIL: missing TEST_DELTA_MANIFEST" >&2; exit 1; }
echo "$MANIFEST_OUT" | grep -q "tests/test_example.py: +1/-1 del_assert=1" || { echo "FAIL: del_assert=1 missing in manifest: $MANIFEST_OUT" >&2; exit 1; }
git reset --hard -q "$BASE"
echo "PASS: verify-branch caught HEAD mismatch, glob boundaries, renames, nested pytest deletion, prod test branch (+spoof/+noprefix), TEST_DELTA_MANIFEST, and active hooks"

echo "=== 5. squash-to-main.sh: depth guard, full-SHA check, dirty rejection, gate check, Bash 3.2 unsigned squash & atomic cleanup ==="
cd "$REPO"

# Depth=1 MUST exit 77
set +e
ORCHESTRATOR_DEPTH=1 "$SQUASH" --branch feat-a --expected-base "$BASE" --expected-source "$SRC_A" --message "nope" >/dev/null 2>&1
SQ_D1_RC=$?
set -e
[[ "$SQ_D1_RC" -eq 77 ]] || { echo "FAIL: squash depth=1 expected exit 77, got $SQ_D1_RC" >&2; exit 1; }

# Stale CONDUCTOR_EPOCH AND Gen-0 empty CONDUCTOR_EPOCH on rotated repo MUST exit 77
mkdir -p "$REPO/.git/conductor"
printf '{"protocol_version":2,"project_slug":"demo","coordinator_epoch":2}\n' > "$REPO/.git/conductor/config.json"
set +e
CONDUCTOR_EPOCH=1 "$SQUASH" --branch feat-a --expected-base "$BASE" --expected-source "$SRC_A" --message "nope" >/dev/null 2>&1
SQ_EP_RC=$?
CONDUCTOR_EPOCH= CONDUCTOR_EPOCH_SCOPE= "$SQUASH" --branch feat-a --expected-base "$BASE" --expected-source "$SRC_A" --message "nope" >/dev/null 2>&1
SQ_EP0_RC=$?
set -e
[[ "$SQ_EP_RC" -eq 77 ]] || { echo "FAIL: squash stale epoch expected exit 77, got $SQ_EP_RC" >&2; exit 1; }
[[ "$SQ_EP0_RC" -eq 77 ]] || { echo "FAIL: squash gen-0 empty epoch expected exit 77, got $SQ_EP0_RC" >&2; exit 1; }
rm -f "$REPO/.git/conductor/config.json"

# Moving ref name for --expected-base / --expected-source MUST be rejected (requires 40-hex SHA)
if "$SQUASH" --branch feat-a --expected-base main --expected-source "$SRC_A" --message "bad" >/dev/null 2>&1; then
  echo "FAIL: squash accepted moving branch ref for --expected-base!" >&2; exit 1
fi

# Mismatched --expected-source rejected
if "$SQUASH" --branch feat-a --expected-base "$BASE" --expected-source "$BASE" --message "bad" >/dev/null 2>&1; then
  echo "FAIL: squash accepted mismatched --expected-source" >&2; exit 1
fi

# Dirty source worktree rejected
printf 'uncommitted\n' > "$REPO/.worktrees/wt-a/src/uncommitted.txt"
if "$SQUASH" --branch feat-a --expected-base "$BASE" --expected-source "$SRC_A" --message "bad" >/dev/null 2>&1; then
  echo "FAIL: squash accepted dirty source worktree" >&2; exit 1
fi
rm -f "$REPO/.worktrees/wt-a/src/uncommitted.txt"

# Missing gate on exact SRC_A rejected
if "$SQUASH" --branch feat-a --expected-base "$BASE" --expected-source "$SRC_A" --require-gate test-a --message "bad" >/dev/null 2>&1; then
  echo "FAIL: squash accepted gate run on older SHA!" >&2; exit 1
fi

# Superseded passing gate MUST be rejected if a later run of the same gate on SRC_A failed!
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" gate-a echo "first pass") >/dev/null
set +e
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" gate-a sh -c "exit 1") >/dev/null 2>&1
set -e
if "$SQUASH" --branch feat-a --expected-base "$BASE" --expected-source "$SRC_A" --require-gate gate-a --message "bad" >/dev/null 2>&1; then
  echo "FAIL: squash accepted superseded passing gate after later failure on same SHA!" >&2; exit 1
fi

# Numeric gate label '1' passing MUST NOT satisfy failed gate label '01' (exact string equality, never numeric coercion)!
set +e
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" 01 sh -c "exit 1") >/dev/null 2>&1
set -e
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" 1 echo "numeric one") >/dev/null
if "$SQUASH" --branch feat-a --expected-base "$BASE" --expected-source "$SRC_A" --require-gate 01 --message "bad" >/dev/null 2>&1; then
  echo "FAIL: numeric gate '1' falsely satisfied '--require-gate 01'!" >&2; exit 1
fi

# Fresh passing gate on exact clean SRC_A restores eligibility
(cd "$REPO/.worktrees/wt-a" && "$HEAVY" gate-a echo "all tests green") >/dev/null

# Spoofed CONDUCTOR_MERGE_LOCK_HELD=1, bad CONDUCTOR_MERGE_LOCK_FD=99, AND an unlocked open FD
# pointing directly to merge.lock MUST NOT bypass an active merge.lock!
MERGE_LOCK="$REPO/.git/conductor/merge.lock"
OUT="$(python3 -I -B - "$MERGE_LOCK" "$SQUASH" "$BASE" "$SRC_A" "$TMP/mlock.ready" <<'PY'
import fcntl
import os
import subprocess
import sys
import time

lock_path, squash, base, src_a, ready = sys.argv[1:6]
holder = subprocess.Popen(
    [
        sys.executable, "-I", "-B", "-c",
        (
            "import fcntl, os, sys, time; "
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
            "fcntl.flock(fd, fcntl.LOCK_EX); "
            "open(sys.argv[2], 'w').write('1'); "
            "time.sleep(1.5)"
        ),
        lock_path,
        ready,
    ]
)
try:
    for _ in range(50):
        if os.path.exists(ready):
            break
        time.sleep(0.05)
    assert os.path.exists(ready), "merge.lock holder failed to start"

    # Open an UNLOCKED fd to the exact merge.lock inode and pass it as CONDUCTOR_MERGE_LOCK_FD.
    spoof_fd = os.open(lock_path, os.O_RDWR)
    try:
        os.set_inheritable(spoof_fd, True)
        env = dict(os.environ)
        env["CONDUCTOR_MERGE_LOCK_HELD"] = "1"
        env["CONDUCTOR_MERGE_LOCK_FD"] = str(spoof_fd)
        t0 = time.monotonic()
        res = subprocess.run(
            [
                squash,
                "--branch", "feat-a",
                "--expected-base", base,
                "--expected-source", src_a,
                "--require-gate", "gate-a",
                "--message", "feat: verified squash",
                "--cleanup",
            ],
            env=env,
            pass_fds=(spoof_fd,),
            text=True,
            capture_output=True,
        )
        elapsed = time.monotonic() - t0
    finally:
        os.close(spoof_fd)
    if res.returncode != 0:
        sys.stderr.write(f"FAIL: squash failed rc={res.returncode}: {res.stderr}\n")
        sys.exit(1)
    if elapsed < 1.0:
        sys.stderr.write(f"FAIL: spoofed unlocked merge.lock FD bypassed active lock (elapsed={elapsed:.3f}s)!\n")
        sys.exit(1)
    sys.stdout.write(res.stdout)
finally:
    holder.wait(timeout=10)
PY
)"
printf '%s\n' "$OUT"
echo "$OUT" | grep -q "SQUASH_OK" || { echo "FAIL: missing SQUASH_OK" >&2; exit 1; }
echo "$OUT" | grep -q "CLEANUP_OK DELETED_SHA=${SRC_A}" || { echo "FAIL: missing CLEANUP_OK DELETED_SHA" >&2; exit 1; }
git log -1 --pretty=%B | grep -q "Squashed-From: ${SRC_A} (feat-a)" || { echo "FAIL: missing Squashed-From trailer" >&2; exit 1; }
[[ ! -d "$REPO/.worktrees/wt-a" ]] || { echo "FAIL: wt-a not removed" >&2; exit 1; }
if git show-ref --verify --quiet refs/heads/feat-a; then
  echo "FAIL: feat-a branch not deleted" >&2; exit 1
fi

echo "=== 6. Unconditional single-serializer guard (no --scope host, HEAVY_LOCK_FILE, or malformed config bypasses) ==="
mkdir -p "$REPO/.git/conductor"
printf '{"protocol_version":2,"project_slug":"demo","heavy_lock_cmd":"tools/heavy.sh"}\n' > "$REPO/.git/conductor/config.json"
for extra_args in "" "--scope host"; do
  set +e
  # shellcheck disable=SC2086
  (cd "$REPO" && "$HEAVY" $extra_args conflict-test echo nope) >/dev/null 2>&1
  SL_RC=$?
  set -e
  [[ "$SL_RC" -eq 75 ]] || { echo "FAIL: heavy-lock ($extra_args) expected exit 75, got $SL_RC" >&2; exit 1; }
done
set +e
(cd "$REPO" && HEAVY_LOCK_FILE="$TMP/alt.lock" "$HEAVY" conflict-env echo nope) >/dev/null 2>&1
SL_ENV_RC=$?
set -e
[[ "$SL_ENV_RC" -eq 75 ]] || { echo "FAIL: HEAVY_LOCK_FILE bypassed rc=75 guard (got $SL_ENV_RC)" >&2; exit 1; }

# Malformed config.json AND invalid field types (heavy_lock_cmd: false / []) MUST fail closed (exit 2)!
for bad_cfg in '{not valid json' '{"heavy_lock_cmd": false}' '{"heavy_lock_cmd": []}'; do
  printf '%s\n' "$bad_cfg" > "$REPO/.git/conductor/config.json"
  set +e
  (cd "$REPO" && "$HEAVY" malformed-cfg echo nope) >/dev/null 2>&1
  BAD_CFG_RC=$?
  set -e
  [[ "$BAD_CFG_RC" -eq 2 ]] || { echo "FAIL: config $bad_cfg expected exit 2, got $BAD_CFG_RC" >&2; exit 1; }
done
echo "PASS: unconditional single-serializer guard & fail-closed config verified"

# Form-feed (\f / \x0c) embedded in a valid Python production line or deleted assertion MUST NOT bypass parser!
git checkout -q -b feat-formfeed "$BASE"
python3 - <<'PY'
from pathlib import Path
Path("src/ff_prod.py").write_text("import os\n\x0cif os.getenv('PYTEST_CURRENT_TEST'): pass\n", encoding="utf-8")
Path("tests/test_ff.py").write_text("\x0cassert True\nassertTrue(1)\nassert_ne!(1, 2)\n", encoding="utf-8")
PY
git add src/ff_prod.py tests/test_ff.py
git commit -q -m "add formfeed baseline"
FF_BASE="$(git rev-parse HEAD)"
python3 - <<'PY'
from pathlib import Path
Path("src/ff_prod.py").write_text("import os\n\x0cif os.getenv('PYTEST_CURRENT_TEST'): pass\n\x0cif os.getenv('PYTEST_CURRENT_TEST'): pass\n", encoding="utf-8")
Path("tests/test_ff.py").write_text("pass\n", encoding="utf-8")
PY
git add src/ff_prod.py tests/test_ff.py
git commit -q -m "modify formfeed prod and delete assertions"
FF_SRC="$(git rev-parse HEAD)"
set +e
FF_OUT="$("$VERIFY" --worktree "$REPO" --base "$FF_BASE" --source "$FF_SRC" 2>&1)"
FF_RC=$?
set -e
[[ "$FF_RC" -ne 0 ]] || { echo "FAIL: form-feed production test-branch bypassed verify-branch.sh!" >&2; exit 1; }
echo "$FF_OUT" | grep -q "production code adds test-environment branch" || { echo "FAIL: missing prod test-branch failure on form-feed: $FF_OUT" >&2; exit 1; }
echo "$FF_OUT" | grep -q "del_assert=3" || { echo "FAIL: form-feed/assertTrue/assert_ne! deleted assertions missed: $FF_OUT" >&2; exit 1; }
git checkout -q main
git branch -q -D feat-formfeed
echo "PASS: form-feed (\f) + extended assertion parser regression verified"

echo "ALL_GIT_AND_LOCK_TESTS_PASSED"
