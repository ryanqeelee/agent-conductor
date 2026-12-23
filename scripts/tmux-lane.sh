#!/usr/bin/env bash
# Cross-platform (macOS + Linux, Bash 3.2+ safe) tmux warm-lane controller for `conductor` v2.
#
# Subcommands:
#   slug   [--repo <dir>] [--set <slug>]
#   config [--repo <dir>] [--set-slug <slug>] [--set-coordinator-session <name>]
#          [--set-coordinator-vendor <agy|claude|codex>] [--set-heavy-lock <cmd>]
#          [--set-specialists <csv>] [--set-default-effort <lvl|"">] [--protocol-version <N>]
#   ensure --vendor <agy|claude|codex> [--repo <dir>] [--slug <slug>] [--suffix <suf>]
#          [--cwd <dir>] [--cmd <startup_cmd>] [--run-id <id>]
#   send   --session <name> (--text <msg> | --file <path>) [--repo <dir>] [--clear]
#          [--require-effort <lvl|any>] [--allow-unknown]
#   peek   --session <name> [--lines <N>]
#   answer --session <name> --choice <N|y|n> [--vendor <auto|codex|claude>] [--repo <dir>]
#   list               [--repo <dir>] [--slug <slug>] [--workers-only]
#   kill               --session <name> [--repo <dir>]
#   rotate-coordinator [--repo <dir>] [--vendor <agy|claude|codex>] [--model <id>] [--effort <lvl>]
#                      [--mode <mode>] [--dangerously-skip-permissions] [--exec-cmd <cmd>]
#                      [--bootstrap <text>] [--target-session <name>] [--drill]

set -euo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname -- "$0")" && pwd -P)"
WATCH_PY="$SCRIPT_DIR/watch-lanes.py"
STATE_SH="$SCRIPT_DIR/state-ledger.sh"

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

check_epoch_fence() {
  local repo="${1:-.}"
  local cfg
  cfg="$(resolve_config_path "$repo")"
  python3 -I -B "$SCRIPT_DIR/conductor_lib.py" check-epoch "$cfg" || exit $?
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
    check_epoch_fence "$repo"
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

def _upd(data, _existed):
    old_slug = data["project_slug"]
    data["project_slug"] = slug
    if not data["coordinator_session"] or data["coordinator_session"] == f"conductor-{old_slug}":
        data["coordinator_session"] = f"conductor-{slug}"
    return True, None

try:
    cl.locked_config_update(p, _upd, default_slug=default_slug, require_epoch=True)
except PermissionError as exc:
    sys.stderr.write(str(exc) + "\n")
    sys.exit(77)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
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
  local repo="." set_slug="" set_coord="" set_vendor="" set_heavy="" set_specs="" set_proto="" set_effort=""
  local set_slug_flag=0 set_coord_flag=0 set_vendor_flag=0 set_heavy_flag=0 set_specs_flag=0 set_proto_flag=0 set_effort_flag=0
  local mutating=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --set-slug) [[ $# -ge 2 ]] || die "missing --set-slug value"; set_slug="$2"; set_slug_flag=1; mutating=1; shift 2 ;;
      --set-coordinator-session) [[ $# -ge 2 ]] || die "missing --set-coordinator-session value"; set_coord="$2"; set_coord_flag=1; mutating=1; shift 2 ;;
      --set-coordinator-vendor) [[ $# -ge 2 ]] || die "missing --set-coordinator-vendor value"; set_vendor="$2"; set_vendor_flag=1; mutating=1; shift 2 ;;
      --set-heavy-lock) [[ $# -ge 2 ]] || die "missing --set-heavy-lock value (pass \"\" to clear)"; set_heavy="$2"; set_heavy_flag=1; mutating=1; shift 2 ;;
      --set-specialists) [[ $# -ge 2 ]] || die "missing --set-specialists value (pass \"\" to clear)"; set_specs="$2"; set_specs_flag=1; mutating=1; shift 2 ;;
      --set-default-effort) [[ $# -ge 2 ]] || die "missing --set-default-effort value (low|medium|high|xhigh|max or \"\" to clear)"; set_effort="$2"; set_effort_flag=1; mutating=1; shift 2 ;;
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
  if [[ "$set_effort_flag" -eq 1 && -n "$set_effort" ]]; then
    case "$set_effort" in
      low|medium|high|xhigh|max) ;;
      *) die "--set-default-effort must be low|medium|high|xhigh|max (or \"\" to clear)" ;;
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
    check_epoch_fence "$repo"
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
      "$set_proto_flag" "$set_proto" \
      "$set_effort_flag" "$set_effort" <<'PY'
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
    effort_f, set_effort,
) = sys.argv[2:18]
p = Path(cfg_s)

def _upd(data, _existed):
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
    if effort_f == "1":
        data["default_worker_effort"] = set_effort.strip().lower()
    return True, None

try:
    cl.locked_config_update(p, _upd, default_slug=default_slug, require_epoch=True)
except PermissionError as exc:
    sys.stderr.write(str(exc) + "\n")
    sys.exit(77)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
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
  check_epoch_fence "$repo"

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

  # Inject leaf guard environment AT process creation so the very first shell/CLI inherits it,
  # and strip coordinator-only epoch/RPC credentials so leaves never inherit fencing or RPC secrets.
  if [[ -n "$start_cmd" ]]; then
    tmux new-session -d -s "$sess" -c "$workdir" -- \
      env -u CONDUCTOR_EPOCH -u CONDUCTOR_EPOCH_SCOPE -u ANTIGRAVITY_CSRF_TOKEN -u ANTIGRAVITY_LS_ADDRESS -u ANTIGRAVITY_CONVERSATION_ID \
      ORCHESTRATOR_DEPTH=1 CONDUCTOR_ROLE=worker CONDUCTOR_RUN_ID="$run_id" CONDUCTOR_COORDINATOR="$coord_sess" \
      bash -lc "$start_cmd"
  else
    tmux new-session -d -s "$sess" -c "$workdir" -- \
      env -u CONDUCTOR_EPOCH -u CONDUCTOR_EPOCH_SCOPE -u ANTIGRAVITY_CSRF_TOKEN -u ANTIGRAVITY_LS_ADDRESS -u ANTIGRAVITY_CONVERSATION_ID \
      ORCHESTRATOR_DEPTH=1 CONDUCTOR_ROLE=worker CONDUCTOR_RUN_ID="$run_id" CONDUCTOR_COORDINATOR="$coord_sess" \
      "${SHELL:-/bin/bash}"
  fi
  tmux set-environment -t "=$sess" ORCHESTRATOR_DEPTH 1
  tmux set-environment -t "=$sess" CONDUCTOR_ROLE worker
  tmux set-environment -t "=$sess" CONDUCTOR_RUN_ID "$run_id"
  tmux set-environment -t "=$sess" CONDUCTOR_COORDINATOR "$coord_sess"
  # Mark coordinator-only vars for removal (`-r`, not `-u`) so subsequent windows/panes
  # created in this worker session NEVER inherit them from the tmux server's global environment.
  tmux set-environment -t "=$sess" -r CONDUCTOR_EPOCH 2>/dev/null || true
  tmux set-environment -t "=$sess" -r CONDUCTOR_EPOCH_SCOPE 2>/dev/null || true
  tmux set-environment -t "=$sess" -r ANTIGRAVITY_CSRF_TOKEN 2>/dev/null || true
  tmux set-environment -t "=$sess" -r ANTIGRAVITY_LS_ADDRESS 2>/dev/null || true
  tmux set-environment -t "=$sess" -r ANTIGRAVITY_CONVERSATION_ID 2>/dev/null || true
  echo "SESSION_CREATED session=$sess cwd=$workdir run_id=$run_id coordinator=$coord_sess"
}

cmd_send() {
  check_recursion_depth
  local sess="" text="" file="" repo="." do_clear=0 allow_self=0 allow_unknown=0 req_effort="" req_effort_explicit=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --session) [[ $# -ge 2 ]] || die "missing --session value"; sess="$2"; shift 2 ;;
      --text) [[ $# -ge 2 ]] || die "missing --text value"; text="$2"; shift 2 ;;
      --file) [[ $# -ge 2 ]] || die "missing --file value"; file="$2"; shift 2 ;;
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --clear) do_clear=1; shift ;;
      --require-effort) [[ $# -ge 2 ]] || die "missing --require-effort value"; req_effort="$2"; req_effort_explicit=1; shift 2 ;;
      --allow-unknown) allow_unknown=1; shift ;;
      --allow-self) allow_self=1; shift ;;
      *) die "unknown arg for send: $1" ;;
    esac
  done
  [[ -n "$sess" ]] || die "--session is required"
  if [[ -z "$text" && -z "$file" ]]; then
    die "either --text or --file is required"
  fi
  if [[ "$req_effort_explicit" -eq 1 ]]; then
    req_effort="$(printf '%s' "$req_effort" | tr '[:upper:]' '[:lower:]')"
    case "$req_effort" in
      any|low|medium|high|xhigh|max) ;;
      *) die "--require-effort must be low|medium|high|xhigh|max|any (got '$req_effort')" ;;
    esac
  else
    local cfg_path
    cfg_path="$(resolve_config_path "$repo")"
    if [[ -f "$cfg_path" ]]; then
      req_effort="$(python3 -I -B - "$SCRIPT_DIR" "$cfg_path" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl
cfg = cl.load_config(Path(sys.argv[2]), strict=True)
print(cfg.get("default_worker_effort", ""))
PY
)" || die "invalid conductor config at $cfg_path; refusing to disable effort guard"
    fi
  fi
  check_epoch_fence "$repo"
  verify_worker_target "$sess" "$repo" "$allow_self"

  local pre_cap pre_cmd pre_cls pre_state pre_reason pre_vendor
  pre_cap="$(tmux capture-pane -t "=$sess:" -p -S -45 2>/dev/null || true)"
  pre_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
  pre_cls="$(printf '%s' "$pre_cap" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$pre_cmd")"
  pre_state="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("state","UNKNOWN"))' "$pre_cls")"
  pre_reason="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("reason",""))' "$pre_cls")"
  pre_vendor="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("vendor","unknown"))' "$pre_cls")"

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

  local eff_vendor="$pre_vendor"
  local auth_cap="$pre_cap"
  if [[ "$do_clear" -eq 1 ]]; then
    tmux send-keys -t "=$sess:" -l "/clear"
    sleep 0.2
    tmux send-keys -t "=$sess:" Enter
    sleep 1.0
    # Re-classify the post-clear pane unconditionally (never inherit pre-clear vendor or bypass with --allow-unknown).
    # Validate readiness, vendor, and post-clear effort from the exact same fresh capture.
    local clr_try post_cap post_cmd post_cls post_state post_reason post_vendor
    post_cap=""
    post_state="UNKNOWN"
    post_reason="post_clear_timeout"
    post_vendor="unknown"
    for clr_try in 1 2 3 4 5; do
      # Capture ONLY the live visible viewport (no `-S -45` scrollback) so pre-clear banners
      # or cleared-screen `esc to interrupt` spinners pushed into tmux history cannot leak into post-clear state or effort.
      post_cap="$(tmux capture-pane -t "=$sess:" -p 2>/dev/null || true)"
      post_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
      post_cls="$(printf '%s' "$post_cap" | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$post_cmd")"
      post_state="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("state","UNKNOWN"))' "$post_cls")"
      post_reason="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("reason",""))' "$post_cls")"
      post_vendor="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("vendor","unknown"))' "$post_cls")"
      if [[ "$post_state" == "IDLE" ]]; then
        break
      fi
      if [[ "$post_state" == "WAITING_INPUT" ]]; then
        echo "ERROR: session '$sess' entered WAITING_INPUT after /clear (reason=$post_reason); refusing to paste brief." >&2
        exit 1
      fi
      sleep 0.3
    done
    if [[ "$post_state" != "IDLE" ]]; then
      echo "ERROR: session '$sess' did not return to IDLE after /clear (state=$post_state reason=$post_reason); refusing to paste brief." >&2
      exit 1
    fi
    eff_vendor="$post_vendor"
    auth_cap="$post_cap"
  fi

  # Single unified fail-closed effort-enforcement path (shared by normal and --clear sends).
  # Only '--require-effort any' (or empty config with no flag) disables enforcement.
  local det_effort=""
  if [[ -n "$req_effort" && "$req_effort" != "any" ]]; then
    if [[ "$eff_vendor" != "claude" && "$eff_vendor" != "codex" ]]; then
      echo "ERROR: session '$sess' vendor '$eff_vendor' does not expose a verifiable effort banner (required '$req_effort'); refusing to dispatch brief. Pass --require-effort any to override intentionally." >&2
      exit 1
    fi
    if [[ "$do_clear" -eq 1 ]]; then
      # Use the exact post-clear capture verified IDLE above (no pre-clear scrollback inheritance).
      det_effort="$(printf '%s' "$auth_cap" | python3 -I -B "$WATCH_PY" --detect-effort-stdin --vendor "$eff_vendor")"
    elif [[ "$eff_vendor" == "codex" ]]; then
      # Use the exact live capture verified above (Codex footer lives below active prompt).
      det_effort="$(printf '%s' "$auth_cap" | python3 -I -B "$WATCH_PY" --detect-effort-stdin --vendor "$eff_vendor")"
    else
      # Claude startup banner may sit above the bottom 45 lines; capture bounded scrollback and re-verify readiness & vendor on its tail.
      local eff_cap eff_cmd eff_cls eff_state eff_vendor_now
      eff_cap="$(tmux capture-pane -t "=$sess:" -p -S -400 2>/dev/null || true)"
      eff_cmd="$(tmux display-message -p -t "=$sess:" '#{pane_current_command}' 2>/dev/null || true)"
      eff_cls="$(printf '%s' "$eff_cap" | tail -n 45 | python3 -I -B "$WATCH_PY" --classify-stdin --pane-command="$eff_cmd")"
      eff_state="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("state","UNKNOWN"))' "$eff_cls")"
      eff_vendor_now="$(python3 -I -B -c 'import json,sys; print(json.loads(sys.argv[1]).get("vendor","unknown"))' "$eff_cls")"
      if [[ "$eff_state" == "WAITING_INPUT" || ( "$eff_state" != "IDLE" && "$eff_state" != "WORKING" && "$allow_unknown" -ne 1 ) || "$eff_vendor_now" != "claude" ]]; then
        echo "ERROR: session '$sess' changed to state=$eff_state vendor=$eff_vendor_now before dispatch; refusing send." >&2
        exit 1
      fi
      det_effort="$(printf '%s' "$eff_cap" | python3 -I -B "$WATCH_PY" --detect-effort-stdin --vendor "$eff_vendor_now")"
    fi
    local eff_ok
    eff_ok="$(python3 -I -B - "$WATCH_PY" "$det_effort" "$req_effort" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("wl", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print("1" if mod.effort_satisfies(sys.argv[2], sys.argv[3]) else "0")
PY
)"
    if [[ "$eff_ok" != "1" ]]; then
      echo "ERROR: session '$sess' ($eff_vendor) effort is '${det_effort:-unverified}' (required '>=$req_effort'); refusing to dispatch brief. Switch effort (e.g. /effort $req_effort), run --clear to refresh banner, restart worker with --effort $req_effort, or pass --require-effort any." >&2
      exit 1
    fi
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
  if [[ -n "$det_effort" ]]; then
    echo "SENT session=$sess pre_state=$pre_state effort=$det_effort"
  else
    echo "SENT session=$sess pre_state=$pre_state"
  fi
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
  check_epoch_fence "$repo"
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
  check_epoch_fence "$repo"
  verify_worker_target "$sess" "$repo" "$allow_self"
  tmux kill-session -t "=$sess"
  echo "KILLED session=$sess"
}

cmd_rotate_coordinator() {
  check_recursion_depth
  local repo="." vendor="" model="" effort="xhigh" bootstrap="" target_sess="" exec_cmd="" drill=0 cli_mode="auto" skip_perms=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --repo) [[ $# -ge 2 ]] || die "missing --repo value"; repo="$2"; shift 2 ;;
      --vendor) [[ $# -ge 2 ]] || die "missing --vendor value"; vendor="$2"; shift 2 ;;
      --model) [[ $# -ge 2 ]] || die "missing --model value"; model="$2"; shift 2 ;;
      --effort) [[ $# -ge 2 ]] || die "missing --effort value"; effort="$2"; shift 2 ;;
      --mode) [[ $# -ge 2 ]] || die "missing --mode value"; cli_mode="$2"; shift 2 ;;
      --dangerously-skip-permissions) skip_perms=1; shift ;;
      --exec-cmd) [[ $# -ge 2 ]] || die "missing --exec-cmd value"; exec_cmd="$2"; shift 2 ;;
      --bootstrap) [[ $# -ge 2 ]] || die "missing --bootstrap value"; bootstrap="$2"; shift 2 ;;
      --target-session) [[ $# -ge 2 ]] || die "missing --target-session value"; target_sess="$2"; shift 2 ;;
      --drill) drill=1; shift ;;
      *) die "unknown arg for rotate-coordinator: $1" ;;
    esac
  done
  require_tmux
  local python_bin tmux_bin
  python_bin="$(command -v python3 || true)"
  [[ -n "$python_bin" ]] || die "python3 not found on PATH"
  tmux_bin="$(command -v tmux || true)"
  [[ -n "$tmux_bin" ]] || die "tmux not found on PATH"

  local main_root common_dir state_dir cfg default_slug coord_sess cfg_vendor cur_sess
  main_root="$(resolve_main_root "$repo")"
  common_dir="$(resolve_common_dir "$repo" || true)"
  [[ -n "$common_dir" ]] || die "not inside a git repository: $repo"
  state_dir="$common_dir/conductor"
  mkdir -p "$state_dir"
  chmod 700 "$state_dir" 2>/dev/null || true
  cfg="$(resolve_config_path "$repo")"
  default_slug="$(sanitize_slug "$(basename "$main_root")")"
  coord_sess="$(get_configured_coordinator "$repo")"
  cur_sess="$(current_tmux_session)"

  # Always enforce split-brain epoch fence BEFORE drill or live rotation!
  check_epoch_fence "$repo"

  cfg_vendor="$("$python_bin" -I -B - "$SCRIPT_DIR" "$cfg" "$default_slug" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import conductor_lib as cl
try:
    c = cl.load_config(Path(sys.argv[2]), default_slug=sys.argv[3], strict=True)
except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
print(c.get("coordinator_vendor") or "")
PY
)"
  if [[ -z "$vendor" ]]; then
    vendor="${cfg_vendor:-agy}"
  fi
  case "$vendor" in
    agy|claude|codex) ;;
    *) die "--vendor must be agy|claude|codex (got '$vendor')" ;;
  esac
  if [[ "$drill" -eq 1 ]]; then
    if [[ -z "$exec_cmd" ]]; then
      die "--drill requires an explicit inert --exec-cmd '<cmd>' (never spawns a live coordinator)"
    fi
    if [[ -z "$target_sess" ]]; then
      die "--drill requires an explicit scratch --target-session <name> (must differ from coordinator session '$coord_sess')"
    fi
    if [[ "$target_sess" == "$coord_sess" || "$target_sess" == conductor-* || ( -n "$cur_sess" && "$target_sess" == "$cur_sess" ) ]]; then
      die "refusing --drill against live/reserved coordinator session '$target_sess'; pass a scratch session"
    fi
  else
    if [[ -z "$exec_cmd" ]]; then
      if [[ "$vendor" != "agy" ]]; then
        die "built-in rotate-coordinator launcher supports --vendor agy; pass --exec-cmd '<cmd>' explicitly for --vendor $vendor"
      fi
      if [[ -z "$model" ]]; then
        die "built-in --vendor agy rotation requires explicit --model <id> (or pass --exec-cmd '<cmd>')"
      fi
    fi
    if [[ -z "$target_sess" ]]; then
      target_sess="$coord_sess"
    elif [[ "$target_sess" != "$coord_sess" ]]; then
      die "refusing non-drill rotation on non-coordinator session '$target_sess' (configured coordinator='$coord_sess')"
    fi
  fi
  "$tmux_bin" has-session -t "=$target_sess" 2>/dev/null || die "target tmux session '$target_sess' does not exist"

  # Reject --drill targeting a managed live worker session!
  if [[ "$drill" -eq 1 ]]; then
    local tgt_role tgt_depth
    tgt_role="$("$tmux_bin" show-environment -t "=$target_sess" CONDUCTOR_ROLE 2>/dev/null | sed 's/^CONDUCTOR_ROLE=//' || true)"
    tgt_depth="$("$tmux_bin" show-environment -t "=$target_sess" ORCHESTRATOR_DEPTH 2>/dev/null | sed 's/^ORCHESTRATOR_DEPTH=//' || true)"
    if [[ "$tgt_role" == "worker" || ( -n "$tgt_depth" && "$tgt_depth" != "0" && "$tgt_depth" != -* ) ]]; then
      die "refusing --drill against managed worker session '$target_sess' (role=${tgt_role:-unknown} depth=${tgt_depth:-unknown})"
    fi
  fi

  # Capture and pin the exact target pane ID (%N) BEFORE scheduling so switching active panes
  # during the idle-wait window can NEVER kill an unrelated pane.
  local target_pane_id=""
  if [[ -n "${TMUX_PANE:-}" && "$cur_sess" == "$target_sess" ]]; then
    local pane_check
    pane_check="$("$tmux_bin" display-message -p -t "$TMUX_PANE" '#{session_name}|#{pane_id}' 2>/dev/null || true)"
    if [[ "$pane_check" != "${target_sess}|${TMUX_PANE}" ]]; then
      die "TMUX_PANE '$TMUX_PANE' does not belong to target session '$target_sess'"
    fi
    target_pane_id="$TMUX_PANE"
  else
    local pane_list pane_count
    pane_list="$("$tmux_bin" list-panes -s -t "=$target_sess" -F '#{pane_id}' 2>/dev/null || true)"
    pane_count="$(printf '%s\n' "$pane_list" | awk 'NF{c++} END{print c+0}')"
    if [[ "$pane_count" -ne 1 ]]; then
      die "target session '$target_sess' has $pane_count panes; run from inside the target coordinator pane or pass a single-pane session"
    fi
    target_pane_id="$(printf '%s\n' "$pane_list" | awk 'NF{print; exit}')"
  fi
  [[ "$target_pane_id" == %* ]] || die "failed to resolve target pane ID for session '$target_sess'"

  if [[ -z "$bootstrap" ]]; then
    bootstrap="Coordinator lossless rotation handoff: run \`$SCRIPT_DIR/state-ledger.sh audit --repo . && $SCRIPT_DIR/state-ledger.sh recite --repo .\`, reconcile \`## 6. In-Flight & Re-arm\` with active tmux workers and git worktrees, re-arm the single-instance watcher, and continue all active lanes."
  fi

  local repo_scope
  repo_scope="$("$python_bin" -I -B "$SCRIPT_DIR/conductor_lib.py" repo-scope "$cfg")"

  # Prepare helper script and 0600 payload container BEFORE mutating config.json or stopping watchers!
  local helper_script payload_json helper_log
  helper_log="$state_dir/rotate-${target_sess}-$(date +%s)-$$.log"
  helper_script="$(umask 077 && mktemp "$state_dir/rotate-helper.XXXXXX")"
  payload_json="$(umask 077 && mktemp "$state_dir/rotate-payload.XXXXXX")"
  chmod 600 "$helper_script" "$payload_json"

  cat > "$helper_script" <<'PY'
from __future__ import annotations

import json, os, shlex, subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path

os.umask(0o077)
payload_path = sys.argv[1]
self_path = os.path.abspath(__file__)
cfg = {}
try:
    with open(payload_path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
finally:
    try:
        os.remove(payload_path)
    except OSError:
        pass

target_sess = cfg["target_sess"]
target_pane_id = cfg["target_pane_id"]
tmux_bin = cfg.get("tmux_bin") or "tmux"
main_root = cfg["main_root"]
vendor = cfg["vendor"]
model = cfg["model"]
effort = cfg["effort"]
cli_mode = cfg["cli_mode"]
skip_perms = bool(cfg.get("skip_perms", False))
exec_cmd = cfg["exec_cmd"]
bootstrap = cfg["bootstrap"]
old_epoch = int(cfg.get("old_epoch", 0))
new_epoch = int(cfg.get("new_epoch", 0))
repo_scope = cfg["repo_scope"]
drill = bool(cfg["drill"])
cfg_path = cfg["cfg_path"]
cfg_existed = bool(cfg.get("cfg_existed", True))
default_slug = cfg.get("default_slug", "")
script_dir = cfg["script_dir"]
old_conv = cfg.get("old_conv", "")
ls_addr = cfg.get("ls_addr", "")
csrf_tok = cfg.get("csrf_tok", "")
helper_log = cfg["helper_log"]


def log(msg: str) -> None:
    try:
        fd = os.open(helper_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def prune_old_logs() -> None:
    try:
        log_dir = Path(helper_log).parent
        logs = sorted(log_dir.glob("rotate-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in logs[10:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def rollback_epoch_cas() -> None:
    if drill:
        return
    try:
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import conductor_lib as cl

        def _cas(data, _existed):
            if int(data.get("coordinator_epoch") or 0) != new_epoch:
                return False, "skipped_newer_epoch"
            if not cfg_existed:
                return "delete", "deleted_new_config"
            data["coordinator_epoch"] = old_epoch
            return True, "rolled_back"

        res = cl.locked_config_update(Path(cfg_path), _cas, default_slug=default_slug)
        log(f"rollback_epoch result={res} old_epoch={old_epoch} new_epoch={new_epoch}")
    except Exception as exc:
        log(f"rollback_epoch err={type(exc).__name__}")


def conv_rpc(method: str, payload: dict) -> dict | None:
    if not ls_addr or not csrf_tok:
        return None
    req = urllib.request.Request(
        f"http://{ls_addr}/product.v1.ConversationService/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_tok,
        },
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=5) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
    except urllib.error.HTTPError as exc:
        log(f"rpc {method} http_err={exc.code}")
        return None
    except Exception as exc:
        log(f"rpc {method} err={type(exc).__name__}")
        return None


def verify_target_pane_and_epoch() -> bool:
    chk = subprocess.run(
        [tmux_bin, "display-message", "-p", "-t", target_pane_id, "#{session_name}|#{pane_id}"],
        capture_output=True,
        text=True,
    )
    if chk.returncode != 0 or chk.stdout.strip() != f"{target_sess}|{target_pane_id}":
        log(f"pane_verify_failed expected={target_sess}|{target_pane_id} rc={chk.returncode}")
        return False
    if not drill:
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import conductor_lib as cl
        live_cfg = cl.load_config(Path(cfg_path), default_slug=default_slug, strict=True)
        if int(live_cfg.get("coordinator_epoch") or 0) != new_epoch:
            log(f"epoch_verify_failed expected={new_epoch} got={live_cfg.get('coordinator_epoch')}")
            return False
    return True


respawn_succeeded = False
try:
    log(
        f"rotate start target={target_sess} pane={target_pane_id} vendor={vendor} "
        f"epoch={new_epoch} drill={drill} model={model or '-'} effort={effort}"
    )
    if not drill and not exec_cmd and vendor == "agy" and old_conv and ls_addr and csrf_tok:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            res = conv_rpc("GetConversation", {"conversationId": old_conv})
            st_obj = res.get("state") if isinstance(res, dict) else None
            st = st_obj.get("runState", "") if isinstance(st_obj, dict) else ""
            if st == "RUN_STATE_IDLE":
                log("old conversation reached RUN_STATE_IDLE")
                break
            time.sleep(0.5)
        else:
            log("old conversation did not reach IDLE in 30s; proceeding with respawn")
        conv_rpc("UpdateConversation", {"conversationId": old_conv, "annotations": {"archived": True}})
        log("archived old conversation")
    else:
        time.sleep(0.3)

    if not verify_target_pane_and_epoch():
        rollback_epoch_cas()
    else:
        if drill:
            # Drill mode MUST remain completely inert: never grant live epoch or coordinator credentials!
            env_prefix = (
                "unset CONDUCTOR_EPOCH CONDUCTOR_EPOCH_SCOPE "
                "ANTIGRAVITY_CSRF_TOKEN ANTIGRAVITY_LS_ADDRESS ANTIGRAVITY_CONVERSATION_ID; "
                "export CONDUCTOR_DRILL=1; "
            )
            shell_cmd = env_prefix + exec_cmd
        else:
            env_prefix = (
                f"export CONDUCTOR_EPOCH={shlex.quote(str(new_epoch))} "
                f"CONDUCTOR_EPOCH_SCOPE={shlex.quote(str(repo_scope))}; "
            )
            if exec_cmd:
                shell_cmd = env_prefix + exec_cmd
            else:
                perm_flag = "--dangerously-skip-permissions " if skip_perms else ""
                shell_cmd = (
                    env_prefix
                    + f"exec agy --model {shlex.quote(model)} --effort {shlex.quote(effort)} "
                    + f"--mode {shlex.quote(cli_mode)} {perm_flag}"
                    + f"--prompt-interactive {shlex.quote(bootstrap)}"
                )
        r = subprocess.run(
            [tmux_bin, "respawn-pane", "-k", "-t", target_pane_id, "-c", main_root, shell_cmd],
            capture_output=True,
            text=True,
        )
        err_snip = " ".join((r.stderr or "").split())[:160]
        log(f"respawn rc={r.returncode} pane={target_pane_id} stderr={err_snip or '-'}")
        if r.returncode == 0:
            respawn_succeeded = True
        else:
            rollback_epoch_cas()
except BaseException as exc:
    log(f"helper_exception err={type(exc).__name__}")
    if not respawn_succeeded:
        rollback_epoch_cas()
finally:
    prune_old_logs()
    try:
        os.remove(self_path)
    except OSError:
        pass
PY

  local old_epoch=0 new_epoch=0 cfg_existed=1
  if [[ "$drill" -eq 0 ]]; then
    # Stop default watcher and any repo-local .runtime/*/watch.lock cleanly by exact locked PID
    if ! "$python_bin" -I -B "$WATCH_PY" --repo "$main_root" --stop >/dev/null; then
      rm -f "$helper_script" "$payload_json"
      die "failed to stop default watcher before rotation"
    fi
    local rt_wl
    for rt_wl in "$main_root"/.runtime/*/watch.lock; do
      [[ -f "$rt_wl" ]] || continue
      if ! "$python_bin" -I -B "$WATCH_PY" --repo "$main_root" --lock-file "$rt_wl" --stop >/dev/null; then
        rm -f "$helper_script" "$payload_json"
        die "failed to stop watcher holding $rt_wl before rotation"
      fi
    done
    # Enforce fail-closed rotation checkpoint BEFORE mutating epoch or respawning
    if ! "$STATE_SH" checkpoint-check --repo "$main_root" --rotate; then
      rm -f "$helper_script" "$payload_json"
      exit 1
    fi
  fi

  # Single atomic handoff: install signal handlers BEFORE publishing coordinator_epoch so ANY
  # interruption, exception, payload write error, command build error, or tmux run-shell failure
  # between epoch bump and handoff cleanly unlinks temp files and rolls back coordinator_epoch via CAS.
  "$python_bin" -I -B - \
    "$SCRIPT_DIR" "$cfg" "$common_dir" "$default_slug" "$coord_sess" \
    "$target_sess" "$target_pane_id" "$tmux_bin" "$python_bin" "$main_root" \
    "$vendor" "$model" "$effort" "$cli_mode" "$skip_perms" "$exec_cmd" "$bootstrap" \
    "$repo_scope" "$drill" "$helper_script" "$payload_json" "$helper_log" <<'PY'
import json, os, shlex, signal, subprocess, sys
from pathlib import Path

(
    script_dir, cfg_s, common_dir_s, default_slug, coord_sess,
    target_sess, target_pane_id, tmux_bin, python_bin, main_root,
    vendor, model, effort, cli_mode, skip_perms_s, exec_cmd, bootstrap,
    repo_scope, drill_s, helper_script, payload_json, helper_log,
) = sys.argv[1:23]

sys.path.insert(0, script_dir)
import conductor_lib as cl

cfg_path = Path(cfg_s)
common_dir = Path(common_dir_s)
drill = drill_s == "1"

bumped = False
scheduled = False
old_epoch = int(os.environ.get("CONDUCTOR_EPOCH") or "0") if drill else 0
new_epoch = old_epoch
cfg_existed = True
in_critical = False
pending_sig = []


def _sig_handler(signum, _frame):
    if in_critical or scheduled:
        pending_sig.append(signum)
        return
    raise KeyboardInterrupt(f"signal {signum}")


for _sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(_sig, _sig_handler)


def _rollback_and_cleanup():
    global in_critical
    if scheduled:
        return
    in_critical = True
    for fp in (helper_script, payload_json):
        try:
            os.unlink(fp)
        except OSError:
            pass
    if bumped and not drill:
        def _cas(data, _ex):
            if int(data.get("coordinator_epoch") or 0) != new_epoch:
                return False, None
            if not cfg_existed:
                return "delete", None
            data["coordinator_epoch"] = old_epoch
            return True, None
        try:
            cl.locked_config_update(cfg_path, _cas, default_slug=default_slug)
        except Exception:
            pass


try:
    if not drill:
        def _bump(data, existed):
            active_ops = cl.probe_active_operations(common_dir)
            if active_ops:
                raise RuntimeError("BLOCKED: " + "; ".join(active_ops))
            old_e = int(data.get("coordinator_epoch") or 0)
            new_e = old_e + 1
            data["coordinator_epoch"] = new_e
            if not data.get("project_slug"):
                data["project_slug"] = default_slug
            if not data.get("coordinator_session"):
                data["coordinator_session"] = coord_sess or f"conductor-{data['project_slug']}"
            if not data.get("coordinator_vendor") and vendor:
                data["coordinator_vendor"] = vendor
            return True, (old_e, new_e, existed)

        in_critical = True
        try:
            old_epoch, new_epoch, cfg_existed = cl.locked_config_update(
                cfg_path, _bump, default_slug=default_slug, require_epoch=True
            )
            bumped = True
        finally:
            in_critical = False
        if pending_sig:
            raise KeyboardInterrupt(f"signal {pending_sig[0]}")

    payload = {
        "target_sess": target_sess,
        "target_pane_id": target_pane_id,
        "tmux_bin": tmux_bin,
        "main_root": main_root,
        "vendor": vendor,
        "model": model,
        "effort": effort,
        "cli_mode": cli_mode,
        "skip_perms": skip_perms_s == "1",
        "exec_cmd": exec_cmd,
        "bootstrap": bootstrap,
        "old_epoch": old_epoch,
        "new_epoch": new_epoch,
        "repo_scope": repo_scope,
        "drill": drill,
        "cfg_path": cfg_s,
        "cfg_existed": cfg_existed,
        "default_slug": default_slug,
        "script_dir": script_dir,
        "old_conv": os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""),
        "ls_addr": os.environ.get("ANTIGRAVITY_LS_ADDRESS", ""),
        "csrf_tok": os.environ.get("ANTIGRAVITY_CSRF_TOKEN", ""),
        "helper_log": helper_log,
    }
    with open(payload_json, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)

    run_cmd = " ".join(shlex.quote(a) for a in (python_bin, "-I", "-B", helper_script, payload_json))
    in_critical = True
    try:
        res = subprocess.run([tmux_bin, "run-shell", "-b", run_cmd], capture_output=True, text=True, timeout=15)
        if res.returncode == 0:
            scheduled = True
    finally:
        in_critical = False
    if not scheduled:
        if pending_sig:
            raise KeyboardInterrupt(f"signal {pending_sig[0]}")
        err_msg = " ".join((res.stderr or "").split())[:160]
        raise RuntimeError(f"tmux run-shell -b failed rc={res.returncode}: {err_msg or '-'}")
    print(
        f"ROTATE_SCHEDULED target={target_sess} pane={target_pane_id} vendor={vendor} "
        f"epoch={new_epoch} scope={repo_scope} drill={1 if drill else 0} log={helper_log}"
    )
except PermissionError as exc:
    _rollback_and_cleanup()
    sys.stderr.write(str(exc) + "\n")
    sys.exit(77)
except KeyboardInterrupt as exc:
    if scheduled:
        sys.exit(0)
    _rollback_and_cleanup()
    sys.stderr.write(f"ERROR: interrupted before rotation handoff ({exc}); rolled back coordinator_epoch={old_epoch}\n")
    sys.exit(130)
except ValueError as exc:
    _rollback_and_cleanup()
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(2)
except BaseException as exc:
    if scheduled:
        sys.exit(0)
    _rollback_and_cleanup()
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(1)
PY
}

sub="${1:-}"
[[ -n "$sub" ]] || { sed -n '2,17p' "$0"; exit 2; }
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
  rotate-coordinator) cmd_rotate_coordinator "$@" ;;
  -h|--help) sed -n '2,17p' "$0" ;;
  *) die "unknown subcommand '$sub'" ;;
esac
