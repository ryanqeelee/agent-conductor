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
- **Anti-patch & zero-dual-track veto**: Every cross-vendor review MUST explicitly check two `BLOCK`-level architecture invariants in addition to local correctness: (1) **Target-architecture vs. patch sprawl** — is the change advancing/closing the agreed target architecture, or layering local case-by-case patches onto an overloaded seam? (2) **Zero unnecessary compatibility / dual-track drift** — during active development without external compat contracts, is the change introducing or preserving `if new ... else legacy ...` dual-track branches or transition handoff glue instead of migrating cleanly and physically deleting the superseded path?
- **Evidence bar for `BLOCK`**: Every `BLOCK` finding MUST cite exact `file:line`, trigger condition, concrete impact, and minimal fix. Unverifiable claims against primary source are downgraded by the coordinator rather than entering blind ping-pong loops.
- **`PASS_WITH_MINOR`**: Only genuinely non-blocking polish items; never use it to waive explicit acceptance requirements.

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
   - Added-line scan for test weakening (`.skip(`, `.only(`, `t.Skip(`, `xfail`, `@Ignore`, `#[ignore]`, `--no-verify`, `eslint-disable`).
   - Non-tracked Git hook hygiene (`core.hooksPath` and active executable files in effective hooks directory).
3. Read the full diff on business logic, thresholds, parameters, error handling, and tests: verify constraints and assertions were preserved, not silently weakened, stubbed, or hidden behind broadened catches or snapshot rewrites.
4. For bug fixes, require **red-before-green evidence** (original failure reproduced, fix applied, test green).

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
