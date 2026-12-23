---
name: conductor
description: Use only when the human explicitly requests top-level cross-vendor engineering coordination across agy, claude, and codex. Delegated workers and reviewers execute their assigned task directly without orchestration.
disable-model-invocation: true
---

# Conductor (v2)

Coordinate multi-vendor (`agy` / Gemini, `claude` / Claude, `codex` / GPT) engineering work from one vendor-neutral top-level coordinator with deterministic sandboxes, structured primary-state receipts, verified single-squash landing, and clean-on-complete hygiene.

## Entry, Recursion Guard, and Authority

- **Top-level only**: Activate ONLY when explicitly invoked by the human user in a top-level session. If `ORCHESTRATOR_DEPTH` is non-empty and not `0`, or if the prompt starts with `[CONDUCTOR-LEAF ...]`, you are a leaf worker/reviewer — **do NOT coordinate or spawn external CLIs**; execute your assigned task directly.
- **Flat star topology (depth = 1, vendor-neutral coordinator)**: One human-started coordinator (`conductor-<project>`, runnable on any vendor CLI) dispatches, integrates, verifies, and lands; workers run symmetrically on demand (`agy-<project>`, `claude-<project>`, `codex-<project>`, plus optional isolated specialists `<vendor>-<project>-<role>`). Every dispatched child receives `ORCHESTRATOR_DEPTH=1`, `CONDUCTOR_ROLE`, `CONDUCTOR_RUN_ID`, and `CONDUCTOR_COORDINATOR` **at process spawn** (and leaf prompts begin with `[CONDUCTOR-LEAF depth=1 role=... proto=2 coordinator=...]`). Leaf workers/reviewers never spawn cross-vendor lanes; if a leaf needs cross-vendor consultation, emit `NEEDS: consult <question>` in its final reply for the coordinator to dispatch.
- **Single-vendor CLI pairing**: Each CLI runs only its own model family (`agy`=Gemini, `claude`=Claude, `codex`=GPT) on both `--model` and `--fallback-model` (mechanically enforced by `scripts/review_runner.py`).
- **Preserve user authority**: Dispatch inherits the user's authorization — invoking `conductor` does NOT grant extra permissions. Writers edit only assigned files. Commit, push, PR, merge, deploy, publish, destructive cleanup, and external writes require explicit user approval covering that action. Without landing approval, deliver `READY_TO_MERGE` with full verification evidence.
- **When NOT to use**: Single small slice or no independent parallelizable file sets — work directly (and, if ≥2 distinct vendor CLIs are available, run one headless cross-vendor review via [scripts/run-readonly-review.sh](scripts/run-readonly-review.sh)). If fewer than 2 distinct vendor CLIs are available, do not run multi-vendor orchestration or claim cross-vendor review independence; rely on strict primary-state verification (`scripts/verify-branch.sh`) and direct human review.

## Fixed Invariants vs. Adaptive Empirical Defaults

- **Fixed hard invariants** (evaluated by a 2-seat council before any change; a council can never waive human user authority or mandatory safety boundaries): flat star authority (top-level coordinator runs at depth unset/`0`; delegated children spawn with `ORCHESTRATOR_DEPTH=1`), single-vendor CLI pairing, isolated worktrees & explicit ownership, one authoritative heavy-work serializer per repo, independent cross-vendor review, exact 40-hex SHA landing, verified structured receipts, and protected-data boundaries.
- **Adaptive, task-dependent defaults (NEVER permanent dogma)**: Vendor task-routing preferences and native CLI modes (such as single-conversation `Orchestrator`, within-vendor model tiering, `/run-workflow`, `/boost`, or `/swarm`) are **empirical hypotheses, not hardcoded rules or permanent bans**. Start conservatively on multi-agent or nested native modes (prefer single-agent execution or bounded read-only fan-out until containment of model choice, write ownership, heavy-lock serialization, and cancellation is demonstrated on-task), track real outcomes (verified receipt integrity, first-pass cross-vendor acceptance, constraint fidelity, wall time, heavy-queue wait), and adapt routing/capabilities continuously as models and CLIs improve.

## 1. Plan & Slice (Coupling- & Throughput-Driven)

Define goal, acceptance criteria, non-goals, shared resources, and stop conditions before dispatching:

- **Evolving contract** (new feature where backend/API/UI move together): assign **one vertical-slice owner** end-to-end; never split across vendors while the contract is moving.
- **Mechanical concurrency envelope**: Default to **≤2 active writers** touching shared core, platform/backend, schema, pack-version, or lockfile paths (remember the landing/verification queue is serial and $k$ core lanes can trigger up to $k(k+1)/2$ re-verifications). Add a **3rd active writer** only for strictly disjoint off-core vertical slices (e.g., isolated frontend under frozen API contracts, standalone tooling, or docs) with independent verification and available review capacity. If the coordinator's own vendor also runs an on-demand worker, maintain a coordinator quota reserve floor so orchestration never starves.
- **Shared files or resources** (migrations, lockfiles, generated clients, registries, DB/ports/GPU): assign **one integration owner**; other lanes deliver local module changes only.
- **Core seams & major architecture**: load `codebase-design` (or `improve-codebase-architecture` on scale inflections / overloaded seams, `domain-modeling` for shared terminology/ADRs), run a pre-code seam check (compare ≥2 designs, verify ownership & failure isolation), and resolve consequential open decisions *before* coding. Read [references/gates-and-review.md](references/gates-and-review.md).

## 2. Dispatch (Single-Source Config, Receipts & Capacity-Aware)

Choose eligible vendors in strict priority order: **authorization → vendor independence → empirical task fit & correctness → available capacity → expected time-to-complete → soonest-resetting capacity (tie-breaker only; never invent work just to spend quota)**.

- **Single-source repo config (`<git-common-dir>/conductor/config.json`)**: Store `protocol_version: 2`, `project_slug`, `coordinator_session` (default `conductor-<slug>`), `coordinator_vendor`, `heavy_lock_cmd` (if the repo has its own serializer), and `specialists` via [scripts/tmux-lane.sh](scripts/tmux-lane.sh) `config`. All scripts read roles from this config (never guess coordinator from session prefix). On the **first** interactive `tmux` setup in a repo (when `config.json` has no `project_slug` and no matching sessions exist), derive a clean default slug from the main repo root via `scripts/tmux-lane.sh slug`, ask the user once to accept the default or choose a custom short name (previewing `conductor-<slug>` + worker sessions), and persist it via `scripts/tmux-lane.sh config --set-slug <slug> --set-coordinator-vendor <vendor>`. Skip this prompt for standalone headless reviews/councils.
- **One isolated worktree per writer**: `git worktree add .worktrees/<branch> -b <branch> <base_sha>`. Add `.worktrees/` to `<git-common-dir>/info/exclude` (never dirty tracked `.gitignore`). Every brief uses [references/briefs.md](references/briefs.md) with `[CONDUCTOR-LEAF depth=1 role=worker proto=2 coordinator=<session>]`, exact `base_sha`, `owns`, `shared_resources`, `depends_on`, acceptance commands, and the required YAML `protocol: 2` completion receipt.
- **Session modes & zero-token monitoring**: Use bounded headless processes ([scripts/run-readonly-review.sh](scripts/run-readonly-review.sh)) for independent reviews, seam checks, and councils (`--diff BASE..SRC` and `--add-dir <dir>` when sandboxed reviewers need external materials; `--keep-session`/`--resume <id>` for multi-round reviews). Manage warm worker `tmux` sessions via `scripts/tmux-lane.sh` (`ensure` is worker-only, injects depth/role/run_id at spawn, uses exact `=<sess>:` targeting, and protects `conductor-<slug>` even outside tmux). Watch coordination files and active workers with [scripts/watch-lanes.py](scripts/watch-lanes.py) (`--from-config` discovers only active workers, excludes the coordinator automatically, uses macOS `kqueue` or Linux `inotify`, exits `73` if another watcher holds `watch.lock`, supports `--stop` for clean shutdown without losing cursor state, and leaves unrecognized prompts as explicit `UNKNOWN`). Do not run duplicate parallel watchers for the same events.
- **Long-running memory, status & lossless rotation**: Treat the coordinator window as fast cache and disk as durable memory — store raw logs, diffs, screenshots, and full reviews on disk and keep only paths + short verdicts in context. Maintain one bounded rolling ledger (`<=120` lines, including `## 6. In-Flight & Re-arm`) via [scripts/state-ledger.sh](scripts/state-ledger.sh) (`init`/`recite`/`audit`/`checkpoint-check [--rotate]`/`rotation-status`/`status`). Use `state-ledger.sh status` for an on-demand, read-only single-page overview (`<=40` lines derived purely from `state.md`, `config.json`, git, project tmux sessions, authoritative `heavy.log`, and—at line 2 when active, silent when healthy—unified RSI anomalies & `rotation-status` — zero daemon, zero second source of truth). On any resume or compaction, run `state-ledger.sh audit` + `recite` first and verify primary state before acting. When `state-ledger.sh rotation-status` hits `ROTATE_NOW` (≥2 compactions), rotate cleanly at a drained checkpoint via `tmux-lane.sh rotate-coordinator` (which stops active watchers, enforces `checkpoint-check --rotate`, increments `coordinator_epoch` in `config.json` to fence stale coordinators with `rc=77`, and respawns the coordinator cleanly). Read [references/runtime-patterns.md](references/runtime-patterns.md).

## 3. Execute & Verify (Dependency-Driven DAG)

- Release dependent tasks as soon as their prerequisites complete; do not stall on unrelated lanes.
- **One authoritative heavy-work serializer per repo**: Use [scripts/heavy-lock.sh](scripts/heavy-lock.sh) (`--scope repo` or `--scope host`) in standalone repos, OR declare the repo's native serializer (e.g. `tools/heavy.sh`) in `config.json` (`heavy_lock_cmd`) — `heavy-lock.sh` fails closed (`rc=75`) if a repo-native serializer is declared so two independent locks can never bypass mutual exclusion. Lock only the heavy command itself, never an entire agent or interactive prompt. Keep verification **impact-scoped and fail-fast** (decouple independent domains such as pure-frontend vs. backend caches, abort immediately on first failure instead of running trailing suites, and batch multiple reviewed branches into one combined merge-train gate when eligible rather than running N redundant full suites).
- **Primary-state & receipt verification**: Never trust worker self-summaries. Require the worker's `protocol: 2` YAML receipt, run [scripts/verify-branch.sh](scripts/verify-branch.sh) (`--base`, `--source`, `--worktree`, `--allow <glob>`) to confirm clean worktree, strict ownership, zero deleted/loosened tests, zero unapproved production test-environment branches (`--allow-test-branch` only when explicitly approved), `TEST_DELTA_MANIFEST` assertion-deletion visibility, and hook integrity, cross-check every claimed test/command against real primary logs/git state, and read business-logic/test diffs directly.
- **Independent cross-vendor review**: Author vendor ≠ Reviewer vendor (reviewers apply `code-review` standards+spec audit plus anti-patch / zero-dual-track checks; workers use `tdd` red-first discipline and `diagnosing-bugs` for non-trivial failures; `execution_status` and `review_verdict` tracked separately; a `TIMEOUT`, `ERROR`, `READONLY_VIOLATION`, or stale review can NEVER authorize landing). Tier 1 full independent review is the default; only the strict Tier-2 whitelist (with 1-defect circuit breaker and phase-boundary Tier-3 cold-eye spot-check) allows coordinator direct-check — see [references/gates-and-review.md](references/gates-and-review.md). For UI write-path verification, use `cua-driver` or a real-browser walkthrough against authorized test data.

## 4. Land or Deliver (Exact SHA Binding)

- Only one lane lands at a time. Bind acceptance to exact `(base_sha, source_sha, source_tree)`. If main moved, merge main into the branch and re-verify affected checks.
- Without merge authorization: deliver `READY_TO_MERGE` with exact SHAs, diff stat, test logs, receipt verification, and reviewer verdict.
- With merge authorization: land one verified squash commit via [scripts/squash-to-main.sh](scripts/squash-to-main.sh) (or the repo's verified squash gate) with exact base/source SHA binding and optional `--cleanup`.

## 5. Close, Clean Up & Evolve

- Verify the resulting main commit (`HEAD`, single parent = `BASE`, exact tree).
- Within approved cleanup scope, release only confirmed-unused resources owned by this run (worktree without `--force`, branch verified at merged `SRC` with `DELETED_SHA` logged, completed review sessions, temporary scratch diffs). Report results, evidence, remaining risks, and retained resources.
- **Continuous North-Star Pareto evolution**: Distinguish *plumbing optimization* (scripts/tmux/tests) from *north-star Pareto optimization* (end-to-end product goal + architectural closure + physical legacy deletion). Track `north_star_sha`, `north_star_verified_at`, `pareto_audit_at`, and `**[LEGACY]**` deletion items in `state.md`; when `state-ledger.sh audit` flags `PARETO_STATUS=STALE` (or `RSI_STATUS=DUE` when an optional local RSI tracker flags process waste such as serial gate bursts or slow non-fail-fast runs), pause incremental patch dispatch and resolve the bottleneck or route audit first. Replace obsolete names/watchers cleanly rather than carrying dual compatibility layers.
- **Major-change council gate (5-invariant threshold)**: Run a bounded 1-round, ≥2-seat cross-vendor council before changing (and post-implementation for major collaboration-protocol upgrades) any of: **(1) Authority** (dispatch/state/`main`), **(2) Isolation** (depth/vendor/ownership/protected data), **(3) Resource safety** (heavy lock/concurrency/cancellation), **(4) Acceptance integrity** (reviewer independence/evidence/merge gates), or **(5) Shared protocol semantics** across live sessions. Routine tweaks (copy, fixture-backed classifier fixes, status formatting, evidence-based routing updates) remain normal engineering changes.

## Circuit Breakers

| Event | Limit | Escalation |
|---|---|---|
| Review `BLOCK` round-trips | 3 rounds, or 2 consecutive rounds without blocker drop | Council or escalate to human |
| Same writer repeated failure | 2 attempts | Switch vendor (confirm old process stopped & WIP saved first); escalate on next fail |
| Integrity violation (fabricated check, out-of-scope write, loosened test) | 1 occurrence | Pause unsupervised assignment on that lane; inspect root cause |
| Transient CLI error (429 / 5xx / timeout) | 1 retry (within total run budget) | Record cooldown, route to another eligible vendor |
| Multi-vendor council | 1 round (need ≥2 valid seats) | Escalate to human if <2 valid seats |
| Heavy job timeout / flake | 1 rerun max on suspected flake | Treat as red failure |

## Prerequisites, Companion Skills & Progressive Disclosure

Run [scripts/check-env.sh](scripts/check-env.sh) (`--mode review|council|interactive`; `--show-install` prints exact install commands for any missing companion skills; `--snapshot-env` once in a clean login shell if host proxy/CA vars are needed). Requires `git >= 2.28`, `bash` (3.2+ compatible), `python3 >= 3.9` (stdlib `fcntl.flock` + `kqueue`/`inotify`), ≥2 distinct capability-ready vendor CLIs (`agy`/`claude`/`codex`), and `tmux` only for interactive warm sessions.

### Companion Skills ([companion-skills.json](companion-skills.json))
When installing `conductor` on a new macOS/Linux host, run `scripts/check-env.sh --show-install` and install missing companion skills into `~/.agents/skills/` (symlinked to `~/.claude/skills/` and `~/.codex/skills/`):

| Skill | Tier | Role in Conductor | Install |
|---|---|---|---|
| `codebase-design` | Recommended | Pre-code deep-module & seam comparison (`DESIGN-IT-TWICE`) | `npx skills add mattpocock/skills --skill codebase-design -g` |
| `improve-codebase-architecture` | Recommended | Refactor overloaded seams / monoliths on scale inflection | `npx skills add mattpocock/skills --skill improve-codebase-architecture -g` |
| `domain-modeling` | Recommended | Shared glossary & ADR modeling for core domain seams | `npx skills add mattpocock/skills --skill domain-modeling -g` |
| `code-review` | Recommended | Two-axis (Standards + Spec) cross-vendor review | `npx skills add mattpocock/skills --skill code-review -g` |
| `tdd` | Recommended | Red-green-refactor bug/regression discipline | `npx skills add mattpocock/skills --skill tdd -g` |
| `diagnosing-bugs` | Recommended | Evidence-driven diagnosis for complex failures | `npx skills add mattpocock/skills --skill diagnosing-bugs -g` |
| `resolving-merge-conflicts` | Recommended | Safe conflict resolution when `main` advances | `npx skills add mattpocock/skills --skill resolving-merge-conflicts -g` |
| `cua-driver` | Optional (UI) | Real desktop/browser GUI walkthrough & visual verification (macOS & Linux) | Install binary (`https://cua.ai/docs/cua-driver`) + `cua-driver skills install` |

- Load [references/gates-and-review.md](references/gates-and-review.md) before architecture checks, cross-vendor reviews, UI write-path gates, or councils.
- Load [references/runtime-patterns.md](references/runtime-patterns.md) when configuring session topology, cutovers, quota checks, prompt caching, native CLI guardrails, state ledgers, compaction/handoff, crash recovery, or cleanup.
- Load [references/briefs.md](references/briefs.md) when drafting worker, reviewer, or council briefs.
