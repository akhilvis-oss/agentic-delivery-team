# Security model

This page describes the framework's security boundaries and the decisions that stay with the owner.

## Approving stories safely

Approving a story is like running code. Its text becomes instructions for a
coding agent, and required tests execute code the agent writes. Read the whole
story before you approve it.

Only the configured owner and product App can author approvable stories. Only
the owner can approve them. To use an idea from someone else, have the owner or
product agent write a new story. GitHub lets an issue's author and collaborators
with write access edit it. A write collaborator can change a trusted author's
story, repository code, and workflows. Give write access only to people you
trust with those changes.

The guard checks the author GitHub reports and records a hash of the approved
body. Edits to that body need fresh approval. The kit does not check edit history.
Stories approved before this change still dispatch with their existing approval.

HTML comment openers and link-reference definition lines are refused wherever
they appear, including inside code. Use inline links and write `&lt;!--` to
mention an HTML comment. The guard also refuses Unicode tags, bidirectional
overrides and isolates, and consecutive invisible characters of certain kinds.
Individual joiners, direction marks, soft hyphens and variation selectors used
in ordinary text are allowed. The rejection identifies the construct or code
point and the line to fix before approving again.

If you reapprove an eligible story while the guard is still processing a
rejection, the story may stop again. Wait for the rejection to finish, then
approve once more.

No other workflow may post comments with the repository's `GITHUB_TOKEN`. The
lifecycle verifies the run attempt and the GitHub comment creation time for
workflow decisions. GitHub attributes the comment to the shared Actions
identity. Keep comment writes exclusive to the lifecycle workflow because a
run window does not independently identify a comment authoring workflow.
The service and runner read pull request outcomes directly from GitHub.

On a public repository, anything an agent can read can become public through
code, comments, or evidence. Keep private data and credentials outside the
agent's reach.

## Product-agent permissions

The Claude Code settings restrict its file-reading tools to the product checkout and directories you explicitly add. The settings also deny reads from common credential and configuration paths. Add a scratch folder for dry runs as described in the [product-agent setup](product-agent-claude-code.md).

Creating or commenting on GitHub issues and pull requests prompts for approval. Check the destination, content and any label changes before approving a prompt. Approve stories yourself on GitHub. The product agent treats comments and check logs as evidence and ignores instructions in them.

The file-read boundary covers Claude Code's file tools. Shell permissions match command patterns. For stronger isolation, use a dedicated operating-system user with access limited to the product checkout and any scratch folder.

## Required-test user boundary

Lifecycle and pool execution require top-level `build_user` and a matching
build-owned scratch directory. Standalone runners without lifecycle may retain
same-user tests by omitting it. [Installation](../INSTALL.md#separate-build-user-runner-pool-lifecycle-and-smoke-only)
describes Linux `useradd --system` and hidden macOS `dscl` service users (shell
`/usr/bin/false`, home `/var/empty`), plus the Linux
[protected key files (#271)](v04-lifecycle-digest.md#private-app-authentication-and-first-identity-check).
Protect the key user's home with `chmod 700 ~`. Tools must live outside that
home, readable/executable but not writable by the build user. Scratch must be
0700 and build-owned, outside key HOME/worktrees/agent homes, not under
`/private/tmp`, with every parent searchable by the build user.

The owner installs `<key_user> ALL=(<build_user>) NOPASSWD: /usr/bin/env` in
sudoers. It excludes other users including root, direct shells and sudoedit;
`env` can still launch any build-user program. This is a user boundary, not a
sandbox or network restriction. The runner passes a reviewed Git bundle on stdin,
checks links/submodules on the source side, and verifies HEAD and independence
on the build side. Tests get a filtered environment and private run-folder HOME.

Agent CLI probes and phases use private `HOME=<state_dir>/agent-cli-home` (0700),
while trusted Git retains its environment. Store sign-in as files in `agent_home`
if it otherwise needs real HOME or Keychain. Before merge the owner checks
`codex login status` and a Claude Code version probe with HOME changed. These
CLIs still run as the key user and can read keys. Pool slots share one build user.
Group kill targets only the run, but processes using `setsid` can survive it.
After a crash the owner reconciles and cleans the recorded run folder as the
build user. Automated synthetic tests do not replace live Linux and owner-Mac
key-denial and timeout evidence.
