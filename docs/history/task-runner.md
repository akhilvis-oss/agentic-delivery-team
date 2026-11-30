# Task runner build history

## Official interface findings (issue #18, AC-1)

On 7 November 2026, the installed CLI reported `codex-cli 0.164.0-alpha.11.1`. Before code changes, the [official non-interactive guide](https://learn.chatgpt.com/docs/non-interactive-mode) and [CLI reference](https://learn.chatgpt.com/docs/cli/reference) were checked alongside `codex exec --help`, `codex exec resume --help` and `codex exec fork --help`. The public documentation describes JSONL stdout from `--json` (including thread/turn events), stdin prompts, the working directory/model options, `--output-last-message`, `--output-schema` and resume commands. It mentions persisted rollout files and `--ephemeral`, but no supported persisted-file schema or reliable busy-marker contract was found for `session_meta`, `task_started`, `task_complete` or timestamps. A full numeric exit-code taxonomy was not established; this runner only uses the generic zero/nonzero contract, which an agent must meet. No particular error code is interpreted.

Implementation paused at that gap. The [owner's approved scope decision](https://github.com/akhilvis-oss/agentic-delivery-team/issues/18#issuecomment-6702641296) defers resume/fork AC-3 to [#20](https://github.com/akhilvis-oss/agentic-delivery-team/issues/20). **The runner never opens or enumerates agent session files**, and never reads legacy `worker_thread.json`. Only its own lock, process ownership/wait and crash records coordinate work. Codex JSON completion events are optional output, not required signals under amended AC-4. The shipped example therefore does not request `--json`.

## Runner-owned commits: confirmed cause (issue #16, AC-1)

Before implementation on 6 November 2026, `codex --version` reported
`codex-cli 0.164.0-alpha.11.1`. `codex exec --help` describes `--approve-for-me`
as automatic approval review using the workspace-write sandbox; it lists
`--sandbox` modes and separate additional-directory and bypass options.
The [official protected-path documentation](https://learn.chatgpt.com/docs/agent-approvals-security#protected-paths-in-writable-roots)
explains that `.git` (including a resolved worktree pointer) stays read-only under
writable roots. [Sandbox documentation](https://learn.chatgpt.com/docs/sandboxing#approve-for-me)
confirms that automatic approval review retains that filesystem boundary.
The [CLI reference](https://learn.chatgpt.com/docs/cli/reference) documents the
matching flags. No sandbox widening is needed or authorized for this fix.

This confirms the documented cause of the reported `.git/index.lock` blocker:
workspace file edits do not grant Git-administrative writes. The earlier trial's
worker did not issue a recorded Git commit command, so it does not independently
prove a failed system call. Nor do these sources establish the permissions of any
reference project's resumed thread. The verified policy matches the owner's
option-B decision: the agent leaves files uncommitted, and only the trusted runner
validates and commits them. The sandbox boundary and example CLI version acceptance remain unchanged by the subsequent #18 configuration migration.

## Post-merge live acceptance (issue #18, AC-8; issue #16, AC-9)

The draft's pre-merge evidence uses fake agents and temporary repositories. AC-8 (also completing #16 AC-9) remains explicitly **NOT RUN until the owner merges #18**. Then use the runner from that merged `main`, fill a local config/profile and identity, and run the same single greeting-file/focused-test assignment in a fresh disposable local repository. Use private state/agent home outside it, GitHub receipts off, no launchd, no other projects/services, and unchanged CLI sandbox flags. The required outcome is `ready_for_integration`, a logged `committed_by: runner` commit and a reviewer verdict. Capture job JSON, receipt and commit evidence, then delete repository, state, agent home/auth copy and control files. Do not substitute a branch-only or mocked run for this acceptance criterion. No release tag is authorized by this test.

## Post-merge lifecycle trial (issue #23, AC-5)

After the owner merges #23, run the trusted runner from that merged `main` in a new disposable local repository. Use a minimal profile and task whose text contains **no commit instructions or even commit wording**; only the built-in notes should explain the handoff. Enqueue one small function with one focused standard-library test. Require `ready_for_integration`, a recorded runner-made commit and a passing fresh review. Keep private state and agent home outside the worktree, GitHub receipts off, no launchd, and no other projects/services. Capture the task/profile, generated phase prompts, job JSON, queued/final receipts, commit metadata and reviewer verdict as evidence. Then delete the throwaway repo, state, agent home/auth copy and control files. This live trial is NOT RUN until the owner merges; synthetic prompt tests do not replace it.
