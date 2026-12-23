# agent-conductor (`conductor` v2)

Cross-platform (**macOS + Linux**, Bash 3.2+ safe), zero-third-party-dependency multi-vendor AI coding coordination skill for orchestrating **`agy` (Gemini)**, **`claude` (Claude Code)**, and **`codex` (OpenAI Codex)** from one vendor-neutral coordinator session.

Built with pure Bash + Python 3.9+ stdlib (`kqueue` on macOS, `inotify` via `libc` on Linux, `fcntl.flock` mutexes, `tmux` warm lanes, and isolated read-only headless review sandboxes).

---

## For AI Agents: Automated Installation & Environment Setup

If a human user points you at this repository and asks you to install and verify `conductor` on their macOS or Linux machine, execute the following deterministic steps in order.

### Step 1. Check OS & System Prerequisites

Requirements:
- `git >= 2.28` (worktree, `--git-common-dir`, and `git init -b`)
- `bash` (compatible with stock macOS Bash 3.2+ and Linux Bash 4+/5+)
- `python3 >= 3.9` (stdlib only — zero `pip` packages needed; provides `fcntl.flock`, `kqueue`/`inotify`, and process supervision)
- `tmux` (required for interactive warm lanes; optional for headless review/council only)
- Optional: `node` / `npm` (`npx`) only if installing companion skills via `npx skills add`
- At least **2 distinct capability-ready vendor CLIs** installed and authenticated by the user:
  - **Claude Code (`claude`)**: install per [Anthropic Claude Code docs](https://docs.anthropic.com/en/docs/claude-code)
  - **OpenAI Codex (`codex`)**: install per [OpenAI Codex CLI docs](https://github.com/openai/codex)
  - **Google Antigravity (`agy`)**: install per Antigravity CLI docs

Install missing OS packages (only after confirming with the user if package installation requires approval/sudo):
- **macOS (Homebrew)**: `brew install git python3 tmux`
- **Debian / Ubuntu**: `sudo apt update && sudo apt install -y git python3 tmux`
- **RHEL / Fedora**: `sudo dnf install -y git python3 tmux`

### Step 2. Install Canonical Skill & Multi-CLI Symlinks

Install the repository into the canonical shared skill path `~/.agents/skills/conductor` and symlink it so all three vendor CLIs discover the exact same skill directory (zero duplicate copies). The snippet below refuses to overwrite an existing non-git directory or non-symlink target without explicit human action:

```bash
mkdir -p "$HOME/.agents/skills" "$HOME/.claude/skills" "$HOME/.codex/skills"

TARGET="$HOME/.agents/skills/conductor"
if [ -d "$TARGET/.git" ]; then
  git -C "$TARGET" pull --ff-only
elif [ -e "$TARGET" ]; then
  echo "STOP: $TARGET already exists and is not a git clone. Back up or remove it manually before cloning." >&2
  exit 1
else
  git clone https://github.com/ryanqeelee/agent-conductor.git "$TARGET"
fi

chmod +x "$TARGET"/scripts/*.sh \
         "$TARGET"/scripts/*.py \
         "$TARGET"/tests/*.sh

# Symlink for Claude Code and Codex (Antigravity `agy` auto-discovers ~/.agents/skills/)
for link in "$HOME/.claude/skills/conductor" "$HOME/.codex/skills/conductor"; do
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    echo "STOP: $link exists and is not a symlink. Back up or remove it manually before linking." >&2
    exit 1
  fi
  ln -sfn ../../.agents/skills/conductor "$link"
done
```

> **Note on recursion safety, epoch fencing & enforcement boundary**: `SKILL.md` sets `disable-model-invocation: true`. Coordinator-only mutating/dispatching entrypoints enforce a fail-closed `ORCHESTRATOR_DEPTH` circuit breaker (`exit 77` whenever `ORCHESTRATOR_DEPTH` is non-empty and not `0`): `run-readonly-review.sh` / `review_runner.py`, `tmux-lane.sh` (`slug --set`/`config`/`ensure`/`send`/`answer`/`kill`/`rotate-coordinator`), `squash-to-main.sh`, and `state-ledger.sh init`. Top-level coordinators (`ORCHESTRATOR_DEPTH` unset or `0`) are additionally governed by the `CONDUCTOR_EPOCH` split-brain fence (`exit 77` across all those commands plus `state-ledger.sh audit|checkpoint-check|status` whenever `CONDUCTOR_EPOCH` disagrees with `config.json`'s `coordinator_epoch` — including unset gen-0 shells once `coordinator_epoch > 0`, scoped by `CONDUCTOR_EPOCH_SCOPE = sha256(realpath(<git-common-dir>))[:16]`; moving a repository on disk changes this scope hash). Workers (`ORCHESTRATOR_DEPTH=1`) retain legitimate access to `heavy-lock.sh` and read-only helpers (`verify-branch.sh`, `state-ledger.sh recite|audit|status`, `tmux-lane.sh slug|peek|list`).

### Step 3. Probe Capabilities & Companion Skills

Run the built-in capability probe (read-only; never calls LLM APIs or reads credentials):

```bash
~/.agents/skills/conductor/scripts/check-env.sh --mode interactive --show-install
```

- Review any `[MISS]` items (required binaries) and `[WARN]` items (optional/companion skills from [`companion-skills.json`](companion-skills.json)).
- **Companion skills**: `codebase-design`, `improve-codebase-architecture`, `domain-modeling`, `code-review`, `tdd`, `diagnosing-bugs`, `resolving-merge-conflicts` (recommended), plus `cua-driver` (optional for GUI/browser walkthroughs). Ask the user before running external `npx skills add ...` or binary installers printed by `--show-install`.
- **Optional proxy snapshot** (only if your host subshell injects TLS-MITM proxy variables that break vendor CLIs): run once inside a clean login shell:
  ```bash
  ~/.agents/skills/conductor/scripts/check-env.sh --snapshot-env
  ```
  This saves only approved proxy/CA variable names to `~/.agents/state/conductor/host.env` atomically with `0600` permissions, and refuses any proxy URL containing embedded credentials (`user:pass@`).

### Step 4. Verify Installation with Built-In Self-Tests

Run all four automated test suites (local stubs + temporary git repos + isolated test tmux socket — zero network or LLM calls):

```bash
python3 ~/.agents/skills/conductor/tests/test_review_runner.py
python3 ~/.agents/skills/conductor/tests/test_state_ledger.py
python3 ~/.agents/skills/conductor/tests/test_watch_and_tmux.py
bash    ~/.agents/skills/conductor/tests/test_git_and_lock.sh
```

All tests MUST exit `0`. Report the environment probe summary and test counts to the user.

### Step 5. Optional Global Instruction Snippet (Anti-Amnesia on Compaction)

To ensure top-level coordinator sessions automatically recover state after context compaction or machine sleep, add this one-liner to your agent's global instructions (e.g., `~/.gemini/GEMINI.md`, `~/.claude/CLAUDE.md`, or `~/.codex/AGENTS.md`):

> In a top-level session (`ORCHESTRATOR_DEPTH` unset or `0`), whenever `<git-common-dir>/conductor/state.md` exists, run `~/.agents/skills/conductor/scripts/state-ledger.sh audit --repo .` and `recite --repo .` first on resume or after automatic context compaction before taking action.

---

## Core Architecture & Design Principles

### 1. Vendor-Neutral Flat Star Topology (Depth = 1)

| Session | Role | Spawn & Guard |
|---|---|---|
| `conductor-<project>` | Top-level coordinator (runs on any vendor CLI chosen by the user) | Human-started; protected against accidental `send`/`answer`/`kill` even outside `tmux`, and automatically excluded from worker watchers |
| `agy-<project>`, `claude-<project>`, `codex-<project>` | Symmetrical on-demand leaf implementation workers | Created by `tmux-lane.sh ensure` with `ORCHESTRATOR_DEPTH=1`, `CONDUCTOR_ROLE=worker`, `CONDUCTOR_RUN_ID`, and `CONDUCTOR_COORDINATOR` injected **at process creation**; existing sessions are verified before reuse |
| `<vendor>-<project>-<role>` | Optional isolated specialists (e.g., blind evaluation / comparison) | Explicitly registered in `<git-common-dir>/conductor/config.json` `specialists` (exact membership — never prefix-collides across hyphenated slugs) |
| Headless processes (`run-readonly-review.sh`) | Independent cross-vendor code reviews, pre-code seam checks, and multi-vendor councils | Ephemeral isolated process groups with read-only sandboxes (including on resume), content-hashed git-tree tripwire, private diff-pack directories, process-group timeout reaping, and positive single-vendor CLI/model validation |

All per-repository runtime state lives under `<git-common-dir>/conductor/` (`config.json`, `state.md`, `archive.md`, `watch-state.json`, `heavy.log`), so it is **shared across all linked worktrees and 100% invisible to `git status`**.

### 2. Fixed Hard Invariants vs. Adaptive Empirical Defaults

- **Fixed hard invariants** (evaluated by a bounded 2-seat cross-vendor council before any change; a council cannot waive human user authority or mandatory safety boundaries):
  1. Flat star authority (`ORCHESTRATOR_DEPTH=1` leaf guard on coordinator actions).
  2. Single-vendor CLI pairing (`agy`=Gemini, `claude`=Claude, `codex`=GPT with positive model-family validation on `--model` and `--fallback-model`).
  3. Isolated `.worktrees/<branch>` per writer with explicit component-aware file ownership globs.
  4. One authoritative heavy-work serializer per repository (`heavy-lock.sh` fails closed with `rc=75` unconditionally whenever `config.json` declares a repo-native `heavy_lock_cmd`).
  5. Independent cross-vendor review (Author vendor ≠ Reviewer vendor; `execution_status` separated from `review_verdict`).
  6. Structured `protocol: 2` YAML worker receipts, backed by automated primary-state checks (`verify-branch.sh`, `heavy-lock.sh` logs) plus direct coordinator diff & log inspection.
  7. Exact full 40-hex `(base_sha, source_sha, source_tree)` single-squash landing.
- **Adaptive, task-dependent defaults (never permanent dogma)**:
  - Vendor task-routing preferences and native CLI features (`Orchestrator`, within-vendor tiering, `/run-workflow`, `/boost`, `/swarm`) are empirical defaults updated continuously from observed outcomes (receipt claim integrity, first-pass review acceptance, constraint fidelity, wall time, heavy-queue wait). Multi-agent/nested native modes start conservative until containment is demonstrated on-task, and are promoted or demoted strictly on evidence.

### 3. Five-Invariant Council Gate Threshold

Convene a bounded 1-round, ≥2-seat cross-vendor council before modifying (and post-implementation for major collaboration-protocol upgrades) any of:
1. **Authority** (who dispatches, owns state, lands, or deploys)
2. **Isolation** (recursion depth, vendor boundaries, ownership, or protected data)
3. **Resource safety** (heavy lock identity, concurrency limits, cancellation)
4. **Acceptance integrity** (reviewer independence, receipt evidence, merge gates)
5. **Shared protocol semantics** across live sessions

Routine tweaks (copy, fixture-backed classifier updates, status formatting, evidence-based vendor routing updates) remain ordinary engineering changes.

---

## Per-Repository Quick Start

Inside any clean Git repository (with `main` checked out):

```bash
SCRIPTS="$HOME/.agents/skills/conductor/scripts"

# 1. Configure project slug, coordinator identity, and optional repo-native heavy serializer
"$SCRIPTS/tmux-lane.sh" config --repo . \
  --set-slug myproj \
  --set-coordinator-vendor agy \
  --set-heavy-lock ""   # or e.g. "tools/heavy.sh" if your repo already has one

# 2. Initialize bounded rolling state ledger (<=120 lines, git-invisible)
"$SCRIPTS/state-ledger.sh" init --repo . --project myproj

# 3. Ensure .worktrees/ is excluded locally (never dirties tracked .gitignore)
COMMON_DIR="$(git rev-parse --git-common-dir)"
grep -qxF '.worktrees/' "$COMMON_DIR/info/exclude" 2>/dev/null || echo '.worktrees/' >> "$COMMON_DIR/info/exclude"

# 4. Create an isolated worktree for a vertical slice and spawn an on-demand leaf worker
BASE="$(git rev-parse --verify refs/heads/main)"
git worktree add .worktrees/feat-auth -b feat-auth "$BASE"
"$SCRIPTS/tmux-lane.sh" ensure --repo . --vendor claude --cwd .worktrees/feat-auth --cmd "claude"

# 5. View derived single-page status (<=40 lines, zero daemon/DB)
"$SCRIPTS/state-ledger.sh" status --repo .

# 6. Check coordination docs & active workers once (or run without --once in background)
python3 -I -B "$SCRIPTS/watch-lanes.py" --repo . --watch ".runtime/*/coord.md" --from-config --once

# 7. After the worker commits in .worktrees/feat-auth, run an independent cross-vendor read-only review
SRC="$(git -C .worktrees/feat-auth rev-parse --verify HEAD)"
REVIEW_DIR="$(mktemp -d)"
chmod 700 "$REVIEW_DIR"
cat > "$REVIEW_DIR/review-brief.md" <<'EOF'
Review BASE..SRC for correctness, architecture, and test integrity.
First line MUST be exactly VERDICT: PASS | VERDICT: PASS_WITH_MINOR | VERDICT: BLOCK.
EOF

"$SCRIPTS/run-readonly-review.sh" \
  --vendor codex --model gpt-6.3-astra \
  --cwd .worktrees/feat-auth \
  --diff "${BASE}..${SRC}" \
  --prompt "$REVIEW_DIR/review-brief.md" \
  --out "$REVIEW_DIR/review-out.md" \
  --keep-session --strict-verdict

# 8. Verify branch primary state (clean worktree, HEAD==SRC, strict ownership, zero deleted tests)
"$SCRIPTS/verify-branch.sh" --base "$BASE" --source "$SRC" \
  --worktree .worktrees/feat-auth --allow 'src/auth/**'

# 9. ONLY after step 7 passes (--strict-verdict exit 0) AND explicit user authorization to land on main:
"$SCRIPTS/squash-to-main.sh" --branch feat-auth \
  --expected-base "$BASE" --expected-source "$SRC" \
  --message "feat(auth): implement auth slice" --cleanup
rm -rf "$REVIEW_DIR"
```

---

## Repository Layout

| Path | Purpose |
|---|---|
| [`SKILL.md`](SKILL.md) | Core Conductor v2 skill specification (loaded on explicit human invocation) |
| [`companion-skills.json`](companion-skills.json) | Machine-readable manifest of recommended & optional companion skills |
| [`agents/openai.yaml`](agents/openai.yaml) | Codex skill metadata (`allow_implicit_invocation: false`) |
| [`references/briefs.md`](references/briefs.md) | Protocol v2 worker (with YAML receipt), reviewer, and council brief templates |
| [`references/runtime-patterns.md`](references/runtime-patterns.md) | Topology, cutover protocol, adaptive native CLI guardrails, quota sensing, memory/status, and cleanup |
| [`references/gates-and-review.md`](references/gates-and-review.md) | Pre-code seam checks, cross-vendor review rules, receipt audit, UI walkthrough gate, and 5-invariant council gate |
| [`scripts/conductor_lib.py`](scripts/conductor_lib.py) | Shared stdlib module: strict config loader, exact project session membership, URL credential guard, sanitization |
| [`scripts/check-env.sh`](scripts/check-env.sh) | Read-only macOS/Linux prerequisite, CLI capability, watcher-backend, companion-skill, and proxy snapshot probe |
| [`scripts/tmux-lane.sh`](scripts/tmux-lane.sh) | Config (`default_worker_effort`), worker-only spawn (`ensure` with spawn-time depth=1 & reuse checks), effort-guarded exact-target `send`/`peek`/`answer`/`list`/`kill`, coordinator protection, and split-brain-fenced `rotate-coordinator` |
| [`scripts/watch-lanes.py`](scripts/watch-lanes.py) | Cross-platform zero-token watcher (`kqueue` / `inotify` / `poll`) + passive TUI confirmation & pane-effort detector (`--from-config` dynamic refresh, `--reset-tmux-fps`, `--stop`, `rc=73` live-lock guard) |
| [`scripts/run-readonly-review.sh`](scripts/run-readonly-review.sh) & [`scripts/review_runner.py`](scripts/review_runner.py) | Hardened headless read-only reviewer/council supervisor (depth & epoch guards, positive single-vendor model validation, resume sandbox parity, `agy -p=` / oversized prompt spill, `.raw.md` malformed-verdict sidecar, `--diff`, `--add-dir`, content-hashed git tripwire, process-group timeout reaping) |
| [`scripts/state-ledger.sh`](scripts/state-ledger.sh) | Bounded `<=120`-line anti-amnesia ledger (`init`/`recite`/`audit`/`checkpoint-check [--rotate]`/`rotation-status`) + `<=40`-line derived `status` overview with silent single-line `RED_LIGHTS` (rotation + optional RSI Class A pure-friction surface) |
| [`scripts/heavy-lock.sh`](scripts/heavy-lock.sh) | Cross-platform Python `fcntl.flock` heavy-job serializer with post-lock git evidence, non-blocking drain, process-group reaping, re-entrancy guard, and unconditional `rc=75` single-serializer guard |
| [`scripts/verify-branch.sh`](scripts/verify-branch.sh) | Primary-state branch audit (clean worktree + HEAD binding, `--no-renames -z`, component-aware ownership globs, test-deletion, production test-branch block `--allow-test-branch`, `TEST_DELTA_MANIFEST` assertion-deletion scan, active Git hook inspection) |
| [`scripts/squash-to-main.sh`](scripts/squash-to-main.sh) | Coordinator-only (`rc=77` depth & epoch guards) exact 40-hex SHA-bound single-squash landing with fail-closed `fcntl.flock` merge lock, clean-worktree guard, `Squashed-From` trailer, and atomic conditional `--cleanup` |
| [`tests/`](tests/) | Automated local unit & integration test suite (`test_review_runner.py`, `test_state_ledger.py`, `test_watch_and_tmux.py`, `test_git_and_lock.sh`) |

---

## Platform Matrix

| Capability | macOS (`Darwin`) | Linux |
|---|---|---|
| Shell compatibility | Stock Bash 3.2+ and Homebrew Bash 5+ | Bash 4+ / 5+ |
| File-event watcher | Native kernel `select.kqueue()` (`KQ_FILTER_VNODE`) | Native kernel `inotify` via Python `ctypes` (`libc.so.6`) + `poll` fallback |
| Heavy-job & merge mutex | Python stdlib `fcntl.flock` | Python stdlib `fcntl.flock` |
| Single-watcher lock | Python stdlib `fcntl.flock` | Python stdlib `fcntl.flock` |
| Warm interactive lanes | `tmux` (`load-buffer` + `paste-buffer -p`, exact `=<sess>:` targeting) | Identical |
| External Python deps | None (Python 3.9+ stdlib only) | None (Python 3.9+ stdlib only) |

---

## Security & Authority Boundaries

- **Zero privilege escalation**: Invoking `conductor` never expands permissions beyond what the human user explicitly authorized (`git push`, PRs, deploys, destructive cleanup, and production mutations still require explicit user approval).
- **Proxy & credential hygiene**: `check-env.sh --snapshot-env` records only the approved network/CA variable allowlist atomically (`0600`) and rejects proxy URLs containing embedded credentials (`user:pass@`); `review_runner.py --proxy-mode env-file` imports only that same allowlist and never prints secrets.
- **Fail-closed isolation**: Coordinator-only dispatch/mutation entrypoints reject non-zero `ORCHESTRATOR_DEPTH` (`exit 77`); headless reviewers verify HEAD, full-repo lock-free `git --no-optional-locks ls-files --stage -z` index digest, porcelain status, and SHA-256 hashes of modified/untracked files before and after execution (triggering `READONLY_VIOLATION` `rc=78` on tracked or untracked git working-tree mutations; git-ignored files outside git tracking and internal contents of nested git repos or dirty submodules remain governed by the vendor CLI's OS/tool sandbox).

## License

MIT — see [`LICENSE`](LICENSE).
