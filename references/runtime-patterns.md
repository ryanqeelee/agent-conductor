# Runtime Patterns: Topology, Cutover, Native Capabilities, Quotas, Memory & Cleanup

Load this reference when managing sessions, performing protocol cutovers, tuning native CLI features, checking quotas, optimizing prompt caches, recovering after compaction/interruption, or cleaning up completed lanes.

## 1. Session Topology & Modes (Headless First, Vendor-Neutral Coordinator)

| Role / Task | Mode & Session Naming | Why |
|---|---|---|
| Top-level coordinator (human-started, any vendor) | Warm `tmux` session **`conductor-<project>`** | Vendor-neutral identity survives coordinator vendor handovers without breaking watchers or scripts |
| Long-running implementation writer or human-interactive debugging | On-demand warm `tmux` session **`<vendor>-<project>`** (`agy-<project>`, `claude-<project>`, `codex-<project>`) launched with `ORCHESTRATOR_DEPTH=1` at spawn | Symmetrical worker pool, real-time human observability, interactive steering, `/clear` between PRs |
| Isolated specialist (e.g., blind evaluation / read-only comparison) | Optional named `tmux` session **`<vendor>-<project>-<role>`** registered in `config.json` `specialists` | Explicit data/permission boundary without polluting standard worker slots |
| Pre-code seam check, cross-vendor review, council seat, quick audit | **Headless one-shot** (`scripts/run-readonly-review.sh`, backgrounded) | Hardened read-only sandbox, isolated process group, timeout reaping, zero TUI fragility |
| Multi-round re-review on the same PR | **Headless with `--keep-session` + `--resume <session_id>`** (never `--last` / `--continue`) | Retains context cleanly without screen scraping |
| Read-only exploration on coordinator's own vendor | **Host native subagent** (when available) | Zero CLI cold start, native completion wakeup |

### Single-Source Config (`<git-common-dir>/conductor/config.json`) & Cross-Platform Helpers

- **Platform-optimal tool selection (macOS + Linux, zero pip deps)**:

  | Capability | macOS (`Darwin`) | Linux | Script |
  |---|---|---|---|
  | Heavy-job mutex | Python stdlib `fcntl.flock` | Python stdlib `fcntl.flock` | `scripts/heavy-lock.sh` (or repo `heavy_lock_cmd`) |
  | File-event watcher | Kernel `select.kqueue()` (`KQ_FILTER_VNODE`) | Native kernel `inotify` via `ctypes` (`libc.so.6`) + `poll` fallback | `scripts/watch-lanes.py` |
  | Single-watcher lock | `fcntl.flock` | `fcntl.flock` | `scripts/watch-lanes.py` |
  | Warm-lane control & paste | `tmux load-buffer` + `paste-buffer -p` + `Enter` (exact `=<sess>:` targeting) | Identical (`tmux`) | `scripts/tmux-lane.sh` |

- **Config schema (`protocol_version: 2`)**:
  ```json
  {
    "protocol_version": 2,
    "project_slug": "demo",
    "coordinator_session": "conductor-demo",
    "coordinator_vendor": "agy",
    "coordinator_epoch": 0,
    "default_worker_effort": "high",
    "heavy_lock_cmd": "tools/heavy.sh",
    "specialists": ["claude-demo-eval"]
  }
  ```
  - Read/update via `scripts/tmux-lane.sh config --repo . [--set-slug ...] [--set-coordinator-session ...] [--set-coordinator-vendor agy|claude|codex] [--set-default-effort high|xhigh|max|medium|low|""] [--set-heavy-lock ...] [--set-specialists ...]`.
  - **Effort-level pre-dispatch guard**: When `default_worker_effort` is configured (or `--require-effort <lvl>` is passed), `tmux-lane.sh send` inspects anchored live TUI chrome via `detect_pane_effort` (re-verifying pane readiness & effort after `--clear`) and fails closed whenever the vendor is unsupported, effort evidence is unavailable, or detected effort ordinally falls below required (`low < default=medium < high < xhigh=max`; pass `--require-effort any` to override intentionally).
  - Default `project_slug` derives from the **main repo root** (`<git-common-dir>` parent), never from a linked worktree folder name.
  - `tmux-lane.sh ensure` is **worker-only** (`agy|claude|codex`; refuses `conductor`), injects `ORCHESTRATOR_DEPTH=1`, `CONDUCTOR_ROLE=worker`, `CONDUCTOR_RUN_ID`, and `CONDUCTOR_COORDINATOR` **at process creation**, and verifies existing sessions before reuse.
  - `tmux-lane.sh send|answer|kill` refuse to run from depth-1 processes (`rc=77`) and refuse to target `coordinator_session` / `conductor-*` even when invoked outside tmux.
- **First interactive setup (ask once, then persist)**:
  1. Run `scripts/tmux-lane.sh slug --repo .`.
  2. If `status=configured` (or matching project sessions already exist), reuse silently.
  3. If `status=default` on first interactive setup, ask the user once with the default pre-suggested (previewing `conductor-<slug>` + on-demand worker panes), then persist via `scripts/tmux-lane.sh config --set-slug <slug> --set-coordinator-vendor <vendor>`.
  4. Standalone headless reviews/councils skip this prompt completely.

### Clean Protocol / Topology Cutover (When Migrating Live Sessions)

1. **Wait for a clean boundary** (no mid-landing squash or active heavy gate); run `scripts/state-ledger.sh checkpoint-check`.
2. **Update `config.json`, scripts, and repo docs together** — replace obsolete session names and duplicate watchers outright (no dual aliases or parallel watchers for the same events).
3. **Sync live sessions without disrupting active work**:
   - Busy workers: append one short protocol-notice heading to their coordination file; never inject `/clear` mid-task.
   - Idle workers: leave asleep; they pick up `[CONDUCTOR-LEAF depth=1 role=worker proto=2 coordinator=...]` on their next brief (restart any pre-v2 shell lacking `ORCHESTRATOR_DEPTH=1` only after confirming it is idle and WIP is clean).
4. **Reconcile the single watcher once**: stop any obsolete watcher by exact PID/task ID, then re-arm `scripts/watch-lanes.py --from-config --reset-tmux-fps` so stale `seen_tmux_fps` are cleared while preserving unacknowledged file events.
5. **Verify before reopening dispatch**: confirm `state-ledger.sh status` & `audit` are green, coordinator typing causes zero self-alerts, absent optional workers emit zero `TMUX_SESSION_MISSING` alerts, and a new worker spawned by `tmux-lane.sh ensure` inherits `ORCHESTRATOR_DEPTH=1` at birth.

### Handling Interactive TUI Confirmations

1. **Prevent (in worker brief)**: Instruct workers to handle reversible in-scope decisions independently and write `status: BLOCKED` in their receipt/coordination file rather than opening interactive TUI popups.
2. **Auto-detect (zero-token watcher)**: Run `scripts/watch-lanes.py --repo . --watch <globs> --from-config` in the background. It automatically excludes `coordinator_session` and unstarted optional workers, checks active worker panes via exact `=<sess>:` targets every 15s (`<5ms`, zero tokens), and emits `[P0] TMUX_WAITING_INPUT` on recognized Codex/Claude/`[y/N]` prompts while classifying unfamiliar Gemini/shell prompts honestly as `UNKNOWN` (never mislabeling them as Claude).
3. **Resolve safely**: Inspect via `scripts/tmux-lane.sh peek --session <name>`. Auto-answer ONLY routine in-scope clarifications via `scripts/tmux-lane.sh answer --session <name> --choice <N>` (refuses unsupported/unclassified prompts and never guesses keys on `UNKNOWN` panes). Surface any `Ask first` prompt directly to the user.

- **Bash-free Claude restricted seats & external materials**: `review_runner.py` runs Claude with `--restricted --strict-mcp-config --disable-slash-commands --tools Read,Grep,Glob --disallowedTools mcp__* --permission-mode dontAsk`. Always pass `--diff BASE..SRC` for branch reviews and `--add-dir <dir>` whenever a sandboxed `claude`/`agy` seat must read files outside `--cwd` (never pass `--add-dir` to `codex`, where that flag grants write access).
- **Explicit proxy hygiene**: If a host subshell injects TLS-MITM proxy vars (`HTTP_PROXY`/`HTTPS_PROXY`/`NODE_EXTRA_CA_CERTS`) that break CLIs, run `scripts/check-env.sh --snapshot-env` once in a clean login shell to write `~/.agents/state/conductor/host.env` (approved network/CA vars only; credential-bearing proxy URLs are rejected). Never disable TLS verification or bypass host/organization network security policies.

## 2. Adaptive Native CLI Capabilities & Empirical Calibration

Vendor capabilities and native CLI features evolve rapidly. Treat the table below as **current empirical defaults and containment guardrails**, NOT hardcoded permanent bans — update routing and feature eligibility whenever measured outcomes justify it:

| Capability | Current Default | Containment Guardrails & Evolution Trigger |
|---|---|---|
| Single-conversation `Orchestrator` (planner + executor in one thread) | **Enabled with guardrails (worker-internal)** | Enforce single-vendor CLI/model pairing on both planner and executor; record actual executor model in receipt; monitor numbered-constraint fidelity. |
| Within-vendor tiering (lighter vs. flagship model) | **Enabled with guardrails** | Use lighter eligible models for deterministic extraction/log parsing where output is mechanically checked; reserve stronger models for design, root-cause diagnosis, and acceptance review. Honor repo-specific model exclusions. |
| Bounded `/run-workflow` fan-out | **Pilot (read-only first)** | Fixed input manifest, explicit evidence-bearing output schema, single-vendor model selection, capped concurrency & total token/time budget, independent omission check. Never auto-approve arbitrary generated scripts; never send slash commands blindly via `tmux send-keys` without verified TUI handling. |
| Iterative `/boost` loop | **Cautious / opt-in on bounded slices** | Must respect targeted tests (`-run`), at most one authoritative heavy-lock ticket at completion (prevent FIFO queue starvation & nested lock deadlocks), capped iterations, full coordinator diff audit on tests (guard against assertion weakening), and independent cross-vendor review (same-vendor self-check ≠ review). |
| Multi-agent `/swarm` | **Deferred by default until containment verified** | Shared-tree multi-writer execution risks overlapping edits, lock bypass, unattributable calibration, and depth-2 sprawl. Re-evaluate for strictly read-only or verified isolated slices once model choice, ownership, heavy-lock serialization, and cancellation containment are empirically proven. |

### Evidence-Driven Calibration (Updating Priors Without Dogma)

When onboarding a new vendor CLI, major model upgrade, or newly enabled native capability for implementation writes:
- Start on 2 bounded, off-critical-path slices (disjoint from core contracts/schemas/lockfiles, isolated worktrees, identical cross-vendor review bar).
- Track two distinct classes of observed metrics in your repo's review/checkpoint log:
  1. **Integrity checks (zero tolerance)**: every receipt check matches primary logs/git state, zero out-of-scope edits, zero weakened assertions, zero unauthorized spawns/pushes. Any integrity miss pauses unsupervised writes on that lane until root-caused.
  2. **Delivery & quality checks**: first-pass cross-vendor `PASS`/`PASS_WITH_MINOR` rate, zero dropped numbered constraints, zero hung heavy jobs, wall-clock & heavy-queue overhead.
- Promote, expand scope, or demote routing preferences continuously based on accumulated observations (e.g., per-task-family acceptance counts and verified receipt-claim streaks) — and re-calibrate when models or CLIs change significantly.

## 3. Quota & Capacity Sensing (Passive & Machine-Readable First)

Avoid scraping interactive TUI `/status` popups inside active sessions. Prefer machine-readable or passive signals:

| Vendor | Primary source | Fallback |
|---|---|---|
| **Gemini (`agy`)** | `agy usage --json` | `/usage` or user report |
| **Codex (`codex`)** | App Server `account/rateLimits/read` & `account/rateLimits/updated` (when available), or JSONL error/rate-limit events | Idle dedicated session `/status` |
| **Claude (`claude`)** | StatusLine `rate_limits` (`five_hour` / `seven_day` used% & `resets_at`) when configured, or JSON error/429 events | Idle dedicated session `/usage` |

- Check once at wave start; reuse readings for ≥5 minutes; refresh on 429/rate-limit, explicit update, or reset-window crossing.
- Record unknown capacity as `UNKNOWN` (never assume 0 or ∞). On explicit exhaustion, record `unavailable_until` in `state.md` and route eligible work to another healthy vendor.
- When the coordinator's own vendor also runs an on-demand worker, reserve a coordinator quota floor (e.g., ≥30% remaining) so orchestration itself never stalls.
- **Model tier resolution (human-designated first, automatic catalog discovery fallback; never hardcoded in scripts)**: When the human user explicitly designates a vendor's **workhorse**, **fallback**, or **council** lineup (e.g., reserving a scarce top tier for councils while running a cost-effective flagship as the daily workhorse), ALWAYS honor the human-designated lineup as authoritative. Whenever no human designation is set for a vendor/tier, fall back to dynamic discovery from each CLI's own live catalog (`agy models`, `~/.codex/models_cache.json` + `~/.codex/config.toml`, and Claude official floating aliases `fable`/`opus`/`sonnet` + `~/.claude/settings.json`) rather than hardcoding static version numbers.

### Quota Exhaustion Playbook (Graceful Degradation Without Weakening Gates)

| Situation | Handling Rule |
|---|---|
| **Single tier/bucket exhausted** (e.g., flagship bucket hits 100%, secondary model in same vendor still available) | Step down within the same vendor for bounded tasks (single-vendor CLI invariant preserved): pass `--fallback-model` on `claude` runs, or rerun with a fallback `--model` on `codex` and `agy` runs (`review_runner.py` accepts `--fallback-model` for Claude only). Route high-stakes design/final acceptance reviews to another healthy vendor's top model rather than downgrading review rigor. |
| **1 of 3 vendors exhausted** (2 healthy vendors remain) | After at most 1 transient retry, record `unavailable_until` in `state.md` and route new implementation & independent cross-vendor review across the 2 healthy vendors. If a writer hits exhaustion **mid-task**: wait when reset is imminent (e.g. ≤15 min) and work is nearly done; otherwise confirm the old process is stopped, checkpoint/commit WIP cleanly on the branch, and hand off to a healthy vendor (final review still done by a non-author vendor). |
| **2 of 3 vendors exhausted** (only 1 healthy vendor remains) | Enter explicit **single-vendor degraded mode** — NEVER run same-vendor self-review and claim cross-vendor independence. Continue bounded implementation with full automated gates + `scripts/verify-branch.sh` + primary-state diff checks, and deliver `READY_TO_MERGE (single-vendor degraded: awaiting cross-vendor review after reset or direct human review)` rather than silently waiving review. |
| **Coordinator's own vendor exhausted** | Because `conductor-<project>` is vendor-neutral and durable state lives on disk, flush `state.md` (`state-ledger.sh checkpoint-check`), switch the CLI inside `conductor-<project>` to a healthy vendor, run `tmux-lane.sh config --set-coordinator-vendor <new_vendor>`, then run `state-ledger.sh audit && recite` to resume seamlessly — zero worker renaming or watcher rebuild required. |

## 4. Prompt Caching & Token Efficiency

Prompt caches are per-vendor (never shared across vendors). Keep static prefixes byte-identical across turns and sibling prompts within the same vendor:
1. Fixed `[CONDUCTOR-LEAF ...]` header
2. Fixed role & review rubric
3. Fixed output contract (`VERDICT` first line / receipt schema)
4. Shared repo constraints
5. Stable architecture/interface context
6. Current task scope
7. Variable payload last (exact SHAs, diff pack path, failure logs, specific questions)

- Never place random run IDs, timestamps, or volatile temp paths at the top of prompts.
- Pass large diffs via `--diff BASE..SRC` rather than stuffing huge diffs into argv.
- Measure actual cache reads from `<out>.meta.json` (`cached_input_tokens` / `cache_read_input_tokens` / `cache_read_tokens`).

## 5. Long-Running Memory, Derived Status & Compaction Recovery

Long coordinator sessions fail via **Context Rot** and **lossy auto-compaction**. Prevent both mechanically:

1. **Pointer-first context diet**: Keep raw diffs, logs, screenshots, and full reports on disk; hold only paths + 3-line verdicts + exact `file:line` blockers in context.
2. **Bounded rolling state ledger (`scripts/state-ledger.sh`)**: Store `<git-common-dir>/conductor/state.md` capped at **`<=120` lines** (`North Star & Active User Rulings`, `Settled Decisions & Why-Not-X`, `Active Lanes`, `Blockers / Legacy Debt / Next Queue`, `Last Verified Ground Truth`). Archive retired rows to `archive.md`.
3. **Single-page derived status & silent red-light health (`scripts/state-ledger.sh status`)**: Generates an on-demand, read-only overview (`<=40` lines) directly from `state.md`, `config.json`, git worktrees, project-scoped tmux panes, and the authoritative heavy log — no daemon, no browser dashboard, no second source of truth. When healthy, health diagnostics stay silent; only when attention is needed does line 2 emit a compact `RED_LIGHTS:` strip combining `ROTATE_NOW`/`ROTATE_SOON` (when running in Antigravity with `ANTIGRAVITY_CONVERSATION_ID`; degrades silently to `OK` on other CLIs) and optional global RSI **Class A pure-friction anomalies** (heavy fail rate, gate regression, slow non-failfast failures, recent serial gate bursts, multi-round `r2_plus_block_rate`, tool exec errors, cache drops, north-star staleness). Routine cadence/calibration (`workload_cadence`) and **Class B complexity-sensitive advisories** (slice size, absolute gate duration, R1 block rate) stay in `audit` / `rsi.py report` and never emit `RED_LIGHTS:`; thresholds evolve via recorded false-alarm / miss evidence rather than static dogma.
4. **Attention recitation & planned checkpoints**: Run `state-ledger.sh recite` at phase switches. Before planned `/compact` or coordinator handoff, flush `state.md` and pass `state-ledger.sh checkpoint-check`.
5. **Zero-trust-summary recovery order (post-compaction, sleep, or crash)**:
   - Run `scripts/state-ledger.sh audit --repo .` and `scripts/state-ledger.sh recite --repo .` (plus `status` if checking live panes).
   - Reconcile any `MAIN_DRIFT`, `UNTRACKED_WORKTREE`, `OVER_BUDGET`, `DUAL_HEAVY_LOGS`, or optional `RSI_STATUS=DUE` waste flags against primary state.
   - Verify active worker sessions/PIDs before taking action; never squash a tree already present in `main` (`Squashed-From: <SRC>`).
6. **Lossless coordinator rotation (split-brain fenced, zero dropped wakeups)**:
   - Check `scripts/state-ledger.sh rotation-status --repo .` (`OK` at 0 compactions, `ROTATE_SOON` at 1, `ROTATE_NOW` at ≥2).
   - Never rotate mid-landing or while a short review/gate is non-terminal; wait for a clean checkpoint boundary.
   - Flush `state.md` including `## 6. In-Flight & Re-arm` (all running workers, branches, and watcher re-arm command).
   - Run `scripts/tmux-lane.sh rotate-coordinator --repo . --vendor agy --model <id> [--effort <lvl>] [--dangerously-skip-permissions]` (pass `--model` explicitly for built-in `agy` launches; pass `--dangerously-skip-permissions` only when explicitly authorized; use `--exec-cmd` for non-`agy` CLIs or custom harnesses; `--drill` requires both an explicit non-coordinator/non-worker `--target-session <scratch>` and an inert `--exec-cmd`, and never exports live `CONDUCTOR_EPOCH`). It stops active watchers cleanly via `watch-lanes.py --stop`, passes fail-closed `state-ledger.sh checkpoint-check --rotate`, serializes epoch revalidation + active-review/merge lock probing + atomic `coordinator_epoch` increment under `config.lock` (fencing stale coordinators — including gen-0 shells with unset `CONDUCTOR_EPOCH` once `coordinator_epoch > 0` — with `rc=77`, scoped by `CONDUCTOR_EPOCH_SCOPE = sha256(realpath(<git-common-dir>))[:16]`; moving the repository directory changes the scope hash; a fresh human shell adopts with the printed `export CONDUCTOR_EPOCH=<N> CONDUCTOR_EPOCH_SCOPE=<hash>` command), pins the exact coordinator pane ID (`%N`) and absolute `python3`/`tmux` paths, and respawns that exact pane via `tmux run-shell -b` using a `0600` private payload file inside `<git-common-dir>/conductor/` (zero secrets in `argv`, automatic compare-and-swap rollback on pre-respawn exceptions or respawn failure). Workers in sibling tmux panes continue running undisturbed.

## 6. Clean-on-Complete Hygiene (Owned Resources Only)

Within approved cleanup scope, clean ONLY resources owned by this run and confirmed unused:
1. Landed worktree + branch: pass `--cleanup` to [scripts/squash-to-main.sh](../scripts/squash-to-main.sh) (verifies branch still at merged `SRC`, removes worktree without `--force`, deletes branch, prints `CLEANUP_OK DELETED_SHA=<SRC>`).
2. Reviewer sessions: close completed review sessions once follow-ups are done; `/clear` warm writers only between tasks.
3. Scratch diffs/logs created by this run: keep required repo evidence artifacts, remove temporary scratch files. Never run global Docker/cache prunes or touch unrelated repos/services.
