#!/usr/bin/env bash
# Cross-platform (macOS + Linux, Bash 3.2+ safe) mutex serializer for heavy commands
# (full test suites, builds, benchmarks).
# Fixes multi-worktree collisions by keying repo-scoped locks to `git --git-common-dir`
# (shared across all linked worktrees) or `--scope host` for machine-wide RAM/GPU contention.
# Stores logs in `<git-common-dir>/conductor/` so working trees stay 100% clean.
#
# Usage:
#   heavy-lock.sh [--scope repo|host] [--wait-timeout <sec>] [--run-timeout <sec>] \
#                 [--allow-reentrant] <label> <command...>

set -euo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname -- "$0")" && pwd -P)"

scope="repo"
wait_timeout=3600
run_timeout=0
allow_reentrant=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --scope)
      [[ $# -ge 2 ]] || { echo "ERROR: --scope requires repo|host" >&2; exit 2; }
      scope="$2"; shift 2 ;;
    --wait-timeout)
      [[ $# -ge 2 ]] || { echo "ERROR: --wait-timeout requires non-negative integer seconds" >&2; exit 2; }
      wait_timeout="$2"; shift 2 ;;
    --run-timeout)
      [[ $# -ge 2 ]] || { echo "ERROR: --run-timeout requires non-negative integer seconds" >&2; exit 2; }
      run_timeout="$2"; shift 2 ;;
    --allow-reentrant)
      allow_reentrant=1; shift ;;
    --)
      shift; break ;;
    -h|--help)
      sed -n '2,10p' "$0"; exit 0 ;;
    -*)
      echo "ERROR: unknown flag: $1" >&2; exit 2 ;;
    *)
      break ;;
  esac
done

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 [--scope repo|host] [--wait-timeout sec] [--run-timeout sec] [--allow-reentrant] <label> <command...>" >&2
  exit 2
fi

case "$scope" in
  repo|host) ;;
  *) echo "ERROR: invalid --scope '$scope' (expected repo|host)" >&2; exit 2 ;;
esac

case "$wait_timeout" in
  ''|*[!0-9]*)
    echo "ERROR: --wait-timeout must be a non-negative integer (got '$wait_timeout')" >&2
    exit 2 ;;
esac

case "$run_timeout" in
  ''|*[!0-9]*)
    echo "ERROR: --run-timeout must be a non-negative integer (got '$run_timeout')" >&2
    exit 2 ;;
esac

label="$1"
shift

# Validate label is a non-empty single-line token (no whitespace or control chars).
if [[ -z "$label" ]] || [[ "$label" == *[[:space:]]* ]]; then
  echo "ERROR: label must be a non-empty single-line token without whitespace" >&2
  exit 2
fi
safe_label="$(printf '%s' "$label" | tr -c 'A-Za-z0-9_.-' '_')"

# Resolve shared Git common dir (identical across main checkout and all linked worktrees).
common_dir=""
if raw_common="$(git rev-parse --git-common-dir 2>/dev/null)"; then
  if [[ "$raw_common" == /* ]]; then
    common_dir="$(cd -P -- "$raw_common" && pwd -P)"
  else
    common_dir="$(cd -P -- "$PWD/$raw_common" && pwd -P)"
  fi
fi

uid="$(id -u)"
if [[ -n "$common_dir" ]]; then
  state_dir="$common_dir/conductor"
else
  if [[ "$scope" == "repo" && -z "${HEAVY_LOCK_FILE:-}" ]]; then
    echo "ERROR: --scope repo requires a git repository (or set --scope host / HEAVY_LOCK_FILE)." >&2
    exit 2
  fi
  state_dir="${XDG_RUNTIME_DIR:-/tmp}/conductor-${uid}"
fi

umask 077
mkdir -p "$state_dir/logs"

# Authoritative single-serializer invariant (unconditional BEFORE scope/HEAVY_LOCK_FILE):
# If repo config.json declares a repo-native heavy_lock_cmd (e.g. tools/heavy.sh),
# refuse to run a separate lock that would bypass mutual exclusion (exit 75).
# Also fail closed (exit 2) if config.json exists but is malformed/unreadable.
if [[ -n "$common_dir" && -f "$state_dir/config.json" ]]; then
  set +e
  repo_lock_cmd="$(python3 -I -B - "$SCRIPT_DIR" "$state_dir/config.json" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

try:
    cfg = cl.load_config(Path(sys.argv[2]), strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)

val = cfg.get("heavy_lock_cmd", "")
if val and val != "heavy-lock.sh":
    print(val)
PY
)"
  cfg_rc=$?
  set -e
  if [[ "$cfg_rc" -ne 0 ]]; then
    exit 2
  fi
  if [[ -n "$repo_lock_cmd" ]]; then
    echo "BLOCKED: repo declares authoritative heavy serializer '${repo_lock_cmd}' in ${state_dir}/config.json; use '${repo_lock_cmd}' instead of heavy-lock.sh to prevent dual-lock bypass." >&2
    exit 75
  fi
fi

repo_lock_file=""
if [[ -n "$common_dir" ]]; then
  repo_lock_file="$state_dir/heavy.lock"
fi

lock_files=()
if [[ -n "${HEAVY_LOCK_FILE:-}" ]]; then
  mkdir -p "$(dirname "$HEAVY_LOCK_FILE")"
  lock_files+=("$HEAVY_LOCK_FILE")
elif [[ "$scope" == "host" ]]; then
  host_lock_file="${XDG_RUNTIME_DIR:-/tmp}/conductor-heavy-${uid}.lock"
  lock_files+=("$host_lock_file")
  # Strict total lock ordering (host -> repo): prevents simultaneous repo jobs across --scope host and --scope repo, deadlock-free.
  if [[ -n "$repo_lock_file" ]]; then
    lock_files+=("$repo_lock_file")
  fi
else
  lock_files+=("$repo_lock_file")
fi

# Re-entrancy deadlock protection against ANY held lock in the chain.
# --allow-reentrant permits skipping lock acquisition ONLY when EVERY required lock in lock_files is already held;
# partial overlap (e.g. outer holds repo lock, inner requests --scope host requiring host+repo) MUST fail closed
# rather than skipping the host mutex or inverting host->repo ordering.
lock_files_joined="$(IFS=:; echo "${lock_files[*]}")"
primary_lock_file="${lock_files[0]}"
held_count=0
first_held=""
for lf in "${lock_files[@]}"; do
  if [[ ":${CONDUCTOR_HEAVY_LOCK_FILES:-}:" == *":${lf}:"* ]] || [[ -n "${CONDUCTOR_HEAVY_LOCK_FILE:-}" && "${CONDUCTOR_HEAVY_LOCK_FILE}" == "$lf" ]]; then
    held_count=$((held_count + 1))
    if [[ -z "$first_held" ]]; then
      first_held="$lf"
    fi
  fi
done
if [[ "$held_count" -gt 0 ]]; then
  if [[ "$allow_reentrant" -eq 1 && "$held_count" -eq "${#lock_files[@]}" ]]; then
    exec "$@"
  fi
  if [[ "$allow_reentrant" -eq 1 ]]; then
    echo "BLOCKED: cannot re-entrantly escalate lock scope on '$first_held' (outer=${CONDUCTOR_HEAVY_LOCK_LABEL:-unknown}, inner=$label requires all of: ${lock_files[*]})." >&2
  else
    echo "BLOCKED: re-entrant heavy-lock on '$first_held' (outer=${CONDUCTOR_HEAVY_LOCK_LABEL:-unknown}, inner=$label). Pass --allow-reentrant only if intentional." >&2
  fi
  exit 76
fi

log_file="$state_dir/heavy.log"
run_id="$(date +%Y%m%dT%H%M%S)-$$"
out_log="$state_dir/logs/${run_id}-${safe_label}.log"

export CONDUCTOR_HEAVY_LOCK_FILE="$primary_lock_file"
if [[ -n "${CONDUCTOR_HEAVY_LOCK_FILES:-}" ]]; then
  export CONDUCTOR_HEAVY_LOCK_FILES="${CONDUCTOR_HEAVY_LOCK_FILES}:${lock_files_joined}"
else
  export CONDUCTOR_HEAVY_LOCK_FILES="$lock_files_joined"
fi
export CONDUCTOR_HEAVY_LOCK_LABEL="$label"

in_git_repo=0
[[ -n "$common_dir" ]] && in_git_repo=1

# Direct Python supervisor owns fcntl.flock chain, spawn-safe signals, post-lock git evidence,
# non-blocking drain, and full process-group termination (macOS + Linux).
exec python3 -I -B - "$label" "$scope" "$lock_files_joined" "$log_file" "$out_log" "$wait_timeout" "$run_timeout" "$PWD" "$in_git_repo" "$@" <<'PY'
from __future__ import annotations

import errno
import fcntl
import os
import selectors
import signal
import subprocess
import sys
import time

label, scope, lock_files_joined, log_file, out_log, wait_s, run_s, work_cwd, in_git_s = sys.argv[1:10]
cmd = sys.argv[10:]
lock_paths = [p for p in lock_files_joined.split(":") if p]
wait_timeout = int(wait_s)
run_timeout = int(run_s)
in_git_repo = in_git_s == "1"


def ts() -> str:
    return time.strftime("%m-%d %H:%M:%S")


def append_log(line: str) -> None:
    with open(log_file, "a", encoding="utf-8") as lf:
        lf.write(line + "\n")


def git_tree_evidence(cwd: str, expect_git: bool) -> tuple[str, str, int]:
    """Return (full_sha_or_dash, tree_sha_or_dash, dirty_int). Fails closed to dirty=1 on git errors."""
    try:
        r_sha = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return "-", "-", 1
    if r_sha.returncode != 0:
        # Unresolved HEAD inside a git repo (or when HEAD check fails unexpectedly) MUST report dirty=1.
        return "-", "-", (1 if expect_git else 0)
    sha = r_sha.stdout.strip()
    try:
        r_tree = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--verify", "HEAD^{tree}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        r_st = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain=v1", "--untracked-files=all"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        return sha, "-", 1
    tree = r_tree.stdout.strip() if r_tree.returncode == 0 else "-"
    if r_tree.returncode != 0 or r_st.returncode != 0:
        return sha, tree, 1
    dirty = 1 if r_st.stdout.strip() else 0
    return sha, tree, dirty


def pg_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_group(pgid: int, proc_obj: subprocess.Popen | None = None, grace: float = 5.0) -> None:
    if pgid <= 0:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc_obj is not None:
            proc_obj.poll()
        if not pg_alive(pgid):
            break
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if proc_obj is not None:
        try:
            proc_obj.wait(timeout=1.0)
        except Exception:
            pass


lock_fds: list[int] = []


def release_locks() -> None:
    while lock_fds:
        fd = lock_fds.pop()
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


append_log(f"{ts()} queued {label} pid={os.getpid()} scope={scope} cwd={work_cwd}")

wait_deadline = time.monotonic() + wait_timeout
acquired = True


def _on_wait_signal(signum, _frame):
    release_locks()
    sys.exit(128 + signum)


signal.signal(signal.SIGINT, _on_wait_signal)
signal.signal(signal.SIGTERM, _on_wait_signal)
signal.signal(signal.SIGHUP, _on_wait_signal)

failed_lock_path = ""
for lp in lock_paths:
    fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
    got_one = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got_one = True
            break
        except BlockingIOError:
            if time.monotonic() >= wait_deadline:
                break
            time.sleep(0.05)
    if not got_one:
        try:
            os.close(fd)
        except OSError:
            pass
        failed_lock_path = lp
        acquired = False
        break
    lock_fds.append(fd)

if not acquired:
    release_locks()
    msg = f"[heavy-lock] WAIT_TIMEOUT after {wait_timeout}s waiting for {failed_lock_path}\n"
    sys.stderr.write(msg)
    append_log(f"{ts()} timeout {label} rc=124 wait={wait_timeout}s cwd={work_cwd}")
    sys.exit(124)

# Lock(s) acquired: capture authoritative post-lock tree evidence.
start_sha, start_tree, start_dirty = git_tree_evidence(work_cwd, in_git_repo)
t0 = time.monotonic()
append_log(f"{ts()} start  {label} pid={os.getpid()} sha={start_sha} tree={start_tree} dirty={start_dirty} out={out_log}")

proc = None
pgid = 0
received_signal = 0
in_spawn = False
pending_signal = 0


def _abort_on_signal(signum: int) -> None:
    if pgid > 0:
        terminate_group(pgid, proc, grace=2.0)
    end_sha, end_tree, end_dirty = git_tree_evidence(work_cwd, in_git_repo)
    final_dirty = 1 if (start_dirty or end_dirty or start_sha != end_sha or start_tree != end_tree) else 0
    dur = time.monotonic() - t0
    append_log(
        f"{ts()} end    {label} rc={128 + signum} dur={dur:.1f}s sha={start_sha} tree={start_tree} dirty={final_dirty} out={out_log}"
    )
    release_locks()
    sys.exit(128 + signum)


def on_run_signal(signum, _frame):
    global received_signal, pending_signal
    if not received_signal:
        received_signal = signum
    if in_spawn:
        # Defer teardown until Popen finishes and pgid is registered so a spawned child can NEVER outlive the lock!
        if not pending_signal:
            pending_signal = signum
        return
    _abort_on_signal(signum)


signal.signal(signal.SIGINT, on_run_signal)
signal.signal(signal.SIGTERM, on_run_signal)
signal.signal(signal.SIGHUP, on_run_signal)

rc = 1
timed_out = False
try:
    with open(out_log, "wb") as out_f:
        in_spawn = True
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
            pgid = proc.pid
        finally:
            in_spawn = False
        if pending_signal:
            _abort_on_signal(pending_signal)
        assert proc.stdout is not None
        out_fd = proc.stdout.fileno()
        os.set_blocking(out_fd, False)

        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ)
        deadline = (t0 + run_timeout) if run_timeout > 0 else None

        try:
            while True:
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        timed_out = True
                        break
                    poll_s = min(rem, 0.25)
                else:
                    poll_s = 0.25

                events = sel.select(timeout=poll_s)
                eof = False
                if events:
                    while True:
                        try:
                            chunk = os.read(out_fd, 65536)
                        except BlockingIOError:
                            break
                        except OSError as exc:
                            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                                break
                            eof = True
                            break
                        if not chunk:
                            eof = True
                            break
                        out_f.write(chunk)
                        out_f.flush()
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                        if deadline is not None and time.monotonic() >= deadline:
                            timed_out = True
                            break
                if timed_out or eof:
                    break
                if proc.poll() is not None:
                    # Leader exited; drain any immediately buffered bytes non-blockingly and stop
                    # (never block waiting on an orphaned grandchild holding stdout open).
                    while True:
                        try:
                            chunk = os.read(out_fd, 65536)
                        except BlockingIOError:
                            break
                        except OSError:
                            break
                        if not chunk:
                            break
                        out_f.write(chunk)
                        sys.stdout.buffer.write(chunk)
                    out_f.flush()
                    sys.stdout.buffer.flush()
                    break
        finally:
            sel.close()

        if timed_out:
            terminate_group(pgid, proc, grace=5.0)
            rc = 124
            msg = f"\n[heavy-lock] TIMEOUT after {run_timeout}s; killed process group {pgid}\n".encode()
            out_f.write(msg)
            out_f.flush()
            sys.stderr.buffer.write(msg)
            sys.stderr.buffer.flush()
        else:
            # Wait boundedly for leader if stdout closed before leader exited.
            if proc.poll() is None:
                rem = (deadline - time.monotonic()) if deadline is not None else None
                try:
                    proc.wait(timeout=max(0.1, rem) if rem is not None else None)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    terminate_group(pgid, proc, grace=5.0)
                    rc = 124
                    msg = f"\n[heavy-lock] TIMEOUT after {run_timeout}s waiting for exit; killed process group {pgid}\n".encode()
                    out_f.write(msg)
                    out_f.flush()
                    sys.stderr.buffer.write(msg)
                    sys.stderr.buffer.flush()
            if not timed_out:
                rc = proc.returncode if proc.returncode is not None else 1
                # Clean up any surviving orphaned descendants in the job's process group.
                if pg_alive(pgid):
                    terminate_group(pgid, proc, grace=2.0)
finally:
    if pgid > 0 and pg_alive(pgid):
        terminate_group(pgid, proc, grace=2.0)
    end_sha, end_tree, end_dirty = git_tree_evidence(work_cwd, in_git_repo)
    final_dirty = 1 if (start_dirty or end_dirty or start_sha != end_sha or start_tree != end_tree) else 0
    dur = time.monotonic() - t0
    if not received_signal:
        append_log(
            f"{ts()} end    {label} rc={rc} dur={dur:.1f}s sha={start_sha} tree={start_tree} dirty={final_dirty} out={out_log}"
        )
    release_locks()

sys.exit(rc)
PY
