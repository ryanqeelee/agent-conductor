#!/usr/bin/env bash
# Fail-closed wrapper around `review_runner.py` (macOS + Linux, zero tmux required).
# Enforces ORCHESTRATOR_DEPTH circuit breaker before handing off to Python supervisor.
#
# Usage:
#   run-readonly-review.sh --vendor <claude|codex|agy> --model <id> \
#     --prompt <file> --out <file> [--cwd <dir>] [--effort high] [--tag name] \
#     [--timeout 900] [--diff BASE..SRC] [--add-dir <dir>] [--proxy-mode auto|inherit|direct|env-file] \
#     [--keep-session] [--resume <id>] [--overwrite] [--allow-non-git] [--strict-verdict]

set -euo pipefail

# Strict fail-closed recursion circuit breaker (immune to bash arithmetic eval tricks like "1-1").
case "${ORCHESTRATOR_DEPTH-}" in
  ""|0) ;;
  *)
    echo "BLOCKED: ORCHESTRATOR_DEPTH=${ORCHESTRATOR_DEPTH} (only empty or 0 allowed). Dispatched workers/reviewers may not spawn cross-vendor lanes." >&2
    exit 77
    ;;
esac

script_dir="$(cd -P -- "$(dirname -- "$0")" && pwd -P)"
exec python3 -I -B "${script_dir}/review_runner.py" "$@"
