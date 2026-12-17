# Reusable Brief Templates (Protocol v2)

Load this reference when drafting worker, reviewer, or council briefs so static prefixes stay consistent and no constraint or receipt field is omitted.

## 1. Implementation Worker Brief

````markdown
[CONDUCTOR-LEAF depth=1 role=worker proto=2 coordinator=<conductor-session>]

## Assignment: <short goal>
- **Role**: Leaf implementation worker (`ORCHESTRATOR_DEPTH=1`; do NOT spawn external CLIs, cross-vendor lanes, or unapproved nested multi-agent teams).
- **Base SHA / Worktree**: `<base_sha>` in `.worktrees/<branch>` (branch `<branch>`).
- **Owns (strict write boundary)**: `<glob 1>`, `<glob 2>`
- **Shared resources / Do NOT touch**: `<paths, ports, DBs, lockfiles, pack version reservations>`
- **Depends on**: `<none | frozen contract path>`

### Objective & Non-Goals
- Build: <exact behavior>
- Non-goals: <explicit exclusions>

### Design Requirement (if non-trivial seam)
- Before coding, compare ≥2 interface/seam designs in 5 lines max and pick the cleanest narrow seam.
- During active development without external compatibility contracts, migrate cleanly in place and delete superseded code rather than layering dual-track fallback glue.

### Acceptance & Verification
- Reproduce bug/gap red-first (if fix), implement minimal root-cause change, keep all existing tests intact (NEVER delete/skip assertions or widen thresholds).
- Run: `<targeted test cmd>` and serialize heavy checks via `<repo authoritative heavy serializer>`.
- Prohibited: `git push`, PR creation, touching files outside `Owns`, modifying `.git/hooks/` or agent configs.
- Handling ambiguity / blockers: For reversible routine choices within `Owns`, record the assumption and continue. If blocked by an out-of-scope file, missing dependency, or an `Ask first` boundary, **do NOT open interactive TUI ask-user popups**; instead write `status: BLOCKED` in the receipt (or coordination file) with concise options and stop so the coordinator wakes immediately.

### Required Delivery Format (Final Reply / Coordination Section)
Keep prose concise (≤20 lines) and end with a valid `protocol: 2` YAML receipt block whose every claimed check is backed by real primary evidence (logs/exit code):

```yaml
protocol: 2
task: <short-task-id>
vendor_model: <actual-model-and-effort>
base_sha: <base_sha>
source_sha: <head_sha_or_WIP>
source_tree: <git_rev_parse_HEAD_tree_or_subpath_tree>
changed:
  - <relative/path/1>
checks:
  - {command: "<exact command run>", rc: 0, evidence: "<log path or heavy label>"}
status: READY # READY | BLOCKED | PARTIAL
remaining: [] # list exact gaps, or ["NEEDS: consult <question>"]
```
````

## 2. Independent Read-Only Reviewer Brief

*(Pair with `scripts/run-readonly-review.sh --diff BASE..SRC` — plus `--add-dir <dir>` if a sandboxed `claude`/`agy` reviewer must inspect read-only materials outside `--cwd`. The runner automatically prepends `[CONDUCTOR-LEAF depth=1 role=reviewer proto=2 coordinator=...]` and enforces positive single-vendor CLI/model pairing.)*

```markdown
## Review Task: <slice name>
- **Scope**: Review `<BASE>..<SRC>` (see pre-generated diff pack and read full surrounding context files as needed).
- **Allowed ownership globs**: `<glob 1>`, `<glob 2>`
- **Acceptance criteria**: <1–3 crisp requirements>

### Audit Checklist
1. **Correctness & Edge Cases**: Race conditions, state lifecycle leaks, error swallowing, resource cleanup, cross-tenant/cross-session isolation.
2. **Architecture & Seam Quality**: Ownership locality, narrow interface, no compatibility hacks, dual-track drift, or monolithic bloat.
3. **Test Integrity (Anti-Loosening)**: Confirm zero deleted/skipped tests, zero weakened assertions/thresholds, and that new tests truly fail without the fix.
4. **Contract & Policy Compliance**: Matches public contracts and repo rules.

### Required Output Format (FINAL Message Only — Self-Contained)
First non-empty line MUST be an exact standalone verdict (no trailing prose):
`VERDICT: PASS` | `VERDICT: PASS_WITH_MINOR` | `VERDICT: BLOCK`

Then list:
- **Blockers (if any)**: `[B1] file:line — trigger -> concrete impact -> minimal fix` (every blocker MUST cite exact `file:line` verified in source).
- **Minors / Notes**: `[M1] ...`
- **Unverified**: Explicitly list anything not inspected or not executed (mark unread files explicitly; never guess).
```

## 3. Multi-Vendor Council Seat Brief

*(Ensure EVERY file referenced in the brief is inside `--cwd` or passed via `--add-dir` for `claude`/`agy` seats so sandboxed reviewers never have to guess file contents.)*

```markdown
## Council Question: <one-sentence decision to settle>
- **Context & Constraints**: <facts, exact readable files to inspect, hard boundaries>
- **Options Under Evaluation**: Option A / Option B / (propose Option C if strictly better)

### Evaluation Rubric
1. Recommend one clear winner and explain tradeoffs vs alternatives.
2. Separate **verified code/doc evidence** (`file:line`), **assumptions/estimates** (never invent unmeasured latency/cost figures), and **unverified gaps**.
3. Flag hidden P0 risks (data loss, concurrency, migration, lock-in, silent lost wakeups) and specify the minimum verification gate before implementation.

### Output Format (FINAL Message Only — Self-Contained)
- First non-empty line MUST be an exact standalone council verdict (no trailing prose): `VERDICT: OPTION_A` (or `VERDICT: OPTION_<ID>` / `VERDICT: APPROVE` / `VERDICT: APPROVE_WITH_CONDITIONS` / `VERDICT: BLOCK`)
- Concise structured analysis: Decision, Key Evidence (`file:line`), Top Risks & Guards, Unverified Gaps.
```
