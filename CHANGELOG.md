# Changelog

All notable changes, newest first. Versions follow semantic versioning; while the major version is 0, any release may change behaviour. See each [release](https://github.com/akhilvis-oss/agentic-delivery-team/releases) for details.

## Unreleased (v0.9.0)
- **Several repositories from one service (#326)** — [Run a supervisor by hand](docs/v04-lifecycle-digest.md#serving-several-repositories) with a private list, independent workers and a shared build limit.

## Unreleased (v0.8.0)
- **Release files across rounds (#248):** release-file detection covers every round of a story, so a continuation can't skip the owner-only merge.
- **Clearer setup errors (#322):** App creation shows its real cause and recovery steps, and certificate, network and rate-limit failures are reported separately.
- **Lifecycle units (#320):** one owner-run command renders, verifies, installs and starts the service and watchdog on macOS and Linux.
- **Lifecycle setup (#318):** preview configuration status or run the owner setup command to fill private settings and the local policy and create missing Apps.
- **GitHub App setup (#316):** create each lifecycle App with an owner-run command that selects its permissions and stores its key in Keychain on macOS or a protected file on Linux.
- **Build-user setup (#314):** one owner-run command checks and sets up the separate test user, scoped sudoers rule and private scratch directory on macOS and Linux. Preview with `--dry-run`.
- **Private setup Doctor (#312):** check lifecycle and runner configs, GitHub App permissions and identities, the agent CLI and build user, service health, and the latest smoke status from one command.
- **Dry-run baseline check (#310):** before a work job builds, changed cited files or an unavailable dry-run commit trigger one read-only readiness session. It uses the existing session when readiness is already on.
- **Split lifecycle config (#285):** put `digest_config` in the private config. The public policy still accepts it for compatibility, and the private value wins if both files set it. Older installs refuse the private setting. Moving an existing public value is optional. Once every command that reads the private lifecycle config runs v0.8.0 or later (the service, watchdog, agent pool or runner, and any scheduled `digest.standup`), the launcher's first install is also v0.8.0 or later, and no upgrade is pending, the owner can move the value to the private config and restart the service.
- **Runner requirement IDs (#295):** map each criterion to allowed IDs in the approved story. The runner validates the mapping and includes it in control-critical PRs. Projects that require IDs can keep them enabled; the `requirement_ids: null` workaround is no longer needed.
- **Agent version pins (#298):** the examples use a version-pattern placeholder. An unfilled placeholder stops the first story with `prerequisite_failed` before the agent runs.
- **Unreadable criteria (#300):** a work job stops with `story_criteria_unreadable` when its approved criteria cannot be read reliably.
- **Test tooling (#304):** upgraded pytest to 9.2.0, which includes the fix for CVE-2025-71176.

## v0.7.0 (2026-12-01): Ready for outside adopters
- **A first install that works for strangers (#266, #275):**
  - `INSTALL.md` opens with two paths: the review gate only (about 30 minutes, macOS, Linux or WSL2), or the full lifecycle;
  - a project's own `AGENTS.md`, PR template and other files are kept, with only missing kit sections added;
  - a missing `origin/HEAD` is restored;
  - the shipped ruleset requires only `review-gate`;
  - the full-lifecycle walkthrough covers creating and installing each App, one App permissions table checked against the code, storing keys, and the identity check.
- **The install checker fails only on real problems (#267, #286):**
  - it reads the gate workflow from `trusted_gate_workflow`;
  - only placeholders from the same template count, never HTML comments or documented notation;
  - each fault has its own message, and a summary line ends every run;
  - `--ref` checks a branch before merging;
  - it's run with `python3 -I -B` and writes nothing.
- **Nothing hidden in stories, and only trusted authors (#263):** approval refuses stories written by anyone but the owner or the product App, and stories containing HTML comments, link-reference lines, tag or bidi-control characters, or runs of invisible characters. Emoji and Indic, Persian, Arabic and Hebrew text are allowed.
- **Tighter product-agent permissions (#264):**
  - issue and PR writes prompt for your approval;
  - file tools read the checkout and any directories you explicitly add, with standard credential paths in your home folder denied;
  - shell rules allow only listed command patterns, and block `-R`/`--repo` targets and known git escapes;
  - issue and comment text is treated as untrusted data.

  For stronger isolation, run it as a dedicated OS user ([security model](docs/security-model.md#product-agent-permissions)).
- **Required tests run as a separate build user (#274):**
  - lifecycle and pool configs require `build_user` and a build-owned `0700` scratch folder;
  - keeping the agents' keys and the source tree out of the tests' reach relies on the documented file permissions;
  - a timeout kills the test process group, but processes that detach can survive;
  - agent CLIs get a private HOME.

  It's a user boundary, not a sandbox ([security model](docs/security-model.md#required-test-user-boundary)).

  Standalone runners without a lifecycle can keep same-user tests.
- **Linux, including WSL2 (#271, #272):**
  - App keys from a protected key file, with strict ownership, mode, ACL, ancestor and WSL-drive checks, and a fixed `openssl`;
  - systemd user units for the service, the watchdog, upgrades and smoke.
- **The lifecycle reads pull requests with the Product App (#290).** The service's PR reads no longer fail with HTTP 403 on the Issues-only runner token. A refused read is recorded as `PermissionRefused`.
- **New workflow decisions must be bound to their Actions attempt (#265).** Older records on stories already past approval are accepted under a cutoff.
- **Owner review for runner and digest code (#269):** `runner/*` and `digest/*` are control-critical in this repository.
- **Upgrades create files a release carries for the first time (#270),** such as `LICENSE.agentic-delivery-team`.
- **README, licence and support for outside adopters (#268):**
  - what the kit is, its status, the two install paths and its limits;
  - MIT for the framework, MIT-0 for the templates you fill in;
  - issue forms, a Code of Conduct, and "only the latest release is supported".
- **Adopter migrations from v0.6.0** (your agent applies these through `UPGRADE.md`):
  - **First upgrade is manual:** set up the build user, then migrate runner, pool and smoke settings together. The installed older smoke harness can't test a candidate that requires them (#274).
  - **Upgrade the lifecycle guard and service together.** Re-approve any story approved between the two upgrades (#265).
  - **Gate rules:** add `lifecycle/*` to the control-critical patterns in your `.github/review-gate.json` (#269).
  - **Public policy:** remove `/system_retry_minutes` from `.github/task-lifecycle.json`. It's a private setting, and the v0.6.0 notes put it there by mistake (#284).
  - **Gate workflow:** `trusted_gate_workflow` now defaults to `.github/workflows/review-gate.yml`. If you rely on the default with another file name, set the key (#266).
  - **Troubleshooting doc:** it's now installed as `docs/agentic-delivery-troubleshooting.md` (#266).
  - **`AGENTS.md`** is validated whenever the review gate is on (#266).

## v0.6.0 (2026-11-27): Approve and walk away, installed by your own agent
- **Install and upgrade by your own coding agent:**
  - `INSTALL.md` and `UPGRADE.md` at each release tag;
  - `release-files.json`, listing every carried file;
  - a read-only checker, `scripts/verify_install.py`;
  - a release hashes asset.

  A switched-off lifecycle feature sleeps, and a missing kit file keeps the guard on (#246).
- **The review tier comes from the gate's rules.** The runner chooses each PR's tier from the target's `.github/review-gate.json` and runs the gate's own check before pushing.
  - **New "Needs a fix" stops:** `pr_evidence_incomplete` and `requirement_ids_unsupported`.
  - **The example rules** default `requirement_ids` to `null` (#245).
- **Approve and walk away:**
  - one finished-story admission check (#177);
  - a priority and dependency queue (#205);
  - one continuation path, with no pasted commit IDs (#203);
  - owner withdrawal with `status:draft` (#212);
  - owner finish with `status:merged` (#184);
  - same-job retries after sign-in and usage-limit failures (#211);
  - an opt-in readiness check (#187);
  - a no-change correction round goes back to review (#252);
  - the continuation limit counts only re-approvals without new information (#257).
- **Stops:** every stop has one notice, prefixed with its kind (#182, #202). Prerequisite stops name their fixed cause, and agent CLIs should be installed pinned (#253).
- **The service:**
  - per-story error isolation, and reused App tokens (#204);
  - idle polls within a request budget (#176);
  - records validated from trusted data (#175);
  - one status-label writer (#221);
  - status-name aliases and a rules version check (#222);
  - following framework `main` after a passing smoke test, with a deadline for confirming a pending upgrade (#152, #169, #171);
  - a bounded retry when macOS refuses to signal an exited process group (#197);
  - the watchdog waits once after a wake (#251).
- **Smoke test and CI:**
  - smoke approval and guard-wait fixes (#160, #162, #170, #228), and Claude Code in smoke configuration (#172);
  - macOS CI checks (#173), with a 30-minute limit (#242);
  - tests run in parallel (#244);
  - CI ignores PR description edits (#217).
- **Process:**
  - the product agent dry-runs every story (#164);
  - Impact budgets in stories, dry runs and PRs (#237);
  - quoted Owner decisions (#178);
  - closed PR gates recorded as not checked (#179).
- **Breaking, for adopters:** `.github/task-lifecycle.json` gains owner `draft` and `merged` transitions and `system_retry_minutes`. Apply them with `UPGRADE.md`, as listed in the release notes.

## v0.5.7 (2026-11-17): Delivery fix and the smoke test harness
- **Fixed:** delivery asked GitHub for the repository's settings with a trailing slash, which GitHub rejects. Every light or standard story that reached the merge decision failed there, since v0.5.5 (#153).
- **Fixed:** the replay test helper now serves a recording only for the exact request it was captured with, so a request built wrongly fails its test (#153).
- **Fixed:** Keychain lookups use the account's home folder from the system, not `$HOME` (#153).
- **New, optional:** a live smoke test runs one tiny story through the real lifecycle on candidate code, against a scratch repository, and posts `smoke/<agent>` on the commit (#149). A watcher runs it on new commits and on the owner's and runner's pull requests (#151). Merge notices can show the result with `integration.smoke_reporting` (off by default). Failures print one local diagnostic line (#153). See [docs/smoke-test.md](docs/smoke-test.md).
- **Tests:** recorded GitHub responses and replay tests for the trusted gate, delivery and one-click approval (#139, #140, #146).
- **Design:** the M1 design note, [docs/design/m1-consolidate.md](docs/design/m1-consolidate.md) (#148).

## v0.5.6 (2026-11-15): Self-contained hosted lifecycle guard
- Delivery attempts auto-merge when GitHub omits `allow_auto_merge`; an explicit disabled setting or a not-allowed refusal still stops for the owner's merge (#144).
- Fixed the hosted guard failing on stop summaries, review findings and builder questions: shared private-content rules now ship inside the lifecycle sparse checkout (#141).
- Missing rules stop the guard with a plain message before records are checked. The private-content CLI retains its rules, output and exit codes.
- Added sparse-checkout regression coverage and an upgrade file inventory for adopters. Upgrade the complete lifecycle package and private-content script together; workflow sparse paths stay the same.

## v0.5.5 (2026-11-15): Readable stops, saved work, a service that stays up
- **Stops explain themselves** on the issue: reason, next step, the builder's quoted question or stop summary, open review findings, failing test names and refused files, with paths, tokens, account names and @-mentions removed (#96, #105, #131).
- **Saved work and "Continue from":** stops save the builder's work under a named reference; re-approving with the posted block continues from it, at most twice per story (#106, #110). Automatic continuations are delivered (#116).
- **Merges recorded and cleaned up:** an owner merge after "needs your merge" is recorded as `merged`, and worktrees, branches and saved references are removed, including after squash merges (#113, #120). One-click approval always counts (#120).
- **Service resilience:** temporary GitHub errors are retried with back-off; other errors exit for launchd to restart and are reported; finished stories are never resumed; a rejected record or a broken status comment can't stop work (#114, #122, #124, #131).
- **Delivery never waits forever:** the review check is found on the pull request head, the build-check name is configurable (`checks_name`), and repositories without auto-merge stop for the owner's merge (#132).
- **Fixed:** reviews failing under Codex strict mode, now tested for every output format (#129); a crash loop after resuming old jobs (#122, #124); API-limit risks in status and catch-up scans (#119, #124).
- **Breaking:** both private runner templates (main and continuation) must set `integration` explicitly; `.github/task-lifecycle.json` gains `needs-owner` → `merged` for the workflow and runner roles; `starter-kit/*` is control-critical (#133).

## v0.5.4 (2026-11-12): Fresh story bases and bounded check corrections
- Lifecycle dispatch fetches each story's target branch with the Runner App and pins the fetched commit before creating its worktree. Failed fetches wait for retry without falling back to a stale local branch; recovery preserves existing job bases.
- Workers can correct check failures caused by their own changes within a configured attempt limit (default three). Unavailable tools and unrelated failures still stop immediately; the runner's required checks remain authoritative.
- Lifecycle stop comments distinguish unavailable checks, exhausted attempts and unrelated failures using fixed reason codes and owner next steps, without exposing private output.

## v0.5.3 (2026-11-11): Approval through integration
- **Opt-in standalone PR delivery:** after independent review, the runner can push the reviewed commit, open a pull request, record Checker evidence and merge when policy and trusted checks permit. Control-critical work remains owner-only; delivery uses repository-scoped Runner App permissions.
- **Approve with one label:** the owner adds `status:approved` to a draft; the guard removes the draft label and binds approval to the event's issue body.
- **Service observability:** local status, successful-poll heartbeat, stand-up heartbeat age and an optional independently scheduled watchdog with deduplicated outage alerts.
- Runner verification reports allowlisted blocked-check categories; pool completion uses runner verification evidence.
- One kit version and feature-switch record, adopter documentation and a public roadmap.
- Agent rules require a regression test for every P0 or P1 review fix, or an explanation when a test is not possible.

## v0.5.2 (2026-11-10): Runner-owned verification
- Required checks run in disposable copies of the exact reviewed head before pool integration, with private verification receipts; worker test claims alone cannot approve integration.
- Documented that tests execute with the host user's access, and the supported dedicated OS user setup for the pool, separate from lifecycle credentials.

## v0.5.1 (2026-11-10): Independent review policy
- Merge policy requires one independent Checker; a second reviewer from a different model provider is required only when configured. The Checker may use the same model as the Maker, in a fresh session.
- Updated repository and starter-kit rules, with a regression test for the single-model policy.

## v0.5.0 (2026-11-10): Agent pool and launch kit
- **Agent pool** (opt-in): approved, non-conflicting stories run in parallel across agent slots, each in its own worktree. Every story is reviewed by a fresh session from a different slot; lead-and-team mode lets a lead slot delegate and review. Owner-set budgets, rate-limit cool-downs, conflict and dependency waits, and refresh with a new-head review after main moves.
- **Delivery planning** in the product agent rules: roadmap sections, a first milestone with story weights, story size, test scenarios per story and a critical regression set. The story template gains test scenarios, roadmap section and milestone fields.
- **Troubleshooting playbook** and a help-desk rule: the product agent explains errors in plain words and routes agent-fixable problems to the coding agent.
- **Importable templates:** a branch ruleset and an Actions policy that allows `pull_request_target` only for the trusted workflows (needed on public repositories from 2 December 2026).
- **Claude Code as the product agent:** setup guide and a permission template.
- Merge policy: an agent may merge directly when GitHub refuses auto-merge on an already-mergeable PR, after re-checking every condition on the exact head.
- Lifecycle: pull requests that don't close a runner-managed story skip the lifecycle check.
- Launch README and a three-level quickstart.

## v0.4.0 (2026-11-10): Task lifecycle and stand-up
- One status label per issue with a trusted guard workflow; owner-only approval and acceptance; act-once transition claims.
- Factual stand-up digest; optional model prose off by default.
- GitHub App identities with repository-scoped, short-lived tokens; the owner's token is refused for automation.
- Starter kit, `CONTRIBUTING.md`, `SECURITY.md`, this changelog and the merge policy by review category.

## v0.3.0 (2026-11-09): Task runner
- Local task runner: bounded delegation from a primary to a second agent with a fresh, read-only reviewer and limited correction rounds.
- The runner, not the agent, makes the commit, after validating paths; git hooks, filters and signing are disabled.
- Any coding agent, defined in configuration; completion judged by exit code, a schema-validated answer and git state.
- Built-in lifecycle notes so reviewers expect the runner-made commit.
- Safe recovery, isolation, a configurable version guard and local receipts; optional GitHub receipt comments.
- Fresh sessions only; resuming threads is deferred.

## v0.2.0 (2026-11-05): Review gate
- Four review categories (light, standard, domain-critical, control-critical) derived from changed paths.
- Trusted enforcement through `pull_request_target`, running only the base branch's gate and config.
- Fail-closed, revision-bound evidence; clear failure messages.
- Private-content check for public repositories; adopter templates and docs.
