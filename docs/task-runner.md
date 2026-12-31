# Local task runner (v0.3, experimental)

The primary agent explicitly queues an approved text assignment. A separate CLI worker leaves task changes uncommitted. The trusted runner validates and commits them; a fresh independent reviewer checks the exact base..head range in the configured read-only mode. At most two worker/runner-commit/review rounds run. Standalone jobs wait for the primary and owner to integrate unless [lifecycle delivery is explicitly enabled](#opt-in-standalone-pr-delivery). With that opt-in, the runner can perform authorized pushes and PR publication and enable auto-merge or merge directly when policy permits; control-critical and release merges remain owner-only. The runner never invents work, deploys, installs dependencies or controls services.

A review-only assignment skips the worker and gives the primary's committed work the same independent review. `ready_for_integration` is a structural, local outcome, not authenticated human approval or permission to merge.

## Installation and configuration

Use Python 3.11+ on macOS (launchd) or another POSIX platform (manual scheduling). There are no Python runtime dependencies. The tests use the repository's pinned development tools and fake agents only.

1. Keep a trusted copy of `runner/task_runner.py` outside the worker's writable worktree, or in an operator-controlled installation. Do not run coordinator code from a branch an agent may modify.
2. Create a dedicated feature worktree and a private state directory **outside** it. Only one runner state directory may coordinate that worktree. Pause the runner and wait for its current job to finish before using an editor or agent there.
3. Copy `runner/config.example.json` and `runner/profile.example.json` to private, uncommitted locations. Replace all angle-bracket placeholders. All configured filesystem paths are absolute; no shell expansion occurs. Set actual worker/reviewer model identifiers locally, and set `commit_identity.name` and `commit_identity.email` to the author/committer identity that the runner should use. Existing configs must add this identity before work jobs can dispatch; review-only jobs do not commit. All phases use fresh sessions, including correction rounds and later assignments. Omit `worker_start` or set it to `new`. Resume/fork and `worker_thread_id` are rejected; follow-up [#20](https://github.com/akhilvis-oss/agentic-delivery-team/issues/20) tracks a documented coordination design.
4. Set `agent_home` to a dedicated private agent home outside the worktree, separate from `state_dir`. Authenticate that CLI home yourself using your normal account workflow. Do not copy credentials into this kit. The runner does not read agent auth files or assume an account/seat. Required tests switch OS user as described below. Its agent subprocesses inherit only a small environment allowlist, apply only the explicitly configured `agent.environment`; the shipped Codex example selects this dedicated `CODEX_HOME` and ignores user CLI config; inherited provider keys, GitHub tokens, Git overrides, editor settings and `PYTHONPATH` are stripped. Configure accounts independently from the primary's environment.
5. Keep state, prompts, logs and results private and uncommitted. State directories have mode 0700; JSON, prompt, log and lock files have mode 0600. Atomic JSON replacement avoids partial records. Protect the config and profile with equivalent local permissions. The state contains task text and agent output; never publish it.
6. Start manually with the commands below. Only after checking the private configuration, optionally fill every `__PLACEHOLDER__` in `runner/launchd.plist.example`. Choose a unique service label, trusted script/Python paths, private config and private stdout/stderr log paths. `Umask` 63 is octal 077. Validate your filled template using `plutil -lint`, then install it in your own LaunchAgents directory and use `launchctl bootstrap gui/$(id -u) <your-plist>` if you choose. The kit does not install/start/stop a service. Do not reuse another project's service label or state directory.

The profile owns `worker_prompt`, `reviewer_prompt`, default `scope`, named `extra_scopes`, exact allowed uncommitted `coordination_files`, and optional `commit_policy` limits/additional deny patterns. Optional scopes require an explicit `--scope NAME` at enqueue, apply to the worker only, and cannot authorize bypassing sandbox/approvals or the runner's universal restrictions. Use an empty coordination list unless status-only local files really need an exception. No globs are interpreted in that list. The runner commits permitted non-coordination changes before review. Remove commit instructions from project profiles and task briefs, including instructions to leave the final delivery uncommitted. The runner supplies the phase-specific handoff policy itself; see the fixed lifecycle notes below.

The queue saves the full profile, selected scopes, task text, its SHA-256, original base commit, job kind, optional review head, dependency, worktree and branch in an integrity-bound assignment. Later task-document/profile edits cannot change queued work. The hash detects accidental edits; it is not a signature against a malicious local operator who can rewrite state. A dependent job keeps its original assignment baseline and records its exact reviewed predecessor baseline separately.

## Fixed phase lifecycle notes

Set `readiness: true` in the private runner configuration to add a fresh read-only
readiness session before the first build for each owner approval or re-approval,
including saved-work continuations. The switch must be a boolean and defaults to
`false`. Phases are readiness (when needed), worker, runner commit, required
checks, then independent review; correction rounds retain their existing budget.
Readiness uses the reviewer model and read-only flags, reads the story, `AGENTS.md`
and its named documents, and checks contradictions, uncheckable criteria and
commit-denied paths unless explicitly owner-delivered. The readiness prompt
tells the reviewer to ignore **Nice to have**. A worktree fingerprint
guards the session. Questions stop at round 1 with `readiness_question`; safe
questions are quoted unchanged, while the existing public-question filter
withholds unsafe text. Answer under **Owner decisions**, then re-approve.
Each readiness check costs one additional agent session, recorded privately
and stated in the public stop notice. A readiness stop saves no head and uses
no continuation. Automatic primary continuation, delivery-only continuation,
pre-dispatch stops, review-only jobs and pool phases run no readiness session.

At the same first start, the runner compares the final backticked commit on
the approved story's `Dry run` lines with the build base. For a saved-work
continuation, it uses the fetched review base. The check runs even with
`readiness: false`. A changed file cited outside code fences or an unavailable,
ambiguous or non-ancestor commit sends the story through the same read-only
readiness session with the comparison and a bounded diff. This costs one
extra agent session when readiness is off. With readiness on, it adds context
to the existing session. No recorded commit or no changed cited file leaves
the existing readiness behavior in place. A system retry of readiness reuses
the saved comparison. The baseline and changed files stay in the private receipt.

The live readiness replay is an owner-run M1 exit check; synthetic tests cannot
establish how a real model judges the story.

The runner always appends a fixed lifecycle note to every phase prompt, after all profile/scope/task text, correction findings and worker claims. Profiles cannot remove, configure or override this runner policy; project instructions appear alongside it. The note is generic across agents and models:

- **Worker:** leave all task changes uncommitted; do not stage, commit or change history or Git administrative files. The trusted runner validates paths and commits after the worker exits. This is a worker handoff rule, not a final delivery requirement.
- **Reviewer:** for work jobs, the runner has committed the worker's changes before review. A runner-made commit and clean worktree are expected inputs, not findings. Judge the exact base..head range against the assignment. A review-only job supplies existing commits and runs no worker phase.

These notes are included in the first round, every correction round, and review-only prompts. Adopters should describe implementation, tests, review checks and project scope in profiles and tasks **without repeating commit instructions**. The example profile's prompt placeholders need no lifecycle wording. Older saved assignments retain their text, but receive the current fixed note when dispatched; remove conflicting wording from new briefs rather than asking an agent to alter history. The note makes instruction precedence explicit; prompt assembly cannot guarantee model obedience. The runner's commit validation, exact-range checks and reviewer fingerprint remain the enforcement mechanisms.

## Commands

Substitute private absolute paths and full 40-character commit SHAs. Commands here are examples, not automatic actions.

```sh
python runner/task_runner.py --config '<PRIVATE_CONFIG_JSON>' enqueue \
  --id small-feature --task '<APPROVED_TASK_TEXT_FILE>'

python runner/task_runner.py --config '<PRIVATE_CONFIG_JSON>' enqueue \
  --id later-feature --task '<APPROVED_TASK_TEXT_FILE>' \
  --delay-seconds 3600 --after-task small-feature --scope optional-check

python runner/task_runner.py --config '<PRIVATE_CONFIG_JSON>' enqueue \
  --id primary-review --kind review --task '<REVIEW_BRIEF_TEXT_FILE>' \
  --base '<FULL_BASE_SHA>' --head '<FULL_HEAD_SHA>'

python runner/task_runner.py --config '<PRIVATE_CONFIG_JSON>' run-once
python runner/task_runner.py --config '<PRIVATE_CONFIG_JSON>' status
```

A review-only job requires HEAD at the supplied review head, with base an ancestor. It never runs a worker or correction worker, and does not accept optional worker scopes or dependencies. Findings end as `needs_primary_review`; a fresh explicit assignment is needed after corrections.

IDs are unique lowercase letters/digits/hyphen/underscore, at most 80 characters. Reusing an ID is rejected, even for failed jobs. Delays are 0–86400 seconds and make no model calls (not even a CLI probe) before eligibility. The queue is deterministic by ID; waiting dependencies do not automatically re-order work or launch unrelated tasks. A dependency must be `ready_for_integration`, carry a valid successful review of its recorded head, and match the current **clean** worktree exactly. There is no automatic rebase or cherry-pick.

## Agent contract and configuration

Any agent can be configured if it can run non-interactively in a given folder, accept a prompt file or stdin, write a final JSON answer to a runner-named file, and exit nonzero on failure. A phase succeeds only after **zero process exit, a final answer passing the runner's complete schema, and the existing Git checks**. The runner saves stdout/stderr as private opaque logs; extra text, unknown events, or missing event streams never determine success. There are no per-agent parsers or code paths. Each job records `agent-file-v1` and the full matched version output.

Follow [Set up your coding agent](#set-up-your-coding-agent) before assigning work.

The `agent` object contains:

| Field | Contract |
| --- | --- |
| `command` | Nonempty argv array; first argument is an absolute executable path. Never a shell command. |
| `version_command` | Nonempty argv array probing the version without a model call; absolute executable, 10-second timeout. |
| `version_pattern` | Regex matched against the **entire stripped stdout** of a successful version probe. Empty, mismatched or unavailable output blocks before dispatch. |
| `worker_flags`, `reviewer_flags` | Optional argv arrays inserted at one standalone `{role_flags}` argument. Reviewer flags must select the agent's read-only mode when available. |
| `environment` | Optional explicit mapping for agent home/auth selection. Inherited provider keys are stripped. No automatic credential discovery, reading or forwarding. Standard HOME/PATH, Python path and Git/loader overrides cannot be replaced here. |

Command/flag placeholders are `{worktree}`, `{agent_home}`, `{model}`, `{prompt_file}`, `{output_file}`, and `{schema_file}`. Version/environment templates accept only `{worktree}` and `{agent_home}`. Formatting, conversion, attribute access and unknown placeholders are rejected. Arguments stay separate even with spaces or shell metacharacters. Literal braces must be doubled. Stdin always contains the prompt; a file-based agent may use `{prompt_file}` instead. The prompt also names the final-answer and schema files, so agents without native schema flags can still implement the contract. The runner validates independently.

`runner/config.example.json` ships a Codex definition using `exec`, stdin, `--output-schema`, `--output-last-message`, automatic worker approval review and read-only reviewer flags. No model identifier is supplied by the kit. Other agents require locally configured commands, permissions and verification.

### Set up your coding agent

1. Install the CLI at a fixed path that does not update itself, such as a pinned package in a dedicated prefix. Confirm the executable with the owner and use its absolute path in `command` and `version_command`.
2. Sign in under the dedicated private `agent_home`. Set the worker and reviewer model names for your installation.
3. Replace `<ACCEPTED_AGENT_VERSION_REGEX>` in the private config with a regex from the confirmed executable's entire stripped `--version` output. Escape metacharacters and encode the pattern as a JSON string. Anchors are optional because the pattern must match the entire output. Keep the output private. An unfilled placeholder stops the first story with `prerequisite_failed` before any model call.
4. Run the [compatibility check](#upgrading-your-coding-agent) before real work. The runner needs the [agent contract](#agent-contract-and-configuration); Codex's `exec --output-schema --output-last-message` is one way to meet it.

### Use a different agent for reviews

To use a second CLI, add this top-level entry to your private runner config.
Replace the placeholders with your program's actual arguments and settings.

```json
{
  "reviewer_agent": {
    "agent_home": "<ABSOLUTE_PRIVATE_REVIEWER_HOME>",
    "command": ["<ABSOLUTE_REVIEWER_EXECUTABLE>", "{role_flags}", "--model", "{model}", "--output", "{output_file}"],
    "version_command": ["<ABSOLUTE_REVIEWER_EXECUTABLE>", "--version"],
    "version_pattern": "<ACCEPTED_REVIEWER_VERSION_REGEX>",
    "reviewer_flags": ["<READ_ONLY_FLAG>"],
    "environment": {"REVIEWER_HOME": "{agent_home}"}
  }
}
```

Builds use `agent`. Readiness and review use `reviewer_agent` with the existing
`reviewer_model`. **Supply genuinely read-only flags for that CLI.** The runner
cannot infer what a flag permits. It still checks the worktree fingerprint,
validates the result and enforces the phase time limit.

Use a dedicated reviewer home outside the worktree, separate from `state_dir`
and the worker's home. Sign in there and replace `REVIEWER_HOME` with the
variable your CLI uses. In reviewer templates, `{agent_home}` refers to this
directory. The reviewer gets its own private `HOME` under
`<state_dir>/reviewer-cli-home`. Both programs share the top-level
`auth_exit_codes` and `quota_exit_codes`.

The runner and doctor check both programs against their own version patterns.
If either fails before a build, the runner starts no build session and names
the failing role in the job and receipt. Omit `reviewer_agent` to keep using
`agent` for every phase. Saved jobs need no migration. Pool slots keep their
own agent settings.

### Migration and CLI upgrades

Stop the runner and reconcile any active/interrupted job before updating. Replace old `codex_bin`/`codex_home` settings with `agent` and `agent_home` from the example, populate private executable paths and model/identity placeholders, remove `worker_thread_id`, and remove or set `worker_start: new`. Legacy configurations are rejected rather than silently reinterpreted. Do not delete job/receipt records; old managed-thread files are simply unused. This configuration migration and removal of resume/fork are approved scope for #18.

#### Upgrading your coding agent

The runner stops with `prerequisite_failed` when the CLI version changes. The owner authorizes the upgrade. Review the new version's official flags and failure/output contract first, then re-pin `version_pattern`.

For the compatibility check, run **one throwaway live job** and independently inspect its review, runner-made commit, final job JSON and receipt. Use private state and agent home outside the disposable repository, turn GitHub receipts off, and use no background service or other projects. Require `ready_for_integration` and a reviewer verdict. Capture evidence and delete the disposable data. An already configured [live smoke test](smoke-test.md) may replace the throwaway job. A version regex match or synthetic tests alone are insufficient. The owner checks the result before real work resumes. Version-policy evolution remains follow-up #15.

## Safety, recovery and limits

Before dispatch, the runner checks that configured agent, version-probe and
verification programs exist and are executable. Verification preflight resolves
bare program names through the runner's PATH; absolute executable paths are
recommended for reproducibility. Repository-relative programs are checked against
the assigned worktree and retain their relative spelling in the disposable test
checkout. This preflight does not execute test commands or prove that modules,
arguments or dependencies are available. The existing CLI version probe still runs.

Commands are JSON argument arrays, never shell strings. A path with spaces is one
argument, without embedded shell quotes, for example:

```json
{"verification": {"commands": [["/opt/example tools/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]]}}
```

Workers receive clearly labelled private trusted verification argv before
implementation, including the configured executable (or its PATH resolution).
The runner uses the same resolution for its checks. Keep argv out of public
evidence. Missing tools block safely; the runner never installs dependencies.

The built-in worker note tells the worker to correct test, lint and build failures
caused by its own changes within the same run. `worker_check_attempts` sets the
total check-attempt limit, including the first attempt (default 3; integer 1–10).
This is separate from worker/reviewer correction rounds and the phase timeout.
The worker reports `ready_for_review` only after required checks pass. An
unavailable environment, dependency or tool stops immediately; exhausted attempts
or unrelated failures also stop with `blocked` and the `blocked_check` category.

One exception applies when the sandbox clearly refused an operation an existing
test needs and the runner's required commands include that test. If either is
uncertain, the worker stops. Otherwise it runs the remaining tests, lists the
affected tests in `limitations` and may report `ready_for_review` if all other
checks pass. The reviewer raises a P1 unless the evidence confirms the commands
cover those tests and none were skipped. The runner's required run must pass.

The worker must never install dependencies, substitute configured tools, change
test configuration to pass, or delete, skip or weaken tests to make a check pass.
Only remove a test when the story removes the behaviour it covers. The bound is a prompt rule,
not a count independently enforced by the runner; the runner's required-test run
after delivery is unchanged and still decides. No blocked phase is replayed except a system retry, which re-runs a phase that ended with a listed exit code; an interrupted phase is still never replayed.
Exploratory searches, lookups and listings may fail normally; recover and continue.
Avoid the unqualified instruction **"stop on any failure"** in task text.

- A nonblocking `flock` serializes the entire execution/review/correction cycle. `PAUSE` in the private state directory prevents new jobs; an existing phase continues. `CANCEL` stops the runner's current owned process group and prevents new jobs. Branch/HEAD changes block. A worker changing history blocks. A fresh story’s first round without committable changes, or a coordination-only round, also blocks. Corrections with file changes get their own runner-made commit. A clean lifecycle correction round, or the first round of a continuation, can return `ready_for_review` without file changes: the runner records the round in `evidence_rounds`, publishes `committed` at the unchanged head, re-runs its checks and starts a fresh review. These rounds count toward the existing limit. If the last round is an evidence round and review still needs changes, it stops at `needs-owner` with `runner_evidence_missing`; changed rounds and disagreements keep their existing stops.
- Each phase has a configured 60–3600 second timeout. The runner creates a separate process group and terminates/reaps only that newly owned group on timeout, cancellation, failure or completion, including descendants. It never signals a PID recovered from disk. SIGTERM performs owned cleanup; SIGKILL/power loss cannot. An unclean `running_*` record becomes `interrupted`, is never replayed, and blocks further dispatch until the operator reconciles it.
- After a crash, inspect private task/phase records, reconcile the worktree, and verify that the old agent and descendants have stopped. Do not use a stale recorded PID as proof of ownership. Only then run `acknowledge-interruption --id <TASK_ID>` with the same `--config`. This records manual reconciliation; it neither kills anything nor requeues the task. Queue a **new ID** if further work is authorized. Never delete records to force a retry.
- The shipped Codex worker uses workspace-write with automatic approval review. The reviewer uses `--sandbox read-only` and `--ask-for-approval never`. No bypass flags or additional writable directories are used. Treat the CLI/OS sandbox as the write-prevention boundary; the runner is not an independent security sandbox. Native integrations and host policies need their own controls. Project instructions and operator configuration are trusted inputs.
- The worktree fingerprint checks HEAD, branch, tracked diffs, index state and every untracked/ignored file (symlinks are hashed as links) before/after review, even if the reviewer fails. Unexpected mutation rejects review. This detects content changes inside the worktree, not effects elsewhere on the machine, every metadata or change-and-restore operation, or changes to the Git administrative directory. Isolation varies by agent. Use a dedicated macOS user for agent automation to limit its access to unrelated files, credentials and services; configure equivalent OS isolation on other platforms. Large ignored datasets make it expensive; use a small dedicated worktree, with data/state elsewhere.
- Review results must match the complete schema. Missing/malformed final answers, bad field types, nonzero exit or findings accompanying `ready_for_integration` can never approve. Correction rounds are bounded at two; unresolved findings stop for the primary. Filesystem errors or a damaged queue fail closed; writable storage is necessary to persist receipts.
- The runner lock and process ownership coordinate cooperating processes; they cannot stop an unrelated editor, another runner using a different state directory, a malicious local user, or a daemon that deliberately escapes its process group. Do not work manually in the worktree during dispatch. No automatic production actions or merges are authorized by a successful receipt.

## Receipts

Every enqueue/state update writes `receipts/<task-id>.json`, including queued, deferred, blocked, interrupted and failed outcomes. Version 2 contains status, base/head commits (head may be null until delivery), a fixed runner-owned summary, a UTC timestamp and the private commit/refusal records described below. Full task and agent results remain private in `tasks/` and `runs/`.

GitHub receipt comments default **off**. Enabling `github_receipts.enabled` and explicitly setting `github_receipts.repository` opts into posting a terminal receipt only for a job enqueued with `--github-number <ISSUE_OR_PR_NUMBER>`. Authenticate the separate `gh` CLI locally. Its client sends an argument-vector API request, never a shell command. Only the original five public receipt fields, optional runner commit SHA/`committed_by: runner` metadata and the safe blocked reason described below are rendered; refusal paths, task text, prompts, logs, model summaries, config and environment are never copied into comments. The public summary is a fixed runner message, not potentially sensitive agent prose.

Blocked receipts add `blocked_reason` with a machine-readable `reason_code` and a
short `reason`. Codes include `prerequisite_failed`, `worker_reported_blocked` and
`reviewer_reported_blocked`. Runner-authored reasons identify command preflight
(including the configured check's one-based index), agent compatibility,
assignment safety or runner required checks. Workers can supply the optional
structured `blocked_check` field: `preflight`, `build`, `story_tests`,
`runner_checks`, or `prerequisite` (or `null` when none applies). For a blocked
result, the runner maps this allowlisted category to a distinct fixed explanation,
so receipts and stand-up distinguish a failed build from unavailable story tests.
Existing clients that omit the field retain the generic worker-blocked message.
Unknown categories are rejected; a non-null category requires blocked status.

Lifecycle stops (`blocked`, `needs-owner`, `needs-primary`) carry a non-null fixed
reason code. Workers also report the optional, allowlisted `blocked_cause`:
`unavailable`, `attempts_exhausted`, or `unrelated_failure` (null when no check
applies). A non-null cause requires blocked status and a check category; older
clients can omit it. The runner preserves its configured attempt bound in the job.
The lifecycle issue comment distinguishes a check that couldn't run from checks
still failing after that bound, and gives the owner's next step. Reason codes
include the category and cause (`worker_story_tests_unavailable`, for example),
plus the configured bound for exhaustion (`worker_story_tests_attempts_exhausted_3`).
Older results without a cause retain `worker_<blocked_check>` and explicitly say
the specific cause wasn't reported. Fixed public prose never includes worker
summaries, private paths, logs or test output.
The existing outbox handles outages and uncertain writes without replaying work
or duplicating a confirmed comment.
Reviewer reports use a fixed message. Detailed check names and explanations stay
private and are never inferred from arbitrary worker text. Public receipts and the factual
stand-up validate reasons against the runner's safe vocabulary, falling back to
a generic safety-preflight reason for unknown or altered data. This change does
not enable scheduled stand-up.

Lifecycle jobs stopping at `needs-owner` or `blocked` save builder edits through
normal runner commit policy, with message `runner: job <job> saved at stop`.
Policy refusal still stops the job and publishes a fixed warning without paths;
refused files remain uncommitted for operator reconciliation. Preflight stops
before builder execution never adopt pre-existing dirty work.

A stopped job with runner-committed work pins its head locally at
`refs/agentic/continue/<job>`. The lifecycle record's `commit` identifies that
head. Its notice explains how to continue or restart. The ref is local and is
deleted after successful merge cleanup or verified owner close; dirty/unmerged
worktree safeguards still apply.

Re-approving continues the newest local saved work for this story, merged with
the latest target branch. No commit ID is needed. Jobs without saved work are
skipped; an integrity failure in the newest saved job stops with
`continuation_commit_unrecorded`, never silently starts fresh. Saved work includes
runner-saved stops, reviewed heads and heads awaiting automatic Primary review.
There are at most two counted continuations per story, each with one correction
round. A non-primary continuation counts only when the approved story text is
unchanged from the immediately previous claim and the saved stop's kind is not
"Waiting on the system". Older claims missing task text or a recorded stop reason
count conservatively. A text change resets the count to zero, and that
continuation does not count. Comparison ignores line endings, a Continue from
block, an empty Saved work answer, `Restart: fresh` under Owner decisions and
outer whitespace; internal whitespace and all other edits are new information.
Every previous claim supplies comparison text, including Primary, readiness and
pre-dispatch stops. An edit reverted before re-approval still counts.

Repeated re-approvals after "Waiting on the system" stops are accepted: each
follows automatic system retries and an owner action. An uncounted continuation
is accepted even at two counted continuations; its runner number stays at most 2.
Automatic Primary continuation uses the same path with no correction round and
does not count against that limit. Readiness stops do not count either. Delivery
settings always come from the main runner template; per-run limits are unchanged.

To start over, add exactly `Restart: fresh` on its own line under `## Owner decisions`
or `### Owner decisions`, then re-approve. It takes effect only when absent from
the last dispatched approval's text and resets the count. Remove the line before
a later re-approval; editing a story during a run stops it. Claims stopped before
dispatch do not become the comparison text for detecting a new restart directive.

If the reviewed saved head is current against the fetched target and the approved
scope is unchanged, the service only delivers it. Legacy continuation blocks,
the old Saved work field and the restart directive are ignored for that scope
comparison. A legacy block never selects a commit; the dispatched notice explains
that the latest saved work is used.

With an open PR, re-approval or restart stops with `pr_open_reapproval` (Needs your
decision). Close the PR and re-approve to rebuild, or merge it and add
`status:merged` to finish (#184). The old delivery loop ends permanently without
another notice; the PR and auto-merge setting stay as they are. A merge may first
produce a public "blocked → merged was rejected" comment and one failing lifecycle
check; adding `status:merged` finishes the story. Auto-merge may still merge it
by itself.

A failed/uncertain comment does not change the local execution result or erase its receipt. Delivery is marked attempted **before** sending and is not retried automatically, preventing duplicate comments after a crash/ambiguous response. Inspect GitHub before any manual retry. The fake-client tests verify payload boundaries, default-off behavior and failures; this PR does not post a live receipt or install launchd.

## Synthetic verification

`tests/test_runner.py` covers bounded corrections, delays, exact reviewed dependencies, review-only jobs, immutable assignments, private receipts, cancellation/timeouts with descendant cleanup, stale phase output, crash reconciliation, exclusive locks and reviewer mutation detection. `tests/test_runner_commits.py` covers runner-owned commit/refusal behavior, concurrent changes and safe Git operations.

Issue #18 replaces earlier rollout-parser tests with assertions that fresh jobs **never open or enumerate agent storage**, including malformed synthetic session files and stale managed-thread files. A non-Codex fake CLI exercises prompt-file input, a custom version command/pattern, different role flags, two fresh correction/review rounds and runner-made commits without any agent-specific code. Extra/missing/malformed stdout is opaque. Missing/malformed/incomplete final answers, nonzero exit even with a valid answer, contradictory status, invalid configuration and resume/fork requests cannot approve. Existing Git integrity, recovery and concurrency tests remain in place.

Run `python -m pytest -q tests/test_runner.py tests/test_runner_commits.py` for the focused suite, or the repository's full checks from README. Fixtures are synthetic; no test launches a model, uses real credentials or accesses another project's state or services. Historic session/fork test correspondence from #13 is superseded by the owner's fresh-only decision; that behavior is not claimed as supported.

## Commit validation and operator migration

The agent command's sandbox flags are unchanged. The worker leaves files uncommitted and reports `ready_for_review` after implementation and tests. The trusted runner then:

1. Requires a clean starting index/worktree except for explicitly allowed coordination files (ignored new files are not candidates). This prevents committing unrelated operator work. It refuses absent/placeholder runner identity before dispatch. It verifies the configured repository root, branch and expected HEAD, both after the worker returns and just before publication. Worker-made commits or branch changes block even if the worker reports blocked.
2. Collects tracked modifications/deletions and new untracked files, excluding ignored and coordination paths. Tracked files newly matched by ignore rules are excluded too; if they remain dirty, the exact-review cleanliness check will block/fail review rather than silently include them.
3. Validates repository-relative paths, protects `.git` components (including case variants), rejects parent-directory symlinks, and checks final symlink targets. Internal final symlinks may be committed as links; external/invalid targets and targets in protected/denied locations are refused. All submodules/gitlinks are conservatively unsupported, including internal ones; the runner never follows or initializes their Git pointers. Special files are unsupported. Safe regular-file reads use no-follow directory/file descriptors and bounded snapshots; final revalidation rejects changed inputs.
4. Applies the built-in deny patterns `.env*`, `*secret*`, `*credential*`, `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `*.pem`, `*.key`, `*.p12`, `*.pfx` to the whole path and its components, case-insensitively. `commit_policy.deny_patterns` adds project-specific patterns; defaults cannot accidentally be removed. Defaults: `max_files: 100`, `max_file_bytes: 1048576`, `max_total_bytes: 10485760`. All limits are configurable positive integers. The example's extra deny placeholder should be replaced or removed locally.
5. Builds an isolated index from the expected parent and snapshots. It hashes raw bytes without attribute conversions, disables include-defined filters, external diff/textconv drivers, hooks/signing/fsmonitor and inherited global executable Git config, and never stages unrelated index entries. It publishes to the explicit configured branch with an old-SHA compare-and-swap, then installs the resulting index. Existing Git lock files cause a refusal; the runner never deletes another process's locks. As elsewhere, unrelated editors/processes must not concurrently mutate the worktree; these checks do not replace the OS sandbox or cooperation.
6. Creates the fixed message `runner: job <ID> kind <KIND> round <N>`, with both author and committer taken from `commit_identity`. Each correction is a separate child commit. A new independent reviewer inspects the original base through the latest runner-made head, with the existing fingerprint/schema checks.

This changes the local worker contract and adds required configuration for work jobs. Keep runner source outside the agent's writable worktree. The effective `core.excludesFile` is resolved through a data-only config read (with local/include precedence and the default XDG/HOME ignore path preserved), then explicitly passed to sanitized Git operations. Executable global config is not re-enabled. Git is already a runtime prerequisite; no new Python dependency, CLI range extension, permission override or automatic service installation is added. Deny/size validation cannot detect every secret in arbitrary allowed content: operator scoping, repository-specific checks and owner review remain required.

## Machine-readable commit records for the stand-up

Private `tasks/<job-id>.json` and `receipts/<job-id>.json` have `schema_version: 2` and the same two arrays:

| Array / fields | Meaning and digest use |
| --- | --- |
| `runner_commits[]`: `commit_sha`, `job_id`, `job_kind`, `round`, `file_count`, `committed_by`, `timestamp`, `state` | `committed_by` is always `runner`. Only records with `state: committed` belong in “Done since last digest”. Deduplicate by `(job_id, round, commit_sha)` and use `timestamp` for the reporting window. |
| `commit_refusals[]`: `job_id`, `job_kind`, `round`, `reason`, `paths`, `timestamp` | Refusals block the job. These belong in “Needs your decision”, deduplicated by job/round/reason/timestamp. `paths` are offending repository-relative names (or rejected malformed input); a history/identity/lock refusal may have no paths. Keep them private. |

Reason codes include `outside_or_invalid_path`, `git_metadata`, `denied_path`, `external_or_invalid_symlink`, `symlink_parent`, `denied_symlink_target`, `submodule_not_supported`, `submodule_or_directory_not_supported`, `special_file_not_supported`, `file_count_limit`, `file_size_limit`, `total_size_limit`, `history_changed`, `concurrent_change`, `preexisting_staged_changes`, `preexisting_worktree_changes`, `configure_runner_identity`, `no_committable_changes`, `git_lock_busy`, `git_operation_failed`, `git_configuration_unavailable`, `worktree_must_be_repository_root`, and `unreadable_or_changed_path`. New readers should tolerate additional reason codes and keep the job blocked.

Before ref publication, a commit's intent is persisted as `state: prepared`. After publication it becomes `committed`; a failed ref lease becomes `not_published`. A crash may leave a prepared SHA whose publication is uncertain: show it under “Needs your decision”, compare the recorded SHA with actual repository history during manual reconciliation, and never rerun or report it as done automatically. If publication succeeded but index refresh fails, the committed record survives and the job fails safely before review. JSON updates are atomic, but Git publication and receipt updates are not one filesystem transaction.

These files are a stable input contract, not an implementation of the stand-up digest. Local `status` now includes private refusal metadata; do not paste it publicly. The GitHub client receives a separately filtered object: fixed status/summary/timestamp/range plus committed SHA and `committed_by` only. Prepared records, refusals, file paths, counts, task text and agent output are never passed to it.

## Optional v0.4 issue lifecycle

See [lifecycle and digest setup](v04-lifecycle-digest.md). Adding a private absolute `lifecycle_config` opts a runner into event-bound service dispatch, canonical P0/P1/P2 findings, private review history and synchronized metadata-only issue records. Standalone v0.3 dispatch remains available without this option. New lifecycle jobs allow an initial delivery plus at most two correction rounds; review-only jobs still never run a correction worker. The lifecycle worker schema adds a nullable structured `disagreement`; the default standalone worker schema is unchanged. All review outputs now use the canonical severity enum. Historical critical/high/medium/low/minor map to P0/P1/P1/P2/P2; unknown severity requires primary review rather than silent downgrading. Do not rewrite old receipts or reinterpret an old verdict as approval of a new head.

## Runner-owned required tests

For standalone jobs, optional private config `verification` enables runner-owned
checks before every reviewer dispatch. Existing configs without this key retain
their behavior; the pool always supplies its required `test_commands`. For example:

```json
{"verification": {"commands": [["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider"]], "timeout_seconds": 1800}}
```

Any check a story’s criteria require must be one of the runner’s required checks, configured by the operator in `verification.commands` (or the pool’s `test_commands`). Stories cannot select runner commands. Both example configs include pytest, Ruff and the private-content check using `<ABSOLUTE_PYTHON_EXECUTABLE>`.

Commands are explicit argv arrays (no shell interpolation); use an absolute executable
when needed. Do not put secrets in argv or output. Each review attempt gets a private,
disposable independent Git clone checked out at the exact reviewed SHA. It has its own
index and copied objects, no origin, user hooks/config or alternate object database,
and excludes untracked and ignored source files. Tests can create fixtures, cache and
bytecode in this copy without granting the reviewer writes. Submodules and symlinks
escaping the copy are unsupported and block. Locally installed dependencies must be
available through the configured executable: untracked virtual environments and ignored
artifacts are not copied or installed automatically.

With `build_user` set, required tests run through `/usr/bin/sudo -n -u
<build_user> -- /usr/bin/env -i`, started at `/`. A shell applies umask 077,
changes to the independent checkout, then execs the configured argv. The reviewed
HEAD is handed over on stdin as a Git bundle; source-tree submodule and symlink
checks precede handover. The build user checks the resulting HEAD and absence of
alternates before any test command. Tests receive a filtered environment and
`HOME` pointing to their run folder.

`verification.scratch_dir` is required with `build_user`: an existing directory
owned by that user, mode 0700, outside the key user's home, all registered
worktrees and agent homes. Every parent must be searchable; `/private/tmp` is
unsupported. There is no fallback. Lifecycle-mode runners require this setup;
a standalone runner without `lifecycle_config` can omit `build_user` and retain
same-user tests and default scratch under runner state.

User lookup and a noninteractive true probe run at startup and before each
verification. Missing, current-user, root and unavailable identities refuse
startup. Invalid scratch, launch failure, cancellation, timeout (1–3,600 seconds)
and failed cleanup block verification. Only that run's group is killed as the
build user; sudo itself is never signalled by the runner. A -9 return is blocked.
Interrupted runs need owner reconciliation and cleanup as the build user.

Use the [owner setup script](../INSTALL.md#separate-build-user-runner-pool-lifecycle-and-smoke-only)
for Linux and macOS service accounts with shell
`/usr/bin/false` and home `/var/empty`, the sudoers rule
`<key_user> ALL=(<build_user>) NOPASSWD: /usr/bin/env`, and `chmod 700 ~` for
the key user. That rule excludes other users, root, direct shells and sudoedit;
`env` can run any program as the build user, so this is not a sandbox. Put the
readable/executable, build-user-unwritable toolchain outside the key user's home.

Agent CLI probes and phases get private `HOME=<state_dir>/agent-cli-home`, mode
0700. Trusted Git keeps its original environment. Store sign-in as files in
`agent_home` when real-HOME/Keychain sign-in would otherwise be required. Before
merge, the owner checks `codex login status` and a Claude version probe with
HOME changed. Agent CLIs remain the key user and can read keys; pool slots share
one build user, `setsid` descendants can survive a group kill, and crash cleanup
must run as the build user. Network isolation is outside this change.

The runner snapshots actual source bytes/types/modes and relevant Git index, HEAD
and configuration before and after tests, without trusting index flags or Git diff.
Unrelated branch refs can advance concurrently. A change blocks without resetting or hiding it. This protects normal fixture/cache
writes by isolation and detects checkout drift, rather than containing hostile code.
It cannot undo disclosure or other host/network effects.

Private job JSON and local receipts contain `verification_runs`: head, round, command
set hash, timestamps, per-command argv, status/exit code, output hash and bounded output
tail, plus reported pytest counts or unittest total. Other count formats remain null;
the runner never infers zero tests or independent coverage from an unknown summary.
Full output is kept privately in `test-runs`. The strictly read-only reviewer receives
the corresponding evidence as data and must assess sufficiency and failures without
rerunning required tests. A reviewer PASS cannot override a failed required command.
Review findings can request the existing bounded correction cycle, which runs new
checks on the new head. Verification is never inferred from worker claims.

Raw verification records are excluded from automatic public GitHub receipts: argv and
output can contain private paths. Publish a manually sanitized receipt with paths and
private output removed. Main-refresh reviews have separate state; their actual test
records also appear in the original job receipt after successful refresh, alongside
the earlier head records. Readiness still requires the fresh cross-slot review and
current-main/admission checks. No reviewer permission flags change for this feature.

### Recovery of blocked pool reviews

Preserve the old blocked job, immutable assignment, receipts and worker commit. After
an owner merges and releases this fix, export that new tagged tool separately and
record its release SHA; never patch the pinned old export or use the source worktree
as the tool. In a new private pool/job state, explicitly enqueue a **review-only**
assignment (`--kind review --base <ORIGINAL_BASE_SHA> --head <PRESERVED_WORKER_SHA>`)
against the clean preserved worktree. Configure the pool's base to that original base
for this initial exact-range review and retain the recorded builder slot via
`force_slot`; lead-and-team assigns its independent reviewer to the other slot.
Do not reset the old job to queued, remove its blocked receipt, or replay its worker.
The new receipt must show zero worker phases/commits, required-test evidence at the
preserved head and the independent verdict. After that review passes, advance the
configured local base to current main and use normal main-refresh/review before
integration. If the pool cannot honor these constraints, stop and report the limitation.

## Opt-in standalone PR delivery

A lifecycle-backed standalone runner can publish a reviewed story without a
prompt to the primary agent. Existing configurations remain local-only. In a
**private runner config**, opt in with:

```json
{
  "integration": {
    "enabled": true,
    "declared_tier": "standard",
    "public_evidence": "## Security review\nSecrets: no private values published.\nExternal access/cost: owner-approved repository writes.\nData/provenance: immutable approved story and sanitized runner records.\n"
  }
}
```

Smoke results in owner-merge notices are optional. Set `integration.smoke_reporting`
to `true` only for repositories using the smoke harness. It defaults to `false`: no
smoke line is added and no status token is minted. When enabled, notices show
passed, failed or pending results on the reviewed head; the App installation needs
Commit statuses permission. Harness and watcher exception details appear only on
local standard error; public statuses and status comments retain fixed text.

Use the separately exported trusted release as the tool, outside the worker's
writable checkout. Keep the existing `lifecycle_config`, event-bound assignment,
runner commit identity and runner-owned `verification.commands`. Required tests
and a fresh independent PASS must cover the exact runner-made head. Review-only
jobs and pool execution cannot publish through this feature. No service or
credentials are installed. The lifecycle runner identity is verified before
writes; its configured dedicated token/App is used for both HTTPS push and API
calls. There is no owner-token or ambient `gh` fallback. The App needs repository
contents and pull-request write access in addition to its existing issue access;
provisioning that access is an owner decision outside this feature.

The runner pushes only a reviewed SHA in a fast-forward update through an independent
Git copy with no origin, user credential helpers or source hooks. It opens a PR
with the approved criteria verbatim (including continuation lines), a criterion
evidence table, tested SHA, reported test counts and sanitized receipt. Raw test
argv/output, private paths and agent prose are excluded. `public_evidence` is
operator-reviewed public text: supply portable test command/results and the
security, domain and scope evidence your trusted gate requires. Do not put private
paths or secrets in it. For domain-critical changes include the configured domain
evidence labels. For control-critical changes the runner includes an evidence
matrix and pending Checker section. It records the fresh review separately as a
`Checker: PASS` GitHub review with `commit_id`, reviewer session and receipt link.
When the gate sets `requirement_ids`, add a `## Requirement IDs` heading (or
`### Requirement IDs` in the issue form) at the same level as Acceptance criteria.
Write one line per criterion, for example `- AC-1: REQ-12, REQ-15`. Use explicit
IDs allowed by the gate. IDs cannot contain whitespace, backticks or a pipe. For
control-critical delivery, the runner lists these IDs in the PR and adds a
Requirement IDs column to the evidence matrix.

On a work job's first start, the runner checks the mapping against the gate rules
at the review base when it can read and load them. It stops with
`requirement_ids_invalid` for a bad mapping or an explicit control-critical
request with no mapping. A Review tier example inside a code fence is ignored
for this first-start check. Before pushing a control-critical delivery, it checks
the mapping again against the target's rules. An invalid mapping stops with
`requirement_ids_invalid`. A missing mapping stops with `requirement_ids_missing`.
Lower-tier delivery uses its existing evidence format. Fix the approved story
and re-approve after either requirement-ID stop.

For every delivery tier, keep Acceptance criteria headings outside code fences.
Within Acceptance criteria, close every fence and move any fenced lines that look
like a section-ending heading, `---` or an AC entry to another section. The
runner stops with `story_criteria_unreadable` for these cases or for missing or
repeated AC lines. It checks at a work job's first start when delivery is enabled
or the gate at the review base sets `requirement_ids`, and again before pushing.
With delivery off and `requirement_ids` set, a work job without `- AC-N:` lines
stops at first start. Move the sample or fix the AC lines, then re-approve.
Missing, repeated or unsafe operator sections stop with `pr_evidence_incomplete`
before the push.
The runner does not infer domain evidence or scope acknowledgements from a PASS.

Before publication, the runner reads the current target branch head and that
head's `.github/review-gate.json`, then uses the gate's own classification for
`git diff --no-renames --name-only -z <review_base-or-base_commit> <reviewed head>`.
The chosen tier is the highest of that minimum, the configured `declared_tier`
floor, and the first nonblank line under the approved story's `## Review tier`
or `### Review tier` heading (case-insensitive). The story line must be one of
`light`, `standard`, `domain-critical`, or `control-critical`; an invalid value
is ignored and noted without echoing it in the PR's Review tier section.
If a delivery saved its draft and has yet to push, it re-reads the target rules
and recomputes the draft. Its tier can change before that first push. After the
push, it uses the persisted draft. Older deliveries without a saved draft keep
their configured tier.
Unavailable, invalid or unsupported target rules stop as `publication_failed`.

The gate's `validate` and the public-content scanner check a placeholder-receipt
body before push, and the final body before PR creation. Gate diagnostics stay
on local standard error; public stop notices use fixed text only. Operator
`public_evidence` is appended unchanged and should contain:

| Chosen tier / changed paths | Operator-provided sections |
| --- | --- |
| Light | None required by the default gate |
| Standard | `Security review` |
| Domain-critical | `Security review` and the configured domain-evidence section with every configured label exactly once |
| Control-critical | `Security review` with all three labelled lines, and `Risk and scope` with every required SCOPE checkbox checked |
| Any tier that also changes domain-critical paths | The configured domain-evidence section in addition to the tier's sections |

Check this fixed text once against every tier the project's paths can require.
The runner supplies its own criteria, test evidence and control evidence matrix
with a pending Checker. It never invents security, risk or domain evidence from
agent output. Re-approving after either new evidence/requirement-ID stop rebuilds
from saved work and obtains a fresh review. `declared_tier` stays required and
`public_evidence` stays optional; there is no new configuration or startup check.

The default required Actions build workflow is `.github/workflows/ci.yml`; set
`integration.checks_workflow` for a different installed path. The required build
check name defaults to `checks`; set `integration.checks_name` (for example,
`"offline"`) to match your workflow's job name. Its workflow, head and PR bindings
are still required. The trusted gate
workflow remains the lifecycle's `trusted_gate_workflow`. The category is derived
from the immutable PR base's gate rules and complete revision-bound file evidence,
and must be supported by a successful trusted `review-gate` run. A declared higher
category is honored. Matching check names from other Apps/workflows do not count.
The runner records the Checker on the reviewed SHA and polls pending checks on
subsequent lifecycle service ticks, without replaying worker/reviewer sessions.
PR-open and merged issue states remain owned by the existing trusted workflow;
delivery polling never impersonates that workflow identity.

Light and standard PRs can enable merge-commit auto-merge once all evidence passes.
Domain-critical PRs additionally wait for a second provider **only when configured**:

```json
{
  "reviewer_provider": "provider-a",
  "second_reviewer": {"actor": "independent-checker", "provider": "provider-b"}
}
```

These keys go inside `integration`. The second reviewer must be distinct from the
runner and owner, and submit a GitHub review on the same commit beginning
`Second review: PASS` with a `Provider: provider-b` line. Configuring a second
reviewer does not launch one. Contradictory reviews, unknown evidence, a new head
or edited PR body prevent merging. Later polls recheck enabled auto-merge and
cancel it when evidence changes or becomes unavailable. An uncertain cancellation
requires owner inspection and is not replayed. Control-critical work, changes to
changelogs/release-note paths, and assignments marked `integration.release: true`
are assigned to the owner. Add custom release-note patterns through
`integration.release_paths`; built-in release patterns cannot be removed. Mark
release assignments explicitly when their notes use other names. This transport has no tag
or release-publication operation. If GitHub specifically rejects auto-merge for
"clean status", the runner repeats the complete evidence check, directly merges
with `sha` and `merge_method: merge`, then records the head and reviews relied on.
Before enabling auto-merge the runner reads the repository's `allow_auto_merge`.
If it is false, or GitHub explicitly rejects auto-merge as not allowed for the
repository, delivery stops at `needs-owner` with `owner_merge_required`. It posts
one "needs your merge" notice with the PR link and does not retry or directly
merge. The owner's later merge is recorded as `merged`, as for control-critical
work. Other auto-merge errors retain their existing retry/reconciliation behavior.
Branch protection remains necessary
because GitHub offers no atomic snapshot lock across these API calls.

Delivery intents and results live in private job `integration` state. Every write
intent is saved before transport; interrupted/ambiguous writes are never replayed.
Ordinary service ticks resume only confirmed stages or read pending checks. The
service and runner locks serialize concurrent polls. A failed push, API write or
unconfirmed publication sets `blocked`. A higher required category, changed
head or body, or contradictory evidence sets `needs-owner`.
A fixed plain-language reason is posted on the issue and preserved in the
sanitized receipt/stand-up; owner assignment is attempted even if that comment
cannot be delivered. No response payload or exception text is published.

The runner reads the required test check even on owner-only work. A passing
test on owner-only work goes to the owner without waiting for automatic merge
conditions such as a second reviewer. If the configured test check completes with
`failure` on the runner's current PR head and a correction round remains, the
runner saves one correction for that PR. The story stays at `pr-open` while the
builder works within the approved scope. The builder gets the check name, link,
and up to 4,096 characters of available check output as private, untrusted data.
The runner uses the normal local tests and independent review, then refreshes
the evidence and pushes the corrected commit to the same PR with a lease on the
previous head. GitHub can show the old head briefly after a push, so the runner
reads the PR again for up to 10 seconds and never pushes twice. It rechecks the PR immediately before replacing the
description. GitHub cannot condition that edit on the last read, so a concurrent
edit can still be overwritten. Only fresh passing checks allow the runner to
publish the corrected head's lifecycle review. That record must sync before
merge or a successful handoff. A second failure, exhausted correction budget,
gate failure, cancellation or timeout goes to `needs-owner` with the check name
and link. If the workflow ended without the configured check, the notice links
to the run when GitHub exposes a matching workflow, PR and head.

For recovery, preserve the immutable assignment, exact commits and delivery
intents. Inspect the branch, receipt comment, PR and recorded review before any
owner-authorized retry in new state. Do not clear an intent, reset the old job or
silently adopt another PR/head. The saved correction stays used across
restarts. An interrupted builder or unconfirmed write requires reconciliation.
Run `python -m pytest -q tests/test_runner_integration.py` to exercise PR creation,
head binding, category, failure, recovery and concurrency with synthetic GitHub
responses.

### Continuation delivery

The lifecycle service requires an explicit `integration` choice in the main runner
template: a complete enabled block, or `{"enabled": false}`. Incomplete settings
stop before dispatch. The Primary template supplies its agent configuration;
delivery settings come from the main runner template.

A passing review with delivery off saves the reviewed work at `needs-owner`
with `delivery_disabled`. Configure delivery and re-approve the story. The service
reuses the recorded review and checks only when scope, fetched target and trusted
gate still match. Otherwise it records the fallback reason and builds and reviews
the continuation. Existing publication and merge controls remain in force.


## System retries

Private runner config accepts `auth_exit_codes` and `quota_exit_codes`, both defaulting
to `[]`. Each must be a list of integers from 3 through 255, with no value in both
lists. Codes 1 and 2 remain generic failures. A listed exit publishes
`agent_sign_in_failed` or `agent_usage_limit`; other non-zero exits remain
`execution_failed`. The runner never parses or publishes stdout or stderr.
The completed sign-in probes for the tested CLIs both returned generic code 1,
and no distinct quota code was documented. Keep their real lists empty. Operators
may choose a local adapter with a dedicated documented exit code.

Only a durably claimed service job retries, using the private lifecycle
`system_retry_minutes` schedule. Standalone and pool runs stop immediately.
Pool slots retain their own quota-code validation and cooldown; runner auth codes
are not inherited by slots. An agent's own `rate_limited` report remains a pool
report, rather than an exit-code usage-limit stop.

A retry uses the same job, worktree, round and role, with a fresh output folder.
It spends neither a correction round nor a continuation. A worker starts with
whatever the failed attempt left uncommitted in that worktree, including incomplete
changes; no rollback or clean reconstruction is promised. A reviewer reuses the
existing exact-head required-test run, without rerunning checks or merging the
target branch again. Phase admission still runs before every retry. A phase with
its own result, a commit refusal, or a worker-reported unavailable prerequisite
does not retry.

Waiting saves a durable `retry` entry before publication and emits no lifecycle
record or receipt. Restarting preserves a waiting attempt. Starting its phase
atomically clears the wait and saves a running status; a restart from that point
stops as `interrupted` and never replays it. At exhaustion the latest code stops at
`needs-owner`, preserving continuation work through the normal stop path.
