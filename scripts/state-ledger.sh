#!/usr/bin/env bash
# Cross-platform (macOS + Linux, Bash 3.2+ safe) bounded rolling coordinator state ledger for `conductor` v2.
# Prevents long-session Context Rot and lossy auto-compaction amnesia by keeping a
# bounded (<=120 lines) disk-backed ledger in `<git-common-dir>/conductor/state.md`
# and mechanically auditing it against live git/worktree/tmux/heavy-log ground truth.
#
# Subcommands:
#   path             [--repo <dir>]
#   archive-path     [--repo <dir>]
#   init             [--repo <dir>] [--project <slug>] [--force]
#   recite           [--repo <dir>] [--max-lines <N>]
#   audit            [--repo <dir>] [--max-lines <N>] [--strict-pareto]
#   checkpoint-check [--repo <dir>] [--max-lines <N>] [--strict-pareto] [--rotate]
#   rotation-status  [--repo <dir>] [--transcript <path>]
#   status           [--repo <dir>] [--max-lines <N>]

set -euo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname -- "$0")" && pwd -P)"
WATCH_PY="$SCRIPT_DIR/watch-lanes.py"

die() { echo "ERROR: $*" >&2; exit 2; }

check_recursion_depth() {
  case "${ORCHESTRATOR_DEPTH-}" in
    ""|0) ;;
    *)
      echo "BLOCKED: ORCHESTRATOR_DEPTH=${ORCHESTRATOR_DEPTH} (only empty or 0 allowed). Leaf workers/reviewers may not initialize or overwrite coordinator state." >&2
      exit 77
      ;;
  esac
}

resolve_common_dir() {
  local repo="${1:-.}"
  local raw
  raw="$(git -C "$repo" rev-parse --git-common-dir 2>/dev/null || true)"
  [[ -n "$raw" ]] || die "not inside a git repository: $repo"
  if [[ "$raw" == /* ]]; then
    (cd -P -- "$raw" && pwd -P)
  else
    (cd -P -- "$repo/$raw" && pwd -P)
  fi
}

resolve_main_root() {
  local common_dir="$1"
  local parent
  parent="$(dirname -- "$common_dir")"
  if [[ "$(basename -- "$common_dir")" == ".git" && -d "$parent" ]]; then
    (cd -P -- "$parent" && pwd -P)
  else
    git -C "$common_dir" rev-parse --show-toplevel 2>/dev/null || echo "$parent"
  fi
}

default_branch_and_sha() {
  local repo="$1"
  local ref sha
  for ref in refs/heads/main refs/heads/master; do
    if sha="$(git -C "$repo" rev-parse --verify "$ref" 2>/dev/null)"; then
      echo "${ref#refs/heads/} $sha"
      return 0
    fi
  done
  sha="$(git -C "$repo" rev-parse --verify HEAD 2>/dev/null || echo NONE)"
  local cur
  cur="$(git -C "$repo" rev-parse --abbrev-ref HEAD 2>/dev/null || echo HEAD)"
  echo "$cur $sha"
}

read_slug() {
  local common_dir="$1" repo="$2"
  local cfg="$common_dir/conductor/config.json"
  python3 -I -B - "$SCRIPT_DIR" "$cfg" "$repo" <<'PY'
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

cfg_path = Path(sys.argv[2])
repo = sys.argv[3]
default_slug = cl.sanitize_slug(os.path.basename(os.path.realpath(repo)))
cfg = cl.load_config(cfg_path, default_slug=default_slug, strict=False)
print(cfg["project_slug"] or default_slug)
PY
}

cmd="${1:-}"
[[ -n "$cmd" ]] || die "usage: $0 <path|archive-path|init|recite|audit|checkpoint-check|rotation-status|status> [options]"
shift

REPO="."
PROJECT=""
FORCE=0
MAX_LINES=120
STRICT_PARETO=0
ROTATE_CHECK=0
TRANSCRIPT_PATH=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="${2:?missing --repo value}"; shift 2 ;;
    --project) PROJECT="${2:?missing --project value}"; shift 2 ;;
    --force) FORCE=1; shift ;;
    --max-lines) MAX_LINES="${2:?missing --max-lines value}"; shift 2 ;;
    --strict-pareto) STRICT_PARETO=1; shift ;;
    --rotate) ROTATE_CHECK=1; shift ;;
    --transcript) TRANSCRIPT_PATH="${2:?missing --transcript value}"; shift 2 ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
    *) die "unknown argument: $1" ;;
  esac
done

case "$MAX_LINES" in
  ''|*[!0-9]*) die "--max-lines must be a positive integer" ;;
esac

COMMON_DIR="$(resolve_common_dir "$REPO")"
MAIN_ROOT="$(resolve_main_root "$COMMON_DIR")"
STATE_DIR="$COMMON_DIR/conductor"
STATE_FILE="$STATE_DIR/state.md"
ARCHIVE_FILE="$STATE_DIR/archive.md"

case "$cmd" in
  path)
    echo "$STATE_FILE"
    ;;

  archive-path)
    echo "$ARCHIVE_FILE"
    ;;

  init)
    check_recursion_depth
    python3 -I -B "$SCRIPT_DIR/conductor_lib.py" check-epoch "$STATE_DIR/config.json" || exit $?
    mkdir -p "$STATE_DIR"
    if [[ -f "$STATE_FILE" && "$FORCE" -ne 1 ]]; then
      echo "EXISTS $STATE_FILE"
      exit 0
    fi
    if [[ -z "$PROJECT" ]]; then
      PROJECT="$(read_slug "$COMMON_DIR" "$MAIN_ROOT")"
    fi
    read -r DEF_BRANCH DEF_SHA < <(default_branch_and_sha "$REPO")
    NOW_UTC="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
    SHORT_SHA="${DEF_SHA:0:12}"
    # Honest initialization: never fabricate north-star or Pareto verification timestamps.
    cat >"$STATE_FILE" <<EOF
<!-- conductor-state v1 | keep <= ${MAX_LINES} lines; move retired rows to archive.md -->
project: ${PROJECT}
main_branch: ${DEF_BRANCH}
main_sha: ${SHORT_SHA}
updated_at: ${NOW_UTC}
north_star_sha: UNVERIFIED
north_star_verified_at: NEVER
pareto_audit_at: NEVER

## 1. North Star & Active User Rulings
- Goal: <concise current objective & acceptance bar>
- User rulings (dated): <key preferences, communication rules, non-obvious boundaries not in AGENTS.md>

## 2. Settled Decisions & Why-Not-X
| Date | Decision | Rejected Alternative & Why | Pointer |
|---|---|---|---|

## 3. Active Lanes & Exact Pointers
| Lane | Vendor / Session | Worktree & Branch | Base SHA | Phase | Review Session | Pointer |
|---|---|---|---|---|---|---|

## 4. Blockers, Legacy Debt & Next Queue
- Blockers: none
- Legacy / Dual-Track to delete: none
- Next queue: <ordered next slices>

## 5. Last Verified Ground Truth
- \`${DEF_BRANCH}\`: \`${SHORT_SHA}\` (initialized ${NOW_UTC})
- Deployed / Live target: <status>
- Latest benchmark / eval: <unverified>

## 6. In-Flight & Re-arm
- In-flight background tasks: none
- Active tmux workers: none
- Re-arm watcher: none
EOF
    echo "INITIALIZED $STATE_FILE"
    ;;

  recite)
    if [[ ! -f "$STATE_FILE" ]]; then
      echo "MISSING $STATE_FILE (run: state-ledger.sh init)" >&2
      exit 1
    fi
    cat "$STATE_FILE"
    LINE_COUNT="$(wc -l < "$STATE_FILE" | tr -d ' ')"
    echo ""
    if [[ "$LINE_COUNT" -gt "$MAX_LINES" ]]; then
      echo "[LEDGER_BUDGET_WARNING] lines=${LINE_COUNT}/${MAX_LINES} — prune retired items into $ARCHIVE_FILE" >&2
    else
      echo "[LEDGER_OK] lines=${LINE_COUNT}/${MAX_LINES} path=$STATE_FILE"
    fi
    ;;

  rotation-status)
    python3 -I -B - "$TRANSCRIPT_PATH" <<'PY'
import json, os, pathlib, sys

tpath_arg = sys.argv[1].strip()
conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
candidates = []
if tpath_arg:
    candidates.append(pathlib.Path(tpath_arg))
elif conv_id:
    home = pathlib.Path.home()
    candidates.extend([
        home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
        home / ".gemini" / "antigravity" / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
    ])

tfile = next((p for p in candidates if p.is_file()), None)
if tfile is None:
    print("ROTATION_STATUS=UNKNOWN compactions=0 lines=0 bytes=0 reason=no_transcript")
    sys.exit(0)

size_b = tfile.stat().st_size
lines = 0
compactions = 0
last_compact_at = "NONE"
with tfile.open("r", encoding="utf-8", errors="replace") as fh:
    for ln in fh:
        lines += 1
        s = ln.strip()
        if not s:
            continue
        is_compact = False
        ts = ""
        if s.startswith("{"):
            try:
                obj = json.loads(s)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                ev_type = str(obj.get("type", "")).upper()
                ev_role = str(obj.get("role", "")).lower()
                if ev_type in ("CHECKPOINT", "COMPACTION"):
                    is_compact = True
                    ts = str(obj.get("created_at") or "")
                elif ev_type == "USER" or ev_role == "user":
                    txt = str(obj.get("text") or obj.get("content") or "").lstrip()
                    if txt.startswith("<CONTEXT_SUMMARY>"):
                        is_compact = True
                        ts = str(obj.get("created_at") or "")
        elif s.startswith("<CONTEXT_SUMMARY>"):
            is_compact = True
        if is_compact:
            compactions += 1
            if ts:
                last_compact_at = ts

if compactions >= 2:
    status = "ROTATE_NOW"
elif compactions >= 1:
    status = "ROTATE_SOON"
else:
    status = "OK"
print(f"ROTATION_STATUS={status} compactions={compactions} last_compact_at={last_compact_at} lines={lines} bytes={size_b} path={tfile}")
PY
    ;;

  audit|checkpoint-check|status)
    read -r DEF_BRANCH DEF_SHA < <(default_branch_and_sha "$REPO")
    SLUG="$(read_slug "$COMMON_DIR" "$MAIN_ROOT")"
    python3 -I -B - "$SCRIPT_DIR" "$cmd" "$STATE_FILE" "$ARCHIVE_FILE" "$COMMON_DIR" "$MAIN_ROOT" "$DEF_BRANCH" "$DEF_SHA" "$SLUG" "$MAX_LINES" "$STRICT_PARETO" "$WATCH_PY" "$ROTATE_CHECK" <<'PY'
import fcntl, importlib.util, json, os, re, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path

script_dir = sys.argv[1]
sys.path.insert(0, script_dir)
import conductor_lib as cl

mode, state_path_s, archive_path_s, common_dir_s, main_root_s, def_branch, def_sha, slug, max_lines_s, strict_pareto_s, watch_py_s, rotate_check_s = sys.argv[2:14]
strict_pareto = strict_pareto_s == "1"
rotate_check = rotate_check_s == "1"
state_path = Path(state_path_s)
archive_path = Path(archive_path_s)
common_dir = Path(common_dir_s)
main_root = Path(main_root_s)
max_lines = int(max_lines_s)
watch_py = Path(watch_py_s)

drifts = []
pareto_warnings = []

cfg_path = common_dir / "conductor" / "config.json"
try:
    cfg = cl.load_config(cfg_path, default_slug=slug, strict=True)
except ValueError as exc:
    if os.environ.get("CONDUCTOR_EPOCH", "").strip():
        sys.stderr.write(f"BLOCKED: cannot verify CONDUCTOR_EPOCH: {exc}\n")
        sys.exit(77)
    drifts.append(f"CONFIG_ERROR: {cl.sanitize_single_line(str(exc), 160)}")
    cfg = cl.default_config(slug)
else:
    ok_epoch, err_epoch = cl.check_epoch_fence(cfg_path)
    if not ok_epoch:
        sys.stderr.write(err_epoch + "\n")
        sys.exit(77)

slug = cl.sanitize_single_line(cfg.get("project_slug") or slug, 40)
coord_session = cl.sanitize_single_line(cfg.get("coordinator_session") or f"conductor-{slug}", 64)
coord_vendor = cl.sanitize_single_line(cfg.get("coordinator_vendor") or "unknown", 24) or "unknown"
heavy_lock_cmd = cl.sanitize_single_line(cfg.get("heavy_lock_cmd") or "", 120)
specialists = {cl.sanitize_single_line(str(x), 64) for x in (cfg.get("specialists") or []) if str(x).strip()}


def run(cmd, cwd=None, timeout=8):
    try:
        env = None
        if cmd and cmd[0] == "git":
            env = dict(os.environ)
            env["GIT_OPTIONAL_LOCKS"] = "0"
        r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError as e:
        return 127, "", str(e)
    except Exception as e:
        return 1, "", str(e)


# 1. Inspect worktrees via git worktree list --porcelain (fail loudly on git errors)
rc_wt, wt_out, wt_err = run(["git", "-C", str(main_root), "worktree", "list", "--porcelain"])
worktrees = []
if rc_wt != 0:
    drifts.append(f"GIT_WORKTREE_LIST_ERROR: {cl.sanitize_single_line(wt_err or f'rc={rc_wt}', 120)}")
else:
    cur = {}
    for line in wt_out.splitlines() + [""]:
        if not line.strip():
            if cur.get("worktree"):
                worktrees.append(cur)
            cur = {}
            continue
        k, _, v = line.partition(" ")
        cur[k] = v.strip()

main_real = os.path.realpath(str(main_root))
wt_root_real = os.path.realpath(str(main_root / ".worktrees"))
wt_summaries = []
owned_wts = []
for wt in worktrees:
    p = wt.get("worktree", "")
    p_real = os.path.realpath(p) if p else ""
    head = cl.sanitize_single_line(wt.get("HEAD", "")[:12], 16)
    branch = cl.sanitize_single_line(wt.get("branch", "").replace("refs/heads/", "") or "(detached)", 64)
    rc_st, st_out, st_err = run(["git", "-C", p, "status", "--porcelain"])
    if rc_st != 0:
        dirty = "ERR"
        drifts.append(f"GIT_STATUS_ERROR: {cl.sanitize_single_line(p, 80)} ({cl.sanitize_single_line(st_err or f'rc={rc_st}', 80)})")
    else:
        dirty = len([l for l in st_out.splitlines() if l.strip()])
    is_main = p_real == main_real
    is_owned = p_real.startswith(wt_root_real + os.sep)
    label = os.path.basename(p)
    if not is_main and not is_owned:
        parent = os.path.basename(os.path.dirname(p))
        label = f"{parent}/{label}" if parent else label
    label = cl.sanitize_single_line(label, 64)
    info = {
        "path": p, "name": label, "branch": branch, "head": head,
        "dirty": dirty, "is_main": is_main, "is_owned": is_owned,
    }
    wt_summaries.append(info)
    if is_owned:
        owned_wts.append(info)

# 2. Inspect ledger file
ledger_exists = state_path.is_file()
ledger_text = ""
line_count = 0
recorded_sha = ""
updated_at = ""
north_star_sha = ""
north_star_verified_at = ""
pareto_audit_at = ""
legacy_debt_lines = 0


def parse_iso_utc(ts):
    if not ts or ts.upper() in ("NEVER", "NONE", "UNVERIFIED"):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


now_utc = datetime.now(timezone.utc)
if not ledger_exists:
    drifts.append(f"MISSING_LEDGER: {state_path}")
else:
    ledger_text = state_path.read_text(encoding="utf-8", errors="replace")
    line_count = len(ledger_text.splitlines())
    if line_count == 0:
        drifts.append("EMPTY_LEDGER")
    if line_count > max_lines:
        drifts.append(f"OVER_BUDGET: {line_count} lines > {max_lines} (archive retired items to {archive_path})")
    m = re.search(r"^main_sha:\s*([0-9a-fA-F]{7,40})\b", ledger_text, re.M)
    if m:
        recorded_sha = m.group(1).lower()
    else:
        drifts.append("MISSING_OR_INVALID_MAIN_SHA: header must contain `main_sha: <7+ hex>`")
    u = re.search(r"^updated_at:\s*(\S+)", ledger_text, re.M)
    if u:
        updated_at = cl.sanitize_single_line(u.group(1), 40)
    ns_raw_m = re.search(r"^north_star_sha:\s*(\S+)", ledger_text, re.M)
    ns_raw = ns_raw_m.group(1).strip() if ns_raw_m else ""
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", ns_raw):
        north_star_sha = ns_raw.lower()
    ns_t = re.search(r"^north_star_verified_at:\s*(\S+)", ledger_text, re.M)
    if ns_t:
        north_star_verified_at = cl.sanitize_single_line(ns_t.group(1), 40)
    pa_t = re.search(r"^pareto_audit_at:\s*(\S+)", ledger_text, re.M)
    if pa_t:
        pareto_audit_at = cl.sanitize_single_line(pa_t.group(1), 40)

    if def_sha != "NONE" and recorded_sha:
        if not def_sha.lower().startswith(recorded_sha):
            drifts.append(f"MAIN_DRIFT: recorded={recorded_sha} live={def_sha[:12]} ({def_branch})")

    # North-Star & Pareto drift check (verify ancestry explicitly so divergent SHAs never look fresh).
    commits_since_ns = None
    if def_sha != "NONE" and north_star_sha:
        rc_anc, _, _ = run(["git", "-C", str(main_root), "merge-base", "--is-ancestor", north_star_sha, def_sha])
        if rc_anc == 1:
            pareto_warnings.append(
                f"NORTH_STAR_DIVERGED: {north_star_sha[:12]} is not an ancestor of {def_branch} ({def_sha[:12]}) — re-verify on current {def_branch}"
            )
        elif rc_anc != 0:
            pareto_warnings.append(
                f"INVALID_NORTH_STAR_SHA: {north_star_sha} not found in {def_branch} history"
            )
        else:
            rc_c, cnt_out, _ = run(["git", "-C", str(main_root), "rev-list", "--count", f"{north_star_sha}..{def_sha}"])
            if rc_c != 0 or not cnt_out.isdigit():
                pareto_warnings.append(
                    f"INVALID_NORTH_STAR_SHA: {north_star_sha} rev-list failed on {def_branch}"
                )
            else:
                commits_since_ns = int(cnt_out)
                if commits_since_ns >= 3:
                    pareto_warnings.append(
                        f"NORTH_STAR_STALE: {commits_since_ns} commits on {def_branch} since north_star_sha={north_star_sha[:12]} — run real end-to-end north-star verification before next slice"
                    )
    elif ledger_exists:
        pareto_warnings.append(
            "NORTH_STAR_UNVERIFIED: record a verified commit SHA in `north_star_sha` and UTC timestamp in `north_star_verified_at`"
        )

    ns_dt = parse_iso_utc(north_star_verified_at)
    if ns_dt is not None:
        age_h = (now_utc - ns_dt).total_seconds() / 3600.0
        if age_h >= 4.0 and (commits_since_ns is None or commits_since_ns > 0):
            pareto_warnings.append(
                f"NORTH_STAR_AGE: {age_h:.1f}h since last real end-to-end check ({north_star_verified_at})"
            )
    elif ledger_exists and north_star_sha:
        pareto_warnings.append("MISSING_NORTH_STAR_HEADER: set valid UTC ISO timestamp in `north_star_verified_at`")

    pa_dt = parse_iso_utc(pareto_audit_at)
    if pa_dt is not None:
        pa_h = (now_utc - pa_dt).total_seconds() / 3600.0
        if pa_h >= 4.0 and (commits_since_ns is None or commits_since_ns >= 2):
            pareto_warnings.append(
                f"PARETO_AUDIT_OVERDUE: {pa_h:.1f}h since last architecture & legacy-retirement audit ({pareto_audit_at})"
            )
    elif ledger_exists:
        pareto_warnings.append("PARETO_AUDIT_UNVERIFIED: record UTC ISO timestamp in `pareto_audit_at` after architecture/legacy audit")

    for line in ledger_text.splitlines():
        if re.match(r"^\s*-\s+\*\*\[LEGACY\]", line):
            legacy_debt_lines += 1

    # Check active repo-local .worktrees/* lanes are mentioned in ledger (exact token boundary, not substring)
    for wt in owned_wts:
        tokens = [wt["name"]]
        if wt["branch"] and wt["branch"] != "(detached)":
            tokens.append(wt["branch"])
        matched = False
        for tok in tokens:
            if tok and re.search(rf"(?<![A-Za-z0-9._-]){re.escape(tok)}(?![A-Za-z0-9._-])", ledger_text):
                matched = True
                break
        if not matched:
            drifts.append(f"UNTRACKED_WORKTREE: {wt['name']} (branch={wt['branch']}, head={wt['head']})")

# 3. Active project-scoped tmux sessions ONLY (exact membership via conductor_lib!)
rc_t, tmux_out, tmux_err = run(["tmux", "list-sessions", "-F", "#{session_name}"])
tmux_sessions = []
tmux_roles = {}
err_l = tmux_err.lower()
no_tmux_server = (
    rc_t == 127
    or "no server running" in err_l
    or "no sessions" in err_l
    or ("error connecting to" in err_l and "no such file or directory" in err_l)
)
if rc_t != 0 and not no_tmux_server:
    drifts.append(f"TMUX_LIST_ERROR: {cl.sanitize_single_line(tmux_err or f'rc={rc_t}', 120)}")
elif rc_t == 0 and tmux_out:
    all_sess = [s.strip() for s in tmux_out.splitlines() if s.strip()]
    for s in all_sess:
        coord_env = None
        # Only inspect tmux env for candidate suffixed names to avoid N*tmux calls on unrelated sessions.
        if cl.needs_coordinator_env_check(s, slug, coord_session, specialists):
            rc_e, env_out, _ = run(["tmux", "show-environment", "-t", f"={s}", "CONDUCTOR_COORDINATOR"])
            if rc_e == 0 and "=" in env_out:
                coord_env = env_out.split("=", 1)[1].strip()
        role = cl.classify_project_session(
            s,
            slug=slug,
            coord_session=coord_session,
            specialists=specialists,
            env_coordinator=coord_env,
        )
        if role is not None:
            tmux_sessions.append(s)
            tmux_roles[s] = role

# 4. Authoritative heavy.log tail (honor heavy_lock_cmd; warn only if BOTH logs recently active within 24h of NOW)
conductor_hlog = common_dir / "conductor" / "heavy.log"
runtime_hlog = main_root / ".runtime" / "heavy.log"
heavy_tail = []
heavy_src = ""
dual_heavy_warn = ""
if heavy_lock_cmd and heavy_lock_cmd != "heavy-lock.sh":
    pref_order = [runtime_hlog, conductor_hlog]
else:
    pref_order = [conductor_hlog, runtime_hlog]
existing_hlogs = [p for p in pref_order if p.is_file()]
if len(existing_hlogs) == 2:
    now_ts = time.time()
    m0 = existing_hlogs[0].stat().st_mtime
    m1 = existing_hlogs[1].stat().st_mtime
    if (now_ts - m0) < 86400 and (now_ts - m1) < 86400:
        dual_heavy_warn = (
            f"DUAL_HEAVY_LOGS: both {existing_hlogs[0]} and {existing_hlogs[1]} active within 24h; "
            "declare single heavy_lock_cmd in config.json"
        )
if existing_hlogs:
    chosen = existing_hlogs[0]
    if not heavy_lock_cmd and len(existing_hlogs) == 2:
        chosen = max(existing_hlogs, key=lambda p: p.stat().st_mtime)
    heavy_src = cl.sanitize_single_line(str(chosen), 120)
    heavy_tail = [
        cl.sanitize_single_line(ln, 140)
        for ln in chosen.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
    ]

# 5. Rotation-specific fail-closed checks (evaluated BEFORE status & DRIFT_ITEMS output!)
if mode == "checkpoint-check" and rotate_check:
    lock_candidates = [common_dir / "conductor" / "watch.lock"]
    rt_dir = main_root / ".runtime"
    if rt_dir.is_dir():
        lock_candidates.extend(sorted(rt_dir.glob("*/watch.lock")))
    seen_locks = set()
    for wl in lock_candidates:
        if not wl.is_file():
            continue
        try:
            wl_real = wl.resolve()
        except OSError:
            wl_real = wl
        if wl_real in seen_locks:
            continue
        seen_locks.add(wl_real)
        try:
            with open(wl, "r+", encoding="utf-8") as lf:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    lf.seek(0)
                    raw_wl = lf.read()
                    mp = re.search(r"\bpid=(\d+)\b", raw_wl) or re.search(r"^\s*(\d+)\s*$", raw_wl)
                    wpid = mp.group(1) if mp else "unknown"
                    drifts.append(
                        f"WATCHER_STILL_RUNNING: stop watch-lanes.py pid={wpid} (lock={wl}) via --stop before rotation"
                    )
        except OSError as exc:
            drifts.append(f"WATCHER_LOCK_UNREADABLE: {wl}: {cl.sanitize_single_line(str(exc), 80)}")
    if ledger_exists and not re.search(r"^##\s+6\.\s+In-Flight", ledger_text, re.M):
        drifts.append("MISSING_INFLIGHT_SECTION: state.md must include `## 6. In-Flight & Re-arm` before rotation")
    # Real active-review and merge-in-progress detection via shared kernel flock probe
    drifts.extend(cl.probe_active_operations(common_dir))

if not ledger_exists:
    status = "MISSING"
elif any(d.startswith("OVER_BUDGET") for d in drifts) and len(drifts) == 1:
    status = "OVER_BUDGET"
elif drifts:
    status = "DRIFT"
else:
    status = "OK"

pareto_status = "STALE" if pareto_warnings else "OK"

def probe_rsi():
    rsi_home_env = os.environ.get("CONDUCTOR_RSI_HOME")
    rsi_home = (Path.home() / ".agents" / "rsi") if rsi_home_env is None else (Path(rsi_home_env) if rsi_home_env.strip() else None)
    rsi_py = (rsi_home / "rsi.py") if rsi_home is not None else None
    rsi_reg = (rsi_home / "registry.json") if rsi_home is not None else None
    if rsi_py is None or rsi_reg is None or not rsi_py.is_file() or not rsi_reg.is_file():
        return None
    try:
        reg_data = json.loads(rsi_reg.read_text(encoding="utf-8"))
        matched_proj = next(
            (
                k
                for k, v in (reg_data.get("projects") or {}).items()
                if Path(str(v.get("path") if isinstance(v, dict) else v)).resolve() == main_root.resolve()
            ),
            None,
        )
    except Exception:
        return None
    if not matched_proj:
        return None
    rc_rsi, out_rsi, _ = run([sys.executable, "-I", "-B", str(rsi_py), "--home", str(rsi_home), "should-run"], timeout=5)
    if rc_rsi != 0 or not out_rsi:
        return None
    try:
        rj = json.loads(out_rsi)
        if not isinstance(rj, dict) or rj.get("should_run") is not True:
            return None
        raw_anoms = rj.get("anomalies")
        anoms_list = [cl.sanitize_single_line(str(a), 80) for a in raw_anoms if a is not None] if isinstance(raw_anoms, list) else []
        raw_slices = rj.get("per_project_slices")
        slices_obj = raw_slices if isinstance(raw_slices, dict) else {}
        return {
            "reason": cl.sanitize_single_line(str(rj.get("reason") or "unknown"), 60),
            "slices": cl.sanitize_single_line(json.dumps(slices_obj, separators=(",", ":")), 120),
            "anomalies": anoms_list,
        }
    except Exception:
        return None

if mode == "status":
    # Single-page, read-only derived overview (guaranteed <= 40 physical lines, zero second source of truth).
    classify_fn = None
    if watch_py.is_file():
        try:
            spec = importlib.util.spec_from_file_location("watch_lanes_status", str(watch_py))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                classify_fn = getattr(mod, "classify_tmux_pane", None)
        except Exception:
            classify_fn = None

    raw_lines = []
    raw_lines.append(f"=== Conductor Status: project={slug} coord={coord_session} ({coord_vendor}) ===")
    # Surface unified RSI + rotation red lights at line 2 (above 40-line cap); silent when healthy.
    red_lights = []
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip():
        rc_rot, out_rot, _ = run(["bash", str(Path(script_dir) / "state-ledger.sh"), "rotation-status", "--repo", str(main_root)], timeout=5)
        if rc_rot == 0 and out_rot:
            m_rot = re.search(r"ROTATION_STATUS=(ROTATE_SOON|ROTATE_NOW)\b(?:.*?compactions=(\d+))?", out_rot)
            if m_rot:
                red_lights.append(f"{m_rot.group(1)}(compactions={m_rot.group(2) or '?'})")
    rsi_info = probe_rsi()
    if rsi_info and rsi_info["anomalies"]:
        red_lights.append("RSI:" + ",".join(rsi_info["anomalies"][:4]))
    if red_lights:
        raw_lines.append("RED_LIGHTS: " + " | ".join(red_lights))
    raw_lines.append(
        f"main={cl.sanitize_single_line(def_branch, 32)}@{def_sha[:12]} (recorded={recorded_sha or 'NONE'}) | ledger={status} ({line_count}/{max_lines}) | pareto={pareto_status} (legacy={legacy_debt_lines})"
    )
    raw_lines.append(
        f"north_star={north_star_sha[:12] if north_star_sha else 'UNVERIFIED'}@{north_star_verified_at or 'NEVER'} | heavy_serializer={heavy_lock_cmd or 'heavy-lock.sh'}"
    )
    raw_lines.append("Sessions:")
    if not tmux_sessions:
        raw_lines.append("  (none matching project slug)")
    else:
        for s in tmux_sessions[:8]:
            role = tmux_roles.get(s, "WORKER")
            st_lbl = "UNKNOWN"
            _, p_cmd, _ = run(["tmux", "display-message", "-p", "-t", f"={s}:", "#{pane_current_command}"])
            rc_c, cap_out, _ = run(["tmux", "capture-pane", "-t", f"={s}:", "-p", "-S", "-35"])
            if rc_c == 0 and classify_fn is not None:
                info = classify_fn(cap_out, pane_command=p_cmd)
                st_lbl = f"{info.get('state', 'UNKNOWN')}/{info.get('vendor', 'unknown')}"
            p_cmd_s = cl.sanitize_single_line(p_cmd or "-", 24)
            raw_lines.append(f"  [{role:<6}] {cl.sanitize_single_line(s, 24):<24} state={st_lbl:<20} cmd={p_cmd_s}")
    raw_lines.append("Worktrees:")
    for wt in wt_summaries[:8]:
        tag = "MAIN" if wt["is_main"] else ("LINK" if wt["is_owned"] else "EXT")
        raw_lines.append(f"  [{tag:<4}] {wt['name']:<30} {wt['branch']:<26} {wt['head']} dirty={wt['dirty']}")
    raw_lines.append(f"Heavy ({heavy_src or 'none'}):")
    if heavy_tail:
        for ln in heavy_tail[-2:]:
            raw_lines.append(f"  {ln[:110]}")
    else:
        raw_lines.append("  (no heavy log entries)")
    if dual_heavy_warn:
        raw_lines.append(f"  WARN: {cl.sanitize_single_line(dual_heavy_warn, 110)}")
    if ledger_text:
        in_sec3 = False
        lane_rows = []
        for ln in ledger_text.splitlines():
            if ln.startswith("## 3."):
                in_sec3 = True
                continue
            if in_sec3 and ln.startswith("## "):
                break
            if in_sec3 and ln.startswith("|") and not re.match(r"^\|\s*-", ln) and not ln.startswith("| Lane"):
                cols = [cl.sanitize_single_line(c, 40) for c in ln.strip("|").split("|")]
                if len(cols) >= 5:
                    lane_rows.append(f"  - {cols[0][:24]} | {cols[1][:18]} | {cols[4][:36]}")
        if lane_rows:
            raw_lines.append("Lanes (from state.md):")
            raw_lines.extend(lane_rows[:6])
    if drifts or pareto_warnings:
        raw_lines.append("Alerts:")
        for d in drifts[:4]:
            raw_lines.append(f"  [DRIFT] {cl.sanitize_single_line(d, 100)}")
        for w in pareto_warnings[:3]:
            raw_lines.append(f"  [PARETO] {cl.sanitize_single_line(w, 100)}")

    # Flatten to physical lines and enforce hard <= 40 physical lines cap.
    phys = [cl.sanitize_single_line(ln, 200) for ln in "\n".join(raw_lines).splitlines()]
    if len(phys) > 40:
        phys = phys[:39] + [f"... ({len(phys) - 39} more lines truncated; run audit/recite for details)"]
    print("\n".join(phys))
    sys.exit(0)

print(f"LEDGER_STATUS={status}")
print(f"PARETO_STATUS={pareto_status} LEGACY_DEBT_ITEMS={legacy_debt_lines}")
if mode == "audit":
    rsi_info = probe_rsi()
    if rsi_info:
        anoms = ",".join(rsi_info["anomalies"]) or "none"
        print(f"RSI_STATUS=DUE reason={rsi_info['reason']} slices={rsi_info['slices']} anomalies={anoms}")
print(f"LEDGER_PATH={state_path}")
print(
    f"LEDGER_LINES={line_count}/{max_lines} updated_at={updated_at or 'UNKNOWN'} "
    f"north_star={north_star_sha[:12] if north_star_sha else 'UNVERIFIED'}@{north_star_verified_at or 'NEVER'} "
    f"pareto_audit={pareto_audit_at or 'NEVER'}"
)
print(f"LIVE_MAIN={def_branch}@{def_sha[:12]} RECORDED_MAIN={recorded_sha or 'NONE'}")
print("WORKTREES:")
for wt in wt_summaries:
    tag = "MAIN" if wt["is_main"] else ("LINK" if wt["is_owned"] else "EXT")
    print(f"  [{tag}] {wt['name']} branch={wt['branch']} head={wt['head']} dirty={wt['dirty']}")
if tmux_sessions:
    print(f"TMUX_SESSIONS={','.join(tmux_sessions)}")
if heavy_tail:
    print(f"HEAVY_LOG_TAIL ({heavy_src}):")
    for l in heavy_tail:
        print(f"  {l}")
if dual_heavy_warn:
    print(f"WARN: {dual_heavy_warn}")
if pareto_warnings:
    print("PARETO_WARNINGS:")
    for w in pareto_warnings:
        print(f"  - {w}")
if drifts:
    print("DRIFT_ITEMS:")
    for d in drifts:
        print(f"  - {d}")

if mode == "checkpoint-check":
    if drifts or (strict_pareto and pareto_warnings):
        print("CHECKPOINT_FAIL: fix all DRIFT_ITEMS (and PARETO_WARNINGS under --strict-pareto) before /compact or rotation")
        sys.exit(1)
    print("CHECKPOINT_OK: ledger is bounded and matches live ground truth; safe to /compact or rotate")
elif strict_pareto and (drifts or pareto_warnings):
    print("STRICT_PARETO_FAIL: resolve PARETO_WARNINGS / DRIFT_ITEMS before continuing", file=sys.stderr)
    sys.exit(1)
PY
    ;;

  *)
    die "unknown subcommand: $cmd (expected path|archive-path|init|recite|audit|checkpoint-check|rotation-status|status)"
    ;;
esac
