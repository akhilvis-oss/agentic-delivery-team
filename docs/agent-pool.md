# Local agent pool (v0.5, experimental)

The pool is an opt-in coordinator over the existing bounded runner. Each approved
story has a dedicated feature branch, registered worktree, runner config and state.
Pool mode accepts any command-line agent implementing the runner's version and
structured-result contract. Lead-and-team uses the same engine: the lead builds
some stories, delegates others, reviews delegated work, and receives independent
review from another slot for its own work. Pool and lead-and-team were [live-tested with two Codex slots](agent-pool-live-trial.md);
other vendors are supported by configuration, not a compatibility claim.

**Lifecycle refresh:** after an owner-authorized correction round, main changes invalidate integration evidence locally without publishing a false execution failure. The existing lifecycle admission guard still runs before rebasing queued work, immediately before refreshed review and before publishing its result. Real-policy integration tests cover queued replacements, repeated completed refreshes and revoked admission. This conditional path was tested with a synthetic GitHub transport, not live App credentials.

## Private setup

The key user runs the pool, lifecycle and agent CLIs. Required tests use a
separate build user. Follow [owner account setup](../INSTALL.md#separate-build-user-runner-pool-lifecycle-and-smoke-only):
Linux `useradd --system`, or a hidden macOS `dscl` service user, shell
`/usr/bin/false`, home `/var/empty`. Protect the key user's home with `chmod 700 ~`.
The sudoers line `<key_user> ALL=(<build_user>) NOPASSWD: /usr/bin/env` excludes
other users including root, direct shells and sudoedit, but env can run any
program as the build user; it is not a sandbox.

Set pool-level `build_user` and `verification_scratch_dir`; they override both
story values, including recreated/refreshed configs. Scratch must already be
build-owned, 0700, outside key HOME, worktrees and agent homes, never under
`/private/tmp`, with searchable parents. Keep the toolchain outside key HOME,
readable/executable by the build user and not writable by it. Linux keys use
[#271's protected key-file setup](v04-lifecycle-digest.md#private-app-authentication-and-first-identity-check).

CLI probes and phases have private HOME under each state's `agent-cli-home`;
trusted Git is unchanged. Put real-HOME-dependent sign-in files in `agent_home`.
The owner checks Codex login status and a Claude version probe with HOME changed
before merge. Agent CLIs still run as the key user and can read keys. Slots share
one build user, so slot homes do not isolate required tests from one another.
A `setsid` descendant can survive group kill; reconcile crashes and clean each
recorded run folder as the build user, never by killing all of that user's jobs.

Copy `runner/pool.example.json` outside every repository and worktree. Keep its
directory 0700 and files 0600. Fill in placeholders locally. It contains commands,
agent homes and budgets and must never be committed. Existing standalone runner
configs without lifecycle can still omit build_user; no daemon or service is installed.

Each slot has a unique ID, agent definition, models and isolated agent home outside
**every registered worktree**, the source repository and pool state. Supply accepted
version patterns and genuinely read-only reviewer flags for your CLI. Every phase
starts a fresh process; no session files, resume or fork are used. A slot is a local
execution resource, not proof of a separate human account or model independence.

Install each agent CLI in a fixed location that does not update itself, for example
a pinned package version in a dedicated prefix, and point the runner's `command`
at that executable. When you upgrade the CLI on purpose, change `version_pattern`
to match and perform the documented compatibility verification.

For unattended Codex automation, prefer API keys with owner-controlled provider
spending limits. The [official authentication documentation](https://learn.chatgpt.com/docs/auth?surface=cli)
recommends API keys for automation. If using per-person subscriptions, use one seat
per real person; this kit does not recommend one person buying multiple seats for
agents. Authenticate each dedicated home yourself; never put credentials in this
example, a task, a command argument, or public evidence. The kit never discovers
provider balances from dashboards, sessions or undocumented endpoints.

Create one dedicated worktree and private runner config per story using the normal
[runner setup](task-runner.md), then explicitly enqueue its task under the same ID
as the pool story. `approved: true` is the owner's explicit local authorization.
Set it only after approval; task text cannot change this setting. For GitHub lifecycle
approval, first use `python -m lifecycle.service --config '<PRIVATE_LIFECYCLE_CONFIG>'
enqueue-only` to make authenticated event-bound claims and jobs without launching
them. Point each pool story at its generated private runner config and claim/job ID.
The pool cannot replace or override lifecycle admission. Stop standalone job runners
for these same configs before enabling the pool; no existing service is stopped for
you. Enqueue-only and pool commands are manual.

Declare priority (smaller first), AC count, roadmap section, expected repository
paths and dependency IDs. Unknown dependencies are rejected; cyclic dependencies
remain waiting for owner correction. Expected files are also enforced by the trusted
runner before committing. Wildcards conservatively conflict with every other story;
prefer exact files or directory prefixes. Same-section or overlapping-file stories
wait until the earlier work is merged. A failed/dirty assignment still reserves its
scope until private owner reconciliation; approval is never inferred from labels.
Do not edit an admitted story's scope/config in place; use a new explicit assignment.

## Run and control

From the kit's trusted source checkout:

```sh
python -m runner.pool --config '<PRIVATE_POOL_CONFIG>' run-once
python -m runner.pool --config '<PRIVATE_POOL_CONFIG>' status
```

One invocation selects a bounded batch in priority order and runs it concurrently.
Run again to drain more work. `mode` is `pool` or `lead-and-team`; `lead` names a
configured slot. Set `max_concurrency` from 1 to the number of slots, `paused: true`
or create `PAUSE` in pool state, and optionally set a story's `force_slot`. Config
changes apply to the next invocation; PAUSE is checked again before each phase.
A pause prevents new phases; it does not kill an existing phase. Use the existing
per-job CANCEL mechanism for bounded cancellation. Forcing never bypasses approval,
conflicts, dependencies, budget, cooldown, review independence or the concurrency cap.

OS locks enforce one active model phase/job per slot and one coordinator per pool.
Worker slot assignment is recorded. A worker releases its slot before waiting for a
reviewer, so two simultaneous builds can exchange reviewer slots without deadlock.
With multiple slots the reviewer must use a different slot; with one slot it uses
the existing fresh read-only fallback. Lead-and-team delegates reviews to the lead
except that the lead's own work is reviewed by another slot. A correction reacquires
the original worker slot; the existing bounded correction policy stays in force.
Never point two independent pool state directories at the same slot homes.

## Budgets and availability

All budget values are owner-defined integer units, such as micro-dollars or usage
allowance units. They are not a live provider-credit balance or a billing guarantee.
`budget` is a cap for this pool ledger's lifetime; `phase_reserve` is charged before
each phase. Use a conservative reserve and provider-enforced spend limits. When an
agent reports `usage_units`, the ledger replaces the reservation with that reported
value, including an overrun. Otherwise it retains the reserve and increments an
explicit unknown-usage count. No usage report means **unavailable**, not zero cost.
Structured reporting is untrusted agent evidence, not an independent billing audit.

Large stories prefer slots with more remaining budget. Below `small_threshold`, a
slot only takes stories at or below `small_max_ac`. A phase needs enough remaining
budget for its reservation. The same limits apply to review. A structured blocked
result with `rate_limited: true` makes the slot unavailable for `cooldown_seconds`.
CLI adapters may normalize a documented quota error to an explicitly configured
`quota_exit_codes` value. Generic process failures are not guessed to be quota errors
and raw stderr is never published. The failed job requires explicit reconciliation;
other ready assignments can use the slot once cooldown expires. No automatic replay
of a failed/interrupted model phase occurs.

## Main changes and integration

The owner must update the **local** configured main after a merge; the pool never
fetches, pushes, merges PRs or changes remote refs. `status` invalidates readiness
when local main differs from `validated_main`. A subsequent run rebases a clean,
unchanged completed branch, reruns every explicit `test_commands` argument array in a disposable copy,
and runs a fresh cross-slot read-only review of the new exact main-to-head range.
Clean queued branches are rebased and receive new immutable assignments in separate state; original frozen assignments and review receipts are retained. Refreshed review jobs
use separate private state. The pool's `validated_main`, current head and refreshed
review receipt are the integration evidence; an old original-job approval is invalid.

Before **every** review (initial, correction, review-only and main refresh), the runner executes
`test_commands` in a fresh independent Git checkout of the reviewed head. The reviewer
retains its configured read-only sandbox and receives the runner's recorded evidence; it
does not rerun required tests in the reviewed checkout. Private job and receipt records
include the exact head, argv, exit status, timestamps, output hash/tail and reported test
counts. Unrecognized counts remain unavailable. Failed required tests cannot become
integration readiness through a reviewer PASS.

Tests receive a filtered environment and a private HOME. OS user separation
restricts key-user files; network access remains available.
The timeout defaults to the job phase timeout (1,800 seconds); pool keys
`verification_timeout_seconds` (optional, 1–3,600) and required `verification_scratch_dir` configure it.
Scratch is required and validated against the build user's ownership and mode
0700. Unavailable scratch, launch, cancellation, timeout or cleanup blocks without
launching the reviewer. See [verification and recovery](task-runner.md#runner-owned-required-tests).
The bundle copy and build user do not provide a network sandbox. Never give tests credentials. A rebase conflict is left intact
and blocks for the owner: no resolution, reset, abort, force-push or dirty-worktree
discard is automatic. Test failure, branch drift, unavailable reviewers, quota and
another main change during refresh also block readiness. Integration detection uses Git ancestry; squashed or cherry-picked work needs owner reconciliation. Check main again immediately
before integration. This is procedural evidence; it does not add a new required
GitHub check or grant merge authority. After tests and a fresh review pass, the coordinator re-checks admission and current main, then updates the original job/receipt and publishes the trusted exact-head review through the existing lifecycle outbox. Intermediate invalidation stays local. A revocation prevents that publication. Check the resulting evidence before integration.

## Stand-up and recovery

Before worker dispatch, the runner preflights each configured verification
program without executing its tests. Pool `test_commands` are private JSON argv
arrays supplied to workers as trusted verification configuration, including the
exact executable; a program path containing a space stays a single argument.
See [command preflight and blocked-worker recovery](task-runner.md#safety-recovery-and-limits).
The stand-up shows safe blocked reason codes and fixed explanations, never worker
prose or configured paths. A blocked worker's dirty files and receipts are
preserved; further work needs explicit owner authorization and a new assignment.

Add absolute private pool config paths to the digest's optional `pool_configs` list.
The factual stand-up includes each safe slot ID, busy/idle/cooldown state, current
story, budget used and unknown usage count, plus fixed waiting reasons for blocked
stories. It publishes no commands, homes, config paths, logs or provider responses.
The digest performs no model calls for pool status and never changes pool scheduling.

After a coordinator crash, a persisted active lease or interrupted job blocks rather
than replaying. Inspect live processes yourself, reconcile worktree/job/slot state and
retain the ledger before any new assignment. No process ID from disk is signalled.
The pool never removes a story or worktree automatically. After a trial, verify all
phases stopped, retain sanitized evidence, then remove only its throwaway repository,
worktrees, homes and private state; keep unrelated credentials and services intact.
