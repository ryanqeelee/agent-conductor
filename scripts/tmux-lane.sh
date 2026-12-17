#!/usr/bin/env bash
# Cross-platform (macOS + Linux, Bash 3.2+ safe) tmux warm-lane controller for `conductor` v2.
#
# Subcommands:
#   slug   [--repo <dir>] [--set <slug>]
#   config [--repo <dir>] [--set-slug <slug>] [--set-coordinator-session <name>]
#          [--set-coordinator-vendor <agy|claude|codex>] [--set-heavy-lock <cmd>]
#          [--set-specialists <csv>] [--protocol-version <N>]
#   ensure --vendor <agy|claude|codex> [--repo <dir>] [--slug <slug>] [--suffix <suf>]
#          [--cwd <dir>] [--cmd <startup_cmd>] [--run-id <id>]
#   send   --session <name> (--text <msg> | --file <path>) [--repo <dir>] [--clear] [--allow-unknown]
#   peek   --session <name> [--lines <N>]
#   answer --session <name> --choice <N|y|n> [--vendor <auto|codex|claude>] [--repo <dir>]
#   list   [--repo <dir>] [--slug <slug>] [--workers-only]
#   kill   --session <name> [--repo <dir>]

set -euo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname -- "$0")" && pwd -P)"
WATCH_PY="$SCRIPT_DIR/watch-lanes.py"

die() { echo "ERROR: $*" >&2; exit 2; }

check_recursion_depth() {
  case "${ORCHESTRATOR_DEPTH-}" in
    ""|0) ;;
    *)
      echo "BLOCKED: ORCHESTRATOR_DEPTH=${ORCHESTRATOR_DEPTH} (only empty or 0 allowed). Leaf workers/reviewers may not mutate tmux lanes or conductor config." >&2
      exit 77
      ;;
  esac
}

require_tmux() {
  command -v tmux >/dev/null 2>&1 || die "tmux not found on PATH (macOS: brew install tmux; Linux: apt/dnf install tmux)"
}

resolve_common_dir() {
  local repo="${1:-.}"
  local raw
  raw="$(git -C "$repo" rev-parse --git-common-dir 2>/dev/null || true)"
  if [[ -z "$raw" ]]; then
    return 1
  fi
  if [[ "$raw" == /* ]]; then
    (cd -P -- "$raw" && pwd -P)
  else
    (cd -P -- "$repo/$raw" && pwd -P)
  fi
}

resolve_main_root() {
  local repo="${1:-.}"
  local common_dir
  common_dir="$(resolve_common_dir "$repo" || true)"
  if [[ -n "$common_dir" ]]; then
    local parent
    parent="$(dirname -- "$common_dir")"
    if [[ "$(basename -- "$common_dir")" == ".git" && -d "$parent" ]]; then
      (cd -P -- "$parent" && pwd -P)
      return 0
    fi
  fi
  git -C "$repo" rev-parse --show-toplevel 2>/dev/null || (cd -P -- "$repo" && pwd -P)
}

resolve_config_path() {
  local repo="${1:-.}"
  local common_dir
  common_dir="$(resolve_common_dir "$repo" || true)"
  if [[ -n "$common_dir" ]]; then
    echo "$common_dir/conductor/config.json"
  else
    echo "${XDG_RUNTIME_DIR:-/tmp}/conductor-$(id -u)/config.json"
  fi
}

sanitize_slug() {
  python3 -I -B - "$SCRIPT_DIR" "$1" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl
print(cl.sanitize_slug(sys.argv[2]))
PY
}

current_tmux_session() {
  if [[ -n "${TMUX:-}" && -n "${TMUX_PANE:-}" ]] && command -v tmux >/dev/null 2>&1; then
    tmux display-message -p -t "$TMUX_PANE" '#S' 2>/dev/null || true
  fi
}

get_configured_coordinator() {
  local repo="${1:-.}"
  local cfg default_slug
  cfg="$(resolve_config_path "$repo")"
  default_slug="$(sanitize_slug "$(basename "$(resolve_main_root "$repo")")")"
  python3 -I -B - "$SCRIPT_DIR" "$cfg" "$default_slug" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl
try:
    cfg = cl.load_config(Path(sys.argv[2]), default_slug=sys.argv[3], strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
print(cfg["coordinator_session"] or f"conductor-{cfg['project_slug']}")
PY
}

guard_not_coordinator() {
  local target="$1" allow_self="${2:-0}" repo="${3:-.}"
  # Explicit maintenance override requires BOTH --allow-self AND CONDUCTOR_ALLOW_COORD_MUTATION=1.
  if [[ "$allow_self" -eq 1 && "${CONDUCTOR_ALLOW_COORD_MUTATION:-0}" == "1" ]]; then
    return 0
  fi
  local cur coord
  cur="$(current_tmux_session)"
  if [[ -n "$cur" && "$cur" == "$target" ]]; then
    die "refusing to target coordinator's own tmux session '$target'"
  fi
  coord="$(get_configured_coordinator "$repo")"
  if [[ -n "$coord" && "$coord" == "$target" ]]; then
    die "refusing to target configured coordinator session '$target'"
  fi
  if [[ "$target" == conductor-* ]]; then
    die "refusing to target reserved coordinator session '$target'"
  fi
}

verify_worker_target() {
  local sess="$1" repo="$2" allow_self="${3:-0}" expected_cwd="${4:-}"
  guard_not_coordinator "$sess" "$allow_self" "$repo"
  require_tmux
  tmux has-session -t "=$sess" 2>/dev/null || die "tmux session '$sess' does not exist"
  if [[ "$allow_self" -eq 1 && "${CONDUCTOR_ALLOW_COORD_MUTATION:-0}" == "1" ]]; then
    return 0
  fi

  local cfg default_slug resolved_slug coord_sess
  cfg="$(resolve_config_path "$repo")"
  default_slug="$(sanitize_slug "$(basename "$(resolve_main_root "$repo")")")"
  resolved_slug="$(get_slug_only "$repo")"
  coord_sess="$(get_configured_coordinator "$repo")"

  local env_depth env_role env_coord pane_info pane_cmd pane_cwd pane_cwd_real
  env_depth="$(tmux show-environment -t "=$sess" ORCHESTRATOR_DEPTH 2>/dev/null | sed 's/^ORCHESTRATOR_DEPTH=//' || true)"
  env_role="$(tmux show-environment -t "=$sess" CONDUCTOR_ROLE 2>/dev/null | sed 's/^CONDUCTOR_ROLE=//' || true)"
  env_coord="$(tmux show-environment -t "=$sess" CONDUCTOR_COORDINATOR 2>/dev/null | sed 's/^CONDUCTOR_COORDINATOR=//' || true)"
  pane_info="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}|#{pane_current_path}' 2>/dev/null || echo 'unknown|unknown')"
  pane_cmd="${pane_info%%|*}"
  pane_cwd="${pane_info#*|}"
  pane_cwd_real="$pane_cwd"
  if [[ -d "$pane_cwd" ]]; then
    pane_cwd_real="$(cd -P -- "$pane_cwd" && pwd -P)"
  fi

  local proj_role
  proj_role="$(python3 -I -B - "$SCRIPT_DIR" "$cfg" "$default_slug" "$resolved_slug" "$coord_sess" "$sess" "$env_coord" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

cfg_path = Path(sys.argv[2])
default_slug, slug, coord_sess, sess, env_coord = sys.argv[3:8]
try:
    cfg = cl.load_config(cfg_path, default_slug=default_slug, strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
role = cl.classify_project_session(
    sess,
    slug,
    coord_sess,
    cfg["specialists"],
    env_coordinator=env_coord or None,
)
print(role or "")
PY
)"

  local errs=()
  [[ "$proj_role" == "WORKER" || "$proj_role" == "SPEC" ]] || errs+=("session '$sess' is not a member worker of project '$resolved_slug' (coordinator=$coord_sess)")
  [[ "$env_depth" == "1" ]] || errs+=("ORCHESTRATOR_DEPTH=${env_depth:-UNSET} (expected 1)")
  [[ "$env_role" == "worker" || "$env_role" == "specialist" ]] || errs+=("CONDUCTOR_ROLE=${env_role:-UNSET} (expected worker)")
  [[ "$env_coord" == "$coord_sess" ]] || errs+=("CONDUCTOR_COORDINATOR=${env_coord:-UNSET} (expected $coord_sess)")
  if [[ -n "$expected_cwd" && "$pane_cwd_real" != "$expected_cwd" ]]; then
    errs+=("pane_cwd=$pane_cwd_real (expected $expected_cwd)")
  fi
  if [[ "${#errs[@]}" -gt 0 ]]; then
    echo "ERROR: target session '$sess' failed worker verification: ${errs[*]} (cmd=$pane_cmd cwd=$pane_cwd)." >&2
    exit 1
  fi
}

cmd_slug() {
  local repo="." set_val="" set_flag=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --set) [[ $# -ge 2 ]] || die "missing --set value"; set_val="$2"; set_flag=1; shift 2 ;;
      *) die "unknown arg for slug: $1" ;;
    esac
  done
  local root_dir cfg default_slug
  root_dir="$(resolve_main_root "$repo")"
  cfg="$(resolve_config_path "$repo")"
  default_slug="$(sanitize_slug "$(basename "$root_dir")")"

  if [[ "$set_flag" -eq 1 ]]; then
    [[ -n "$set_val" ]] || die "--set requires a non-empty slug"
    check_recursion_depth
    local clean
    clean="$(sanitize_slug "$set_val")"
    python3 -I -B - "$SCRIPT_DIR" "$cfg" "$clean" "$default_slug" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

p = Path(sys.argv[2])
slug = sys.argv[3]
default_slug = sys.argv[4]
try:
    data = cl.load_config(p, default_slug=default_slug, strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
old_slug = data["project_slug"]
data["project_slug"] = slug
if not data["coordinator_session"] or data["coordinator_session"] == f"conductor-{old_slug}":
    data["coordinator_session"] = f"conductor-{slug}"
cl.save_config(p, data)
print(f"SLUG_SAVED slug={slug} config={p}")
PY
    return 0
  fi

  python3 -I -B - "$SCRIPT_DIR" "$cfg" "$default_slug" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

p = Path(sys.argv[2])
default_slug = sys.argv[3]
try:
    cfg = cl.load_config(p, default_slug=default_slug, strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
has_explicit = False
if p.exists():
    raw = json.loads(p.read_text(encoding="utf-8"))
    has_explicit = bool(raw.get("project_slug"))
status = "configured" if has_explicit else "default"
print(f"slug={cfg['project_slug']} status={status} default={default_slug} config={p}")
PY
}

cmd_config() {
  local repo="." set_slug="" set_coord="" set_vendor="" set_heavy="" set_specs="" set_proto=""
  local set_slug_flag=0 set_coord_flag=0 set_vendor_flag=0 set_heavy_flag=0 set_specs_flag=0 set_proto_flag=0
  local mutating=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --set-slug) [[ $# -ge 2 ]] || die "missing --set-slug value"; set_slug="$2"; set_slug_flag=1; mutating=1; shift 2 ;;
      --set-coordinator-session) [[ $# -ge 2 ]] || die "missing --set-coordinator-session value"; set_coord="$2"; set_coord_flag=1; mutating=1; shift 2 ;;
      --set-coordinator-vendor) [[ $# -ge 2 ]] || die "missing --set-coordinator-vendor value"; set_vendor="$2"; set_vendor_flag=1; mutating=1; shift 2 ;;
      --set-heavy-lock) [[ $# -ge 2 ]] || die "missing --set-heavy-lock value (pass \"\" to clear)"; set_heavy="$2"; set_heavy_flag=1; mutating=1; shift 2 ;;
      --set-specialists) [[ $# -ge 2 ]] || die "missing --set-specialists value (pass \"\" to clear)"; set_specs="$2"; set_specs_flag=1; mutating=1; shift 2 ;;
      --protocol-version) [[ $# -ge 2 ]] || die "missing --protocol-version value"; set_proto="$2"; set_proto_flag=1; mutating=1; shift 2 ;;
      *) die "unknown arg for config: $1" ;;
    esac
  done
  if [[ "$set_slug_flag" -eq 1 && -z "$set_slug" ]]; then
    die "--set-slug requires a non-empty value"
  fi
  if [[ "$set_coord_flag" -eq 1 && -z "$set_coord" ]]; then
    die "--set-coordinator-session requires a non-empty value"
  fi
  if [[ "$set_vendor_flag" -eq 1 && -n "$set_vendor" ]]; then
    case "$set_vendor" in
      agy|claude|codex) ;;
      *) die "--set-coordinator-vendor must be agy|claude|codex (or \"\" to clear)" ;;
    esac
  fi
  if [[ "$set_proto_flag" -eq 1 && ! "$set_proto" =~ ^[0-9]+$ ]]; then
    die "--protocol-version must be an integer"
  fi

  local root_dir cfg default_slug
  root_dir="$(resolve_main_root "$repo")"
  cfg="$(resolve_config_path "$repo")"
  default_slug="$(sanitize_slug "$(basename "$root_dir")")"

  if [[ "$mutating" -eq 1 ]]; then
    check_recursion_depth
    local clean_slug=""
    if [[ "$set_slug_flag" -eq 1 ]]; then
      clean_slug="$(sanitize_slug "$set_slug")"
    fi
    python3 -I -B - "$SCRIPT_DIR" "$cfg" "$default_slug" \
      "$set_slug_flag" "$clean_slug" \
      "$set_coord_flag" "$set_coord" \
      "$set_vendor_flag" "$set_vendor" \
      "$set_heavy_flag" "$set_heavy" \
      "$set_specs_flag" "$set_specs" \
      "$set_proto_flag" "$set_proto" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

(
    cfg_s, default_slug,
    slug_f, clean_slug,
    coord_f, set_coord,
    vendor_f, set_vendor,
    heavy_f, set_heavy,
    specs_f, set_specs,
    proto_f, set_proto,
) = sys.argv[2:16]
p = Path(cfg_s)
try:
    data = cl.load_config(p, default_slug=default_slug, strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)

old_slug = data["project_slug"] or default_slug
if slug_f == "1":
    data["project_slug"] = clean_slug
elif not data["project_slug"]:
    data["project_slug"] = default_slug

slug = data["project_slug"]
if proto_f == "1":
    data["protocol_version"] = int(set_proto)
if coord_f == "1":
    data["coordinator_session"] = cl.sanitize_single_line(set_coord)
elif not data["coordinator_session"] or data["coordinator_session"] == f"conductor-{old_slug}":
    data["coordinator_session"] = f"conductor-{slug}"
if vendor_f == "1":
    data["coordinator_vendor"] = set_vendor
if heavy_f == "1":
    data["heavy_lock_cmd"] = cl.sanitize_single_line(set_heavy)
if specs_f == "1":
    data["specialists"] = [cl.sanitize_single_line(s) for s in set_specs.split(",") if cl.sanitize_single_line(s)]

cl.save_config(p, data)
print(f"CONFIG_SAVED config={p}")
PY
    return 0
  fi

  python3 -I -B - "$SCRIPT_DIR" "$cfg" "$default_slug" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

try:
    out = cl.load_config(Path(sys.argv[2]), default_slug=sys.argv[3], strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
print(json.dumps(out, ensure_ascii=False, indent=2))
PY
}

get_slug_only() {
  local repo="${1:-.}" explicit="${2:-}"
  if [[ -n "$explicit" ]]; then
    sanitize_slug "$explicit"
    return 0
  fi
  local out
  out="$(cmd_slug --repo "$repo")"
  printf '%s' "$out" | awk '{for(i=1;i<=NF;i++) if($i ~ /^slug=/) {sub(/^slug=/,"",$i); print $i; exit}}'
}

cmd_ensure() {
  check_recursion_depth
  local vendor="" repo="." slug="" suffix="" cwd="" start_cmd="" run_id=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --vendor) [[ $# -ge 2 ]] || die "missing --vendor value"; vendor="$2"; shift 2 ;;
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --slug) [[ $# -ge 2 ]] || die "missing --slug value"; slug="$2"; shift 2 ;;
      --suffix) [[ $# -ge 2 ]] || die "missing --suffix value"; suffix="$2"; shift 2 ;;
      --cwd) [[ $# -ge 2 ]] || die "missing --cwd value"; cwd="$2"; shift 2 ;;
      --cmd) [[ $# -ge 2 ]] || die "missing --cmd value"; start_cmd="$2"; shift 2 ;;
      --run-id) [[ $# -ge 2 ]] || die "missing --run-id value"; run_id="$2"; shift 2 ;;
      *) die "unknown arg for ensure: $1" ;;
    esac
  done
  case "$vendor" in
    agy|claude|codex) ;;
    conductor) die "ensure creates leaf workers only (--vendor must be agy|claude|codex); start coordinator session 'conductor-<slug>' directly in a human shell" ;;
    *) die "--vendor must be agy|claude|codex" ;;
  esac

  local resolved_slug configured_slug sess workdir coord_sess explicit_cwd=0
  configured_slug="$(get_slug_only "$repo" "")"
  if [[ -n "$slug" ]]; then
    local req_slug
    req_slug="$(sanitize_slug "$slug")"
    if [[ -n "$configured_slug" && "$req_slug" != "$configured_slug" ]]; then
      die "--slug '$req_slug' conflicts with configured project_slug '$configured_slug'; update config via 'tmux-lane.sh config --set-slug' instead"
    fi
    resolved_slug="$req_slug"
  else
    resolved_slug="$configured_slug"
  fi
  coord_sess="$(get_configured_coordinator "$repo")"
  sess="${vendor}-${resolved_slug}"
  if [[ -n "$suffix" ]]; then
    sess="${sess}-$(sanitize_slug "$suffix")"
  fi
  if [[ "$sess" == "$coord_sess" || "$sess" == conductor-* ]]; then
    die "generated worker session '$sess' collides with coordinator session '$coord_sess'"
  fi
  if [[ -n "$cwd" ]]; then
    explicit_cwd=1
    workdir="$cwd"
  else
    workdir="$(resolve_main_root "$repo")"
  fi
  [[ -d "$workdir" ]] || die "--cwd is not an existing directory: $workdir"
  workdir="$(cd -P -- "$workdir" && pwd -P)"

  require_tmux

  if tmux has-session -t "=$sess" 2>/dev/null; then
    verify_worker_target "$sess" "$repo" 0 "$workdir"
    local env_depth env_role env_coord pane_info pane_cmd pane_cwd pane_cwd_real
    env_depth="$(tmux show-environment -t "=$sess" ORCHESTRATOR_DEPTH 2>/dev/null | sed 's/^ORCHESTRATOR_DEPTH=//' || true)"
    env_role="$(tmux show-environment -t "=$sess" CONDUCTOR_ROLE 2>/dev/null | sed 's/^CONDUCTOR_ROLE=//' || true)"
    env_coord="$(tmux show-environment -t "=$sess" CONDUCTOR_COORDINATOR 2>/dev/null | sed 's/^CONDUCTOR_COORDINATOR=//' || true)"
    pane_info="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}|#{pane_current_path}' 2>/dev/null || echo 'unknown|unknown')"
    pane_cmd="${pane_info%%|*}"
    pane_cwd="${pane_info#*|}"
    pane_cwd_real="$pane_cwd"
    if [[ -d "$pane_cwd" ]]; then
      pane_cwd_real="$(cd -P -- "$pane_cwd" && pwd -P)"
    fi
    echo "SESSION_EXISTS session=$sess env_depth=$env_depth role=$env_role coordinator=$env_coord cmd=$pane_cmd cwd=$pane_cwd_real"
    return 0
  fi

  if [[ -z "$run_id" ]]; then
    run_id="${sess}-$(date -u +%Y%m%dT%H%M%S)-$$"
  fi

  # Inject leaf guard environment AT process creation so the very first shell/CLI inherits it.
  if [[ -n "$start_cmd" ]]; then
    tmux new-session -d -s "$sess" -c "$workdir" -- \
      env ORCHESTRATOR_DEPTH=1 CONDUCTOR_ROLE=worker CONDUCTOR_RUN_ID="$run_id" CONDUCTOR_COORDINATOR="$coord_sess" \
      bash -lc "$start_cmd"
  else
    tmux new-session -d -s "$sess" -c "$workdir" -- \
      env ORCHESTRATOR_DEPTH=1 CONDUCTOR_ROLE=worker CONDUCTOR_RUN_ID="$run_id" CONDUCTOR_COORDINATOR="$coord_sess" \
      "${SHELL:-/bin/bash}"
  fi
  tmux set-environment -t "=$sess" ORCHESTRATOR_DEPTH 1
  tmux set-environment -t "=$sess" CONDUCTOR_ROLE worker
  tmux set-environment -t "=$sess" CONDUCTOR_RUN_ID "$run_id"
  tmux set-environment -t "=$sess" CONDUCTOR_COORDINATOR "$coord_sess"
  echo "SESSION_CREATED session=$sess cwd=$workdir run_id=$run_id coordinator=$coord_sess"
}

cmd_send() {
  check_recursion_depth
  local sess="" text="" file="" repo="." do_clear=0 allow_self=0 allow_unknown=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --session) [[ $# -ge 2 ]] || die "missing --session value"; sess="$2"; shift 2 ;;
      --text) [[ $# -ge 2 ]] || die "missing --text value"; text="$2"; shift 2 ;;
      --file) [[ $# -ge 2 ]] || die "missing --file value"; file="$2"; shift 2 ;;
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --clear) do_clear=1; shift ;;
      --allow-unknown) allow_unknown=1; shift ;;
      --allow-self) allow_self=1; shift ;;
      *) die "unknown arg for send: $1" ;;
    esac
  done
  [[ -n "$sess" ]] || die "--session is required"
  if [[ -z "$text" && -z "$file" ]]; then
    die "either --text or --file is required"
  fi
  verify_worker_target "$sess" "$repo" "$allow_self"

  local pre_cap pre_cmd pre_cls pre_state pre_reason
  pre_cap="$(tmux capture-pane -t "=$sess:" -p -S -45 2>/dev/null || true)"
  pre_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
  pre_cls="$(printf '%s' "$pre_cap" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$pre_cmd")"
  pre_state="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("state","UNKNOWN"))' "$pre_cls")"
  pre_reason="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("reason",""))' "$pre_cls")"

  # Fail-closed send guard: allow ONLY IDLE or WORKING unless --allow-unknown is explicitly passed after peek!
  if [[ "$pre_state" == "WAITING_INPUT" ]]; then
    echo "ERROR: session '$sess' is in state=WAITING_INPUT (reason=$pre_reason); refusing send so Enter cannot accidentally approve a prompt. Inspect with 'peek' or resolve with 'answer'." >&2
    exit 1
  fi
  if [[ "$do_clear" -eq 1 && "$pre_state" != "IDLE" ]]; then
    echo "ERROR: refusing --clear on session '$sess' in state=$pre_state (must be verified IDLE)." >&2
    exit 1
  fi
  if [[ "$pre_state" != "IDLE" && "$pre_state" != "WORKING" && "$allow_unknown" -ne 1 ]]; then
    echo "ERROR: session '$sess' is in state=$pre_state (reason=$pre_reason); refusing blind send on unclassified pane. Inspect with 'peek' first or pass --allow-unknown after verifying no confirmation prompt is open." >&2
    exit 1
  fi

  if [[ "$do_clear" -eq 1 ]]; then
    tmux send-keys -t "=$sess:" -l "/clear"
    sleep 0.2
    tmux send-keys -t "=$sess:" Enter
    sleep 1.0
  fi

  local buf_name="conductor-send-$$"
  if [[ -n "$file" ]]; then
    [[ -f "$file" ]] || die "file not found: $file"
    tmux load-buffer -b "$buf_name" "$file"
  else
    printf '%s' "$text" | tmux load-buffer -b "$buf_name" -
  fi
  tmux paste-buffer -d -p -b "$buf_name" -t "=$sess:"
  sleep 0.35
  tmux send-keys -t "=$sess:" Enter
  echo "SENT session=$sess pre_state=$pre_state"
}

cmd_peek() {
  local sess="" lines=45
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --session) [[ $# -ge 2 ]] || die "missing --session value"; sess="$2"; shift 2 ;;
      --lines) [[ $# -ge 2 ]] || die "missing --lines value"; lines="$2"; shift 2 ;;
      *) die "unknown arg for peek: $1" ;;
    esac
  done
  [[ -n "$sess" ]] || die "--session is required"
  require_tmux
  if ! tmux has-session -t "=$sess" 2>/dev/null; then
    echo "session=$sess state=MISSING"
    return 1
  fi
  local captured pane_cmd cls
  captured="$(tmux capture-pane -t "=$sess:" -p -S "-${lines}")"
  pane_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
  cls="$(printf '%s' "$captured" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$pane_cmd")"
  echo "session=$sess classification=$cls"
  echo "--- PANE TAIL ---"
  printf '%s\n' "$captured" | tail -n 25
}

cmd_answer() {
  check_recursion_depth
  local sess="" choice="" vendor="auto" repo="." allow_self=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --session) [[ $# -ge 2 ]] || die "missing --session value"; sess="$2"; shift 2 ;;
      --choice) [[ $# -ge 2 ]] || die "missing --choice value"; choice="$2"; shift 2 ;;
      --vendor) [[ $# -ge 2 ]] || die "missing --vendor value"; vendor="$2"; shift 2 ;;
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --allow-self) allow_self=1; shift ;;
      *) die "unknown arg for answer: $1" ;;
    esac
  done
  [[ -n "$sess" ]] || die "--session is required"
  [[ -n "$choice" ]] || die "--choice is required (positive option number e.g. 1/2, or y/n for generic [y/N])"
  verify_worker_target "$sess" "$repo" "$allow_self"

  local captured pane_cmd cls state reason det_vendor
  captured="$(tmux capture-pane -t "=$sess:" -p -S -45)"
  pane_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
  cls="$(printf '%s' "$captured" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$pane_cmd")"
  state="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("state",""))' "$cls")"
  reason="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("reason",""))' "$cls")"
  det_vendor="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("vendor",""))' "$cls")"

  if [[ "$state" != "WAITING_INPUT" ]]; then
    die "session '$sess' is in state=$state (not WAITING_INPUT); refusing to send answer keys"
  fi
  if [[ "$vendor" != "auto" && "$det_vendor" != "unknown" && "$vendor" != "$det_vendor" ]]; then
    die "vendor mismatch: requested --vendor $vendor but pane classified as $det_vendor ($reason)"
  fi
  if [[ "$vendor" == "auto" ]]; then
    vendor="$det_vendor"
  fi

  if [[ "$reason" == "generic_yn_prompt" ]]; then
    local lc_choice
    lc_choice="$(printf '%s' "$choice" | tr '[:upper:]' '[:lower:]')"
    case "$lc_choice" in
      y|n|yes|no) ;;
      *) die "generic [y/N] prompt only accepts y|n|yes|no (got '$choice')" ;;
    esac
    tmux send-keys -t "=$sess:" -l "$lc_choice"
    sleep 0.2
    tmux send-keys -t "=$sess:" Enter
  elif [[ ( "$vendor" == "codex" && ( "$reason" == "codex_queued_question" || "$reason" == "codex_question_modal_open" || "$reason" == "codex_approval_prompt" ) ) || ( "$vendor" == "claude" && "$reason" == "claude_confirmation_prompt" ) ]]; then
    if [[ "$reason" == "codex_queued_question" ]]; then
      tmux send-keys -t "=$sess:" S-Left
      sleep 0.6
      captured="$(tmux capture-pane -t "=$sess:" -p -S -45)"
      pane_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
      cls="$(printf '%s' "$captured" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$pane_cmd")"
      reason="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("reason",""))' "$cls")"
      if [[ "$reason" != "codex_question_modal_open" && "$reason" != "codex_approval_prompt" ]]; then
        die "sent Shift+Left to '$sess' but Codex question/approval modal did not open (current reason=$reason); inspect via peek"
      fi
    fi

    # Strict numbered-menu invariant: ONLY positive integers present in parsed visible options are allowed
    # (NEVER accept y/n or arbitrary text on numbered menus, where Enter could approve the highlighted "Yes"!).
    if [[ ! "$choice" =~ ^[1-9][0-9]*$ ]]; then
      die "numbered prompt ($reason) requires a visible positive option number (never y/n or free text; got '$choice')"
    fi

    local menu_cap menu_json menu_info opt_ok cur_opt has_hl visible_csv orig_sig
    menu_cap="$(tmux capture-pane -t "=$sess:" -p)"
    menu_json="$(printf '%s' "$menu_cap" | python3 -I -B "$WATCH_PY" --parse-menu-stdin)"
    menu_info="$(python3 -I -B - "$menu_json" "$choice" <<'PY'
import json, sys
m = json.loads(sys.argv[1])
choice = int(sys.argv[2])
opts = m.get("options") or []
cur = int(m.get("current") or 0)
has_hl = 1 if m.get("has_highlight") else 0
sig = str(m.get("sig") or "") or "NONE"
opt_ok = 1 if (opts and choice in opts) else 0
print(opt_ok, cur, has_hl, ",".join(str(x) for x in opts) if opts else "NONE", sig)
PY
)"
    read -r opt_ok cur_opt has_hl visible_csv orig_sig <<< "$menu_info"
    if [[ "$opt_ok" -ne 1 ]]; then
      die "--choice $choice is not in active visible menu options ($visible_csv) for $reason; refusing blind keypress"
    fi
    if [[ "$has_hl" -ne 1 || "$cur_opt" -le 0 || "$orig_sig" == "NONE" ]]; then
      echo "ERROR: refusing blind Enter on '$sess' ($reason) — active numbered menu has no verifiable single selection highlight (options=$visible_csv); inspect via peek" >&2
      exit 1
    fi

    local delta=$(( choice - cur_opt ))
    if [[ "$delta" -gt 0 ]]; then
      for ((i=0; i<delta; i++)); do
        tmux send-keys -t "=$sess:" Down
        sleep 0.15
      done
    elif [[ "$delta" -lt 0 ]]; then
      local up_steps=$(( -delta ))
      for ((i=0; i<up_steps; i++)); do
        tmux send-keys -t "=$sess:" Up
        sleep 0.15
      done
    fi
    sleep 0.15
    # Re-capture AND re-verify foreground process, classification, prompt+option identity, AND exact highlight BEFORE Enter!
    local pre_enter_cap pre_enter_cmd pre_enter_cls pre_enter_state pre_enter_reason
    pre_enter_cap="$(tmux capture-pane -t "=$sess:" -p -S -45)"
    pre_enter_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
    if [[ "$pre_enter_cmd" != "$pane_cmd" ]]; then
      echo "ERROR: refusing Enter on '$sess' — foreground process changed during selection ($pane_cmd -> ${pre_enter_cmd:-NONE}); inspect via peek" >&2
      exit 1
    fi
    pre_enter_cls="$(printf '%s' "$pre_enter_cap" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$pre_enter_cmd")"
    pre_enter_state="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("state",""))' "$pre_enter_cls")"
    pre_enter_reason="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("reason",""))' "$pre_enter_cls")"
    if [[ "$pre_enter_state" != "WAITING_INPUT" || "$pre_enter_reason" != "$reason" ]]; then
      echo "ERROR: refusing Enter on '$sess' — prompt state/type changed before Enter ($state/$reason -> ${pre_enter_state:-NONE}/${pre_enter_reason:-NONE}); inspect via peek" >&2
      exit 1
    fi
    local pre_enter_menu_cap pre_enter_menu_json pre_enter_menu hl_now new_sig
    pre_enter_menu_cap="$(tmux capture-pane -t "=$sess:" -p)"
    pre_enter_menu_json="$(printf '%s' "$pre_enter_menu_cap" | python3 -I -B "$WATCH_PY" --parse-menu-stdin)"
    pre_enter_menu="$(python3 -I -B - "$pre_enter_menu_json" <<'PY'
import json, sys
m = json.loads(sys.argv[1])
cur = int(m.get("current") or 0) if m.get("has_highlight") else 0
sig = str(m.get("sig") or "") or "NONE"
print(cur, sig)
PY
)"
    read -r hl_now new_sig <<< "$pre_enter_menu"
    if [[ "$new_sig" != "$orig_sig" ]]; then
      echo "ERROR: refusing Enter on '$sess' — active prompt or option labels changed before Enter ($orig_sig -> ${new_sig:-NONE}); inspect via peek" >&2
      exit 1
    fi
    if [[ "$hl_now" != "$choice" ]]; then
      echo "ERROR: refusing Enter on '$sess' — expected highlighted option $choice but pane highlights ${hl_now:-NONE}; inspect via peek" >&2
      exit 1
    fi
    tmux send-keys -t "=$sess:" Enter
  else
    die "refusing blind keypress on unsupported prompt (session=$sess vendor=$vendor reason=$reason); inspect via tmux attach"
  fi

  sleep 0.5
  local post_cap post_cmd post_cls post_state
  post_cap="$(tmux capture-pane -t "=$sess:" -p -S -20)"
  post_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
  post_cls="$(printf '%s' "$post_cap" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$post_cmd")"
  post_state="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("state",""))' "$post_cls")"
  echo "ANSWERED session=$sess vendor=$vendor choice=$choice post_state=$post_state"
}

cmd_list() {
  local repo="." slug="" workers_only=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --slug) [[ $# -ge 2 ]] || die "missing --slug value"; slug="$2"; shift 2 ;;
      --workers-only) workers_only=1; shift ;;
      *) die "unknown arg for list: $1" ;;
    esac
  done
  require_tmux
  local resolved_slug cfg coord_sess
  resolved_slug="$(get_slug_only "$repo" "$slug")"
  cfg="$(resolve_config_path "$repo")"
  coord_sess="$(get_configured_coordinator "$repo")"

  local sessions
  sessions="$(tmux list-sessions -F '#S' 2>/dev/null || true)"
  if [[ -z "$sessions" ]]; then
    echo "NO_TMUX_SESSIONS"
    return 0
  fi

  local matched
  matched="$(python3 -I -B - "$SCRIPT_DIR" "$cfg" "$resolved_slug" "$coord_sess" "$workers_only" "$sessions" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl

cfg_path = Path(sys.argv[2])
slug = sys.argv[3]
coord_sess = sys.argv[4]
workers_only = sys.argv[5] == "1"
all_sessions = [s.strip() for s in sys.argv[6].splitlines() if s.strip()]

try:
    cfg = cl.load_config(cfg_path, default_slug=slug, strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)

specialists = cfg["specialists"]
for s in all_sessions:
    env_coord = cl.get_tmux_session_env(s, "CONDUCTOR_COORDINATOR")
    role = cl.classify_project_session(s, slug, coord_sess, specialists, env_coordinator=env_coord)
    if not role:
        continue
    if role == "COORD" and workers_only:
        continue
    print(f"{role}\t{s}")
PY
)"
  if [[ -z "$matched" ]]; then
    echo "NO_MATCHING_LANES slug=$resolved_slug"
    return 0
  fi

  while IFS=$'\t' read -r role s; do
    [[ -n "$s" ]] || continue
    local cap pcmd cls st rsn
    cap="$(tmux capture-pane -t "=$s:" -p -S -35 2>/dev/null || true)"
    pcmd="$(tmux display-message -p -t "=$s:" '#{pane_current_command}' 2>/dev/null || true)"
    cls="$(printf '%s' "$cap" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$pcmd")"
    st="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("state",""))' "$cls")"
    rsn="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("reason",""))' "$cls")"
    printf '  [%-6s] %-24s state=%-14s reason=%s\n' "$role" "$s" "$st" "$rsn"
  done <<< "$matched"
}

cmd_kill() {
  check_recursion_depth
  local sess="" repo="." allow_self=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --session) [[ $# -ge 2 ]] || die "missing --session value"; sess="$2"; shift 2 ;;
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --allow-self) allow_self=1; shift ;;
      *) die "unknown arg for kill: $1" ;;
    esac
  done
  [[ -n "$sess" ]] || die "--session is required"
  verify_worker_target "$sess" "$repo" "$allow_self"
  tmux kill-session -t "=$sess"
  echo "KILLED session=$sess"
}

sub="${1:-}"
[[ -n "$sub" ]] || { sed -n '2,15p' "$0"; exit 2; }
shift
case "$sub" in
  slug) cmd_slug "$@" ;;
  config) cmd_config "$@" ;;
  ensure) cmd_ensure "$@" ;;
  send) cmd_send "$@" ;;
  peek) cmd_peek "$@" ;;
  answer) cmd_answer "$@" ;;
  list) cmd_list "$@" ;;
  kill) cmd_kill "$@" ;;
  -h|--help) sed -n '2,15p' "$0" ;;
  *) die "unknown subcommand '$sub'" ;;
esac
