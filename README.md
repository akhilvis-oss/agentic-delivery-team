# agentic-delivery-team

An open-source kit for people who want AI coding agents to build software on GitHub
while they decide what to build, approve the work and control what ships. It adds
a review gate, optional automated task delivery and a record of who did what.

**Status:** early, maintained by one person. The kit runs on macOS and Linux,
including WSL2, with full lifecycle support on both platforms. The review gate
installs in about 30 minutes. The full lifecycle is **early access**: setup takes
about 2 hours today. Cutting it to under an hour is planned for v0.8.

## Before you start

Have a GitHub repository, a POSIX shell, Python 3.11 or later, Git and the GitHub
CLI (`gh`). A public repository can use GitHub Actions for free. Private
repositories use Actions minutes and need a plan that supports required checks
if you want GitHub to block failing merges. The full setup also uses a coding
agent CLI and GitHub Apps. Budget for the agent's subscription or usage charges
and, if you enable a model for the stand-up, its model usage.

1. **Review gate only.** Install the gate and choose the rules for your project.
   This takes about 30 minutes and needs no GitHub Apps, coding agent CLI or
   background service.
2. **Full lifecycle and runner.** Configure the local runner, GitHub Apps and
   lifecycle service to turn approved issues into reviewed PRs. Enable the
   stand-up and agent pool as needed.

[Install the latest release](https://github.com/akhilvis-oss/agentic-delivery-team/releases/latest)
with the [install runbook](INSTALL.md). If you already use the kit, follow the
[upgrade runbook](UPGRADE.md). Both use the release manifest and a read-only checker. The
[quickstart](docs/quickstart.md) explains the gate setup.

## Support and security

Use the [issue forms](https://github.com/akhilvis-oss/agentic-delivery-team/issues/new/choose)
for bug reports and questions. Support is best effort, with no response-time promise.
Only the latest release is supported. Install it, or upgrade to it, before reporting a problem.

See [SECURITY.md](SECURITY.md) to report a vulnerability privately and the
[security model](docs/security-model.md) before allowing agents to run tests and
deliver changes.

## How it works

You work the way a product owner works with a team:

1. **You shape the product** with any AI assistant (the *product agent*): vision, a roadmap split into sections and milestones, and stories with acceptance criteria and test scenarios. Everything agreed is written to the repository, so no decision lives only in chat memory.
2. **You approve a story.** Nothing starts before that.
3. **A coding agent builds it.** It records reasonable assumptions and keeps going, and asks you only when a choice conflicts with what you approved, touches a must-ask area (money, personal data, credentials and so on) or would be costly to undo.
4. **A separate agent reviews it**, fresh, read-only, against your criteria. Serious findings go back for rework; at most two rounds, then it escalates.
5. **A pull request opens with its evidence.** A review gate decides how much evidence it needs from the files it changes. Low-risk changes merge on passing checks; high-risk ones wait for you.
6. **You read a short stand-up** listing only what needs you, each item linked to the issue or PR to act on.

GitHub is the record throughout: issues, labels, pull requests and reviews hold the history, so work survives a lost chat or a restarted agent.

## What's in the kit

| Piece | What it does | Since | Docs |
| --- | --- | --- | --- |
| **Starter kit** | Agent rules (`AGENTS.md`), product agent rules, product docs and a story template to copy into your project | v0.4.0 | [`starter-kit/`](starter-kit/) |
| **Review gate** | Four review categories (light, standard, domain-critical, control-critical) derived from changed files and enforced in CI | v0.2.0 | [Review categories](docs/review-categories.md) |
| **Task runner** | Delegates one approved task to a coding agent, gets an independent review, and makes the commit itself after checking the changed paths | v0.3.0 | [Task runner](docs/task-runner.md) |
| **Task lifecycle and stand-up** | One status label per issue, guarded transitions, owner-only approval, bot identities, and a factual stand-up digest | v0.4.0 | [Lifecycle and digest](docs/v04-lifecycle-digest.md) |
| **Agent pool** | Several agent slots build approved stories in parallel and review each other's work, within owner-set budgets | v0.5.0 | [Agent pool](docs/agent-pool.md) |
| **Private-content check** | Catches personal paths and private names before they reach a public repository | v0.2.0 | [`scripts/`](scripts/check_private_content.py) |

The kit runs coding agents as commands. The task runner is tested with Codex.

## Proven on a real project

The kit was built by using it. Its first outside proof was a real story in a private stock-research app: a discovery screen that silently cut results at 20 was changed to show match counts, the limit and a clear-search control.

- The story was approved by the owner on its issue before any agent started.
- The first two runs **stopped safely**: one on a mis-quoted test command, one on a too-strict stop rule. Nothing was committed, and both receipts were kept.
- The third run completed in one round. The runner made the commit, a fresh read-only reviewer checked it against the acceptance criteria and found nothing, and 56 tests passed.

A separate [lifecycle trial](https://github.com/akhilvis-oss/agentic-delivery-team/issues/38#issuecomment-6745339854) confirmed that the guard reverses a bot's attempt to approve its own work.

## One version, feature switches

A project uses one kit version for everything and turns features on as it needs them: the review gate and product files first, then the runner and pool, then the lifecycle and stand-up. One small file in your repository records the version and the switches. See [versions and feature switches](docs/versions-and-features.md).

## Limits

Read these before relying on the kit:

- **The gate checks structure, not truth.** It confirms a PR carries the evidence its category needs; it can't prove the evidence is true or that a review was independent.
- **Coding agents may push through your GitHub account.** GitHub sees their pushes as yours, so the merge policy depends on agents following it. The lifecycle and stand-up already use separate bot identities.
- **Required tests run builder-written code.** In lifecycle and pool setups they run as a separate build user; keeping your keys and the source tree out of their reach relies on the documented file permissions. It's not a sandbox: tests keep network access and anything the build user can read, and detached processes can outlive a timeout. Agent CLIs still run as your user and can read your keys. Standalone runners without a lifecycle may run tests as your own user. See the [security model](docs/security-model.md#required-test-user-boundary).
- **Your coding agent's version is pinned per install.** The runner checks the agent CLI's exact version before every session and stops if it changes. The examples carry a version-pattern placeholder. At install, set `version_pattern` to a regex that matches your own `codex --version` output exactly, for example `^codex-cli 0\.172\.0$` with the dots escaped, and run the documented compatibility check. After you upgrade the CLI, re-pin it and run one throwaway job, then inspect its review, commit, job record and receipt before resuming real work (see [CLI upgrades](docs/task-runner.md#migration-and-cli-upgrades)).
- **macOS and Linux, including WSL2.** App tokens use the macOS Keychain or a protected Linux key file. See [App authentication setup](docs/v04-lifecycle-digest.md#private-app-authentication-and-first-identity-check).
- **Public repositories need one setting from 2 December 2026.** GitHub will block `pull_request_target` workflows by default. Allow it with an Actions policy that targets only the gate and lifecycle workflows; both run trusted code from your default branch and never run pull-request code. See the [quickstart](docs/quickstart.md).
- **Private repositories on GitHub Free can't block merges.** Required checks need a public repository or a paid plan; there the gate warns but can't stop a merge.
- **Experimental.** Version 0 may change behaviour between releases. The task runner is tested with Codex; other agents need a configuration entry and a test run.
- **Parallel stories are opt-in.** The [lifecycle queue](docs/v04-lifecycle-digest.md#approved-story-queue) can build stories with separate file lists together. The optional agent pool has its own limits. Pool budgets rely on usage the agents report, so treat them as advisory. The fixed reservation per phase is the real safeguard.
- **You remain responsible.** The kit reduces the review burden; it doesn't remove the need for the owner's judgement on what ships.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md).
The [roadmap](ROADMAP.md) shows what's planned. Changes are listed in
[CHANGELOG.md](CHANGELOG.md).

This repository uses its own gate on its own pull requests: [`.github/review-gate.json`](.github/review-gate.json) is both its config and a worked example. Local checks:

```sh
python -m pip install -r requirements-dev.txt
python scripts/check_private_content.py
python -m ruff check .
python -m pytest -q -p no:cacheprovider -n auto
```

The serial command, `python -m pytest -q -p no:cacheprovider` (without `-n auto`), still works.

## Licence

You may use the kit privately or commercially and change any file.

- Copied framework files stay under [MIT](LICENSE). Keep the installed
  `LICENSE.agentic-delivery-team` notice with the framework files.
- You own your filled-in templates, including `AGENTS.md`, product docs, the PR
  template and the `.github` config files. The kit grants you
  [MIT No Attribution (MIT-0)](LICENSE-templates) for exactly the `adopter`
  and `settings` entries in [the manifest](release-files.json), with no
  licensing notice to keep. The kit's starter story form is a framework file
  and stays under MIT.
- Your own licence covers your project's code.

The install checker reports edited framework files. Upgrades stop and ask before
overwriting them.
