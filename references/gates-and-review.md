# Architecture Gates, Cross-Vendor Review, Receipts, and Council Protocol

Load this reference before pre-code architecture checks, cross-vendor reviews, receipt verification, UI walkthroughs, or multi-vendor councils.

## 1. Pre-Code Seam Check (Proportional to Scope)

Companion skills: **`codebase-design`** (deep-module vocabulary & seam placement), **`improve-codebase-architecture`** (refactoring overloaded seams/monoliths), **`domain-modeling`** (shared glossary & ADRs).

Skip for trivial local edits (copy, single-file bug fix, obvious test). Required for new modules, core seams, shared contracts, migrations, concurrency, or scale inflections (≥3 peer entities, or core file >1,500 lines / config >500 KB):

1. **Three-point seam check**:
   - **Ownership**: Does this change stay within its domain files? Repeated merge conflicts on one file mean fix the seam first.
   - **Design-it-twice**: Compare ≥2 genuinely distinct interface/seam designs (tradeoffs on simplicity, coupling, testability, failure isolation) and state why the winner fits best.
   - **Deep module**: Hide state and invariants behind a narrow contract; prefer deriving build/wire outputs over editing monolithic generated files; convert recurring structural bugs into automated fitness gates.
2. **Pre-code red-team**: For high-risk seams (concurrency, schema/migration, security, shared engine contracts), run one fast read-only review with another vendor's strongest model *before* coding. Resolve consequential open decisions before dispatching writers.

## 2. Independent Cross-Vendor Review

Companion skills: **`code-review`** (two-axis Standards + Spec audit), **`tdd`** (red-first fix discipline), **`diagnosing-bugs`** (evidence-driven debugging), **`resolving-merge-conflicts`** (safe conflict resolution on rebase/merge).

- **Rule**: Author vendor ≠ Reviewer vendor. Never self-review on the same vendor, and never substitute a vendor's internal verifier (e.g., `/boost` self-check) for an independent cross-vendor review.
- **Single-vendor CLI pairing**: `scripts/review_runner.py` enforces matching CLI and model families on both `--model` and `--fallback-model` (`claude`=Claude, `codex`=GPT, `agy`=Gemini).
- **Execution vs. verdict**: Separate `execution_status` (`SUCCESS | TIMEOUT | CANCELED | READONLY_VIOLATION | ERROR`) from `review_verdict` (`PASS | PASS_WITH_MINOR | BLOCK | INCOMPLETE`). A `BLOCK` is a successful completed review; `TIMEOUT`, empty output, `READONLY_VIOLATION`, or malformed output is `INCOMPLETE` and can NEVER authorize landing.
- **Anti-patch, superior-architecture & lean veto**: Every non-trivial cross-vendor review MUST check four high-leverage bars in addition to local correctness (skip heavy checks on trivial copy/typo edits so iteration stays fast):
  1. **Target-architecture & superior-alternative check**: Is the change advancing the agreed target architecture instead of layering case-by-case patches onto an overloaded seam, and is there a simpler or structurally cleaner higher-level design that eliminates the entire class of issue? (If the current design is already optimal, state why in one sentence.)
  2. **Zero unnecessary compatibility / dual-track drift**: During active development without external compat contracts, reject `if new ... else legacy ...` dual-track branches or transition glue in favor of clean migration and physical deletion of the superseded path.
  3. **Callers, boundaries & concrete proof**: Read callers of modified functions before judging (catch fixes in one caller that leave the shared function or sibling callers broken), and verify limit/threshold behavior just below, at, and just above boundaries. Every `BLOCK` finding MUST cite exact `file:line`, concrete trigger case, impact if skipped, and minimal fix — no style nitpicks or vague worries.
  4. **Lean & scale discipline**: Flag dead code, reinvented repo/stdlib helpers, single-implementation pass-through abstractions, N+1 queries, O(n²) scans on large input, unbounded memory growth, or functions mixing unrelated jobs (split by responsibility, never by line count). Reserve whole-repo architecture/debt audits for milestone checkpoints so per-change reviews stay fast.
- **Unverifiable claims**: Claims unverifiable against primary source are downgraded by the coordinator rather than entering blind ping-pong loops.
- **`PASS_WITH_MINOR`**: Only genuinely non-blocking polish items; never use it to waive explicit acceptance requirements.

### Tiered Cross-Vendor Review (Default Tier 1, Narrow Tier 2, Phase-Boundary Tier 3)

Keep review overhead proportional without eroding cross-vendor independence:
- **Tier 1 (Default — always takes precedence)**: Full independent cross-vendor review (always pass `--keep-session` so follow-up fixes can resume cleanly) for core engines, shared contracts, new features, security, concurrency, multi-blocker reworks, governance/protocol rules, mixed/unknown-author branches, or any line authored, edited, or dictated verbatim by the coordinator.
  - **`BLOCK` clearance**: Every `BLOCK` is cleared by the issuing reviewer via `--resume <session_id>`. If the original session is lost/expired or that vendor is exhausted/unavailable, run a **fresh** independent review (same vendor when available, otherwise an authorized non-author replacement vendor after escalation) carrying the full diff AND the complete list of prior outstanding blockers — never allow Tier 2 to clear or split a `BLOCK`.
- **Tier 2 (Strict Closed Whitelist — coordinator direct-check only when ALL actual authors ≠ coordinator's vendor AND coordinator wrote, edited, or dictated 0 lines)**:
  1. **`PASS_WITH_MINOR` polish follow-up**: cites exact prior review item IDs, `reviewed_sha..fix_sha` only, already-reviewed files only, ≤2 items, ≤40 net production diff lines, non-concurrency, no new files/exports/schema/prompt/cache changes, at most once per branch.
  2. **Pure test-expectation alignment to an already-reviewed contract SHA**: test files only, `TEST_DELTA_MANIFEST` `del_assert=0`, no assertion weakening (e.g., `Equal` → `Contains` / `InDelta`), red-before-green evidence verified.
  3. **Pure non-governance docs**: excludes `AGENTS.md`, `SKILL.md`, workflow/governance rules, ADRs, hooks, gates, and test manifests.
  - Mandatory Tier-2 checks: run `verify-branch.sh`, coordinator personally reads the full diff (never delegated to subagents), re-runs primary tests, explicitly verifies zero test-only production branches, and records every Tier-2 landing durably in `state.md` (`Settled Decisions & Landed Receipts`) or via squash trailer `Review-Tier: 2/<category>` so it survives `/clear` and rotation.
  - **Zero-defect circuit breaker**: 1 escaped defect from any Tier-2 category immediately suspends that category back to Tier 1 until explicitly re-approved **by the human user**.
- **Tier 3 (Phase-Boundary Cold-Eye Spot-Check)**: Pass the wave's durable Tier-2 landing manifest (from `state.md` / `Review-Tier: 2/*` trailers) as fixed input into the phase-boundary external-vendor cold-eye audit (no extra per-PR gate).

### Incremental Review Invalidation Matrix

Reuse a reviewer session (`--keep-session` / `--resume <id>`) with `prev_sha..new_sha` ONLY when the first condition holds:

| Situation | Required review scope |
|---|---|
| Same `base_sha`, localized fix for prior findings | Incremental diff (`--diff prev_sha..new_sha`) + blocker regression check |
| `main` advanced & merged into branch | Re-verify affected callers, integration points, and re-run affected checks |
| Merge conflicts resolved or branch rebased | Full review of conflicted logic + tests; rebind exact `(base_sha, source_sha)` |
| Public contract, auth, migration, or core concurrency changed | Re-review the full impacted execution path |
| Reviewer switched or session lost | Fresh review with full `BASE..SRC` diff pack and acceptance criteria |

## 3. Coordinator Primary-State & Receipt Verification (Mandatory)

Never accept a worker's summary at face value — especially across models. Before accepting any candidate commit `SRC` built on `BASE`:

1. **Cross-check the worker's `protocol: 2` YAML receipt** against primary state:
   - Verify `base_sha`, `source_sha`, and `source_tree` match `git rev-parse` on the branch/worktree.
   - Verify `changed` matches `git diff --name-only BASE SRC` (zero omitted or extra files).
   - Verify every entry in `checks` exists in durable primary logs (e.g., `<git-common-dir>/conductor/heavy.log`, `.runtime/heavy.log`, or test ledger) with `rc=0` on the exact clean `SRC` tree — or re-run it independently. Any fabricated or unverified check claim is an integrity failure.
2. Run [scripts/verify-branch.sh](../scripts/verify-branch.sh) with `--base "$BASE" --source "$SRC" --worktree "$WT" --allow "<glob>"`:
   - Clean worktree (`git status --porcelain=v1 --untracked-files=all`, checking exit code) and worktree `HEAD == SRC`.
   - Every changed file (`--no-renames -z`) strictly inside assigned component-aware ownership globs.
   - Zero deleted or renamed-away test files (`--no-renames --diff-filter=D`).
   - Hard fail on production (non-test) files adding test-environment branches (`flag.Lookup("test.v")`, `testing.Testing()`, `VITEST`, `import.meta.vitest`, `PYTEST_CURRENT_TEST`, `NODE_ENV == 'test'`; pass `--allow-test-branch` only with explicit approval).
   - Added-line scan for test weakening (`.skip(`, `.only(`, `t.Skip(`, `xfail`, `@Ignore`, `#[ignore]`, `--no-verify`, `eslint-disable`) plus compact `TEST_DELTA_MANIFEST` (`+add/-del del_assert=N`) surfacing deleted test assertion lines for direct coordinator inspection.
   - Non-tracked Git hook hygiene (`core.hooksPath` and active executable files in effective hooks directory).
3. Read the full diff on business logic, thresholds, parameters, error handling, and tests: verify constraints and assertions were preserved, not silently weakened, stubbed, or hidden behind broadened catches or snapshot rewrites.
4. For bug fixes, require **red-before-green evidence** (original failure reproduced, fix applied, test green).

### Impact-Scoped, Fail-Fast Verification & Merge-Train Batching

Maximize iteration speed **without** lowering the quality floor:
- **Minimal blast-radius scoping**: Decouple independent build/test domains (e.g., pure frontend vs. backend fingerprints/caches) so an edit in one domain runs only that domain's full tests plus cross-domain boundary checks — never busting unrelated backend caches or running 5–15 minute backend suites for UI-only changes.
- **Fail-fast early abort**: Default shard/suite runners to fail-fast so the first red test cancels sibling shards immediately and surfaces the failure in seconds rather than burning minutes completing unaffected shards.
- **Batch merge-train verification**: When ≥2 independently reviewed branches are ready to land on the same `main`, combine them onto an integration commit and run the milestone gate **once** for the combined tree (falling back to individual bisect only if the combined gate fails), then land cleanly — cutting $N$ serial milestone gates down to $1$.

## 4. UI Write-Path Acceptance Gate

Companion skill: **`cua-driver`** (native GUI & real-browser driving, accessibility-tree snapshots, and visual verification on macOS & Linux; optional on headless backend-only servers).

For changes touching interactive UI write paths (forms, approvals, state mutations, navigation):
- Unit tests and mocks alone do NOT close acceptance.
- Run an independent **read + real write walkthrough** via `cua-driver` or a real browser (e.g., Playwright/Chrome) against an **authorized test environment and test data** (never production/live customer data): verify initial render, real non-dry-run submit, immediate state/value refresh, cancel/switch isolation, and zero console/network errors.
- Capture and inspect visual screenshots when layout, visual hierarchy, or prototype alignment is at risk.

## 5. Multi-Vendor Council & Major-Change Gate

Use a council for genuinely hard, consequential, or deadlocked technical decisions — and **require one bounded council** before (plus post-implementation for major collaboration-protocol upgrades) changing any of these **5 collaboration invariants**:

1. **Authority**: who dispatches, owns state, integrates, lands, or deploys.
2. **Isolation**: recursion depth, vendor boundaries, writer ownership, or access to protected data.
3. **Resource safety**: heavy-lock identity, concurrency limits, cancellation, or queue admission.
4. **Acceptance integrity**: reviewer independence, receipt/verification evidence, or landing criteria.
5. **Shared protocol semantics**: changes affecting addressing, naming, or handoffs across live sessions.

*One-line test*: could an untold live session misbehave, or could unreviewed/unverified work reach `main`? If yes, hold a council. Routine copy edits, fixture-backed classifier tweaks, status formatting, and evidence-based vendor routing updates do **not** require a council.

### Execution Protocol
1. **Guarantee full file readability**: Place all files under review inside `--cwd`, or pass extra directories via `--add-dir <dir>` for `claude`/`agy` seats (or stage a clean read-only copy) so sandboxed reviewers read every referenced file directly instead of guessing.
2. Launch 2–3 independent vendor seats in parallel via [scripts/run-readonly-review.sh](../scripts/run-readonly-review.sh) (backgrounded, wait for all; use `--diff` if comparing code).
3. Require ≥2 valid (`execution_status=SUCCESS` with an exact standalone first-line council verdict: decision tokens `APPROVE`, `APPROVE_WITH_CONDITIONS`, `OPTION_<ID>`, or release-audit tokens `PASS`, `PASS_WITH_MINOR`, `BLOCK`) seats to form a quorum, 1 round per decision (no repeated votes without new evidence).
4. Each seat explicitly separates **verified evidence (`file:line`)**, **assumptions/estimates** (never fabricate unmeasured latency/cost numbers), and **unverified gaps**.
5. Coordinator synthesizes consensus, resolves remaining tradeoffs, records dissent and measurable reconsideration triggers, and delivers the decision cleanly.
