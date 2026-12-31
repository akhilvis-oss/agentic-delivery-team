# v0.4: issue lifecycle and stand-up digest

This is one opt-in work package for #19 and #25. The owner still controls scope approval, product acceptance, control-critical merges and releases. No service, token, workflow, label or model account is installed by running tests or importing modules. A private GitHub Free repository uses the same labels, comments and Actions; Projects, paid rulesets and project-board fields are not required. GitHub Actions quotas and provider charges still apply.

## Risky components first

1. `templates/task-lifecycle.yml` and `lifecycle/core.py`: default-branch guard, actor verification, repository-scoped writes and durable outbox.
2. `templates/task-lifecycle.example.json` and `lifecycle/service.py`: permissions, approved scope snapshots, event-specific claims, primary dispatch and owned worktree cleanup.
3. `runner/task_runner.py`: opt-in lifecycle hooks and push-back. Existing path/commit/fingerprint/process controls remain enforced.
4. `digest/standup.py` and `templates/standup.example.json`: privacy filters, publication, skip/cadence and model-budget reservations.
5. `.github/review-gate.json`: lifecycle code/tests are classified control-critical. The trusted review gate itself is unchanged.

## Installation and identities

Keep the trusted `runner/`, `lifecycle/` and `digest/` directories together outside agent-writable worktrees. Use Python 3.11+, Git and a POSIX host. The implementation has no new Python runtime dependencies. Existing one-file runner installations work with lifecycle disabled; enabling it requires the complete directory layout.

Copy the two example JSON files into private files. Fill absolute paths locally, outside source/agent worktrees. Protect files with mode 0600 and directories with 0700. Never commit the populated private configuration or credentials. For service dispatch, populate both a normal `runner_config` and a `primary_runner_config`; the latter supplies a primary worker profile and the same independent-review controls. The service creates isolated feature worktrees under the configured private `worktree_root`, from the exact fetched commit of the configured target branch on GitHub. It pushes a branch and opens a PR only when delivery is turned on in the runner configuration (see [opt-in standalone PR delivery](task-runner.md#opt-in-standalone-pr-delivery)); control-critical and release work always waits for the owner's merge.

Configure explicit `identity_roles`: the owner identity has `["owner", "product"]`, and the Product App identity has `["product"]`. Runner and Actions identities have their respective roles. The separate `actors` map selects the concrete publishing identity for each automated channel; it is not a one-role-per-person restriction. Role membership controls permitted actions, while owner-only decisions still require the designated owner identity. Configure the canonical `owner`, `runner`, `product` and `workflow` publishing identities. Runner/Product identities must differ from the owner. Use a repository-installed GitHub App installation token or a dedicated machine account's fine-grained token. The runtime performs a fixed read-only GraphQL viewer query before **any write**, and refuses a mismatched/owner identity. An installation/token that cannot satisfy that check is unsupported until verified; use a dedicated account rather than falling back to the owner's credentials. Authentication is explicit environment variables (`token_env`, `product_token_env`), with no `gh`/owner credential discovery or automatic account switching. The optional shared App helper below mints installation tokens in memory.

Use the [App permissions table](../INSTALL.md#app-permissions) when creating or
updating the Apps. The local client restricts issue transport writes to
issue/label endpoints in the single configured repository, rejects redirects,
and never interpolates issue/comment text into shell commands.

The Product App publishing identity posts stand-ups and minor follow-up issues. The owner also has the Product role, but the automated client never falls back to the owner's token. The model is disabled by default, including the live trial. Only explicit `model.enabled: true` opts into API prose; then set a separate Claude API key in `model.key_env`. The digest's model identifier, token cap, current prices and monthly USD estimate budget are all private configuration; no model or price is hardcoded. The owner's subscription is not used for this API path.

## Private App authentication and first identity check

Owner and bot GitHub logins are public policy and may be committed in `.github/task-lifecycle.json`. This file contains the repository, identities/roles and lifecycle rules; it contains no paths, App IDs, Keychain references or credentials. Keep an owner-reviewed policy checkout outside agent-writable worktrees. The workflow reads public policy from the default branch.

Copy `templates/app-auth.example.json` to a private local file outside every repository/worktree, for example under the user's OS configuration directory. Use directory mode 0700 and file mode 0600. Set `policy_file` to the absolute trusted public policy file. `app_id` is a positive integer. Each App has exactly one source:

- **macOS:** `keychain_service` and `keychain_account`. Follow the [owner's
  Keychain step](../INSTALL.md#store-the-keys-on-macos) to store each PEM as a
  single base64 line. The helper reads it with `/usr/bin/security`. `key_file`
  is refused on macOS.
- **Linux (including WSL2):** `key_file`, an absolute path to the unencrypted PEM. Use one key file per App in one protected folder, outside every repository, owned by the lifecycle service OS user, with directory mode 0700 and file mode 0600. The separate build OS user (#274) cannot read these files. The owner runs `install -d -m 700 <key-folder>`, then `install -m 600 <downloaded-key> <key-folder>/<app>.pem`, then `rm -- <downloaded-key>` in their own terminal. No other key copy is made. Never combine `key_file` with either Keychain field.

The App-auth and smoke examples show both source syntaxes; choose the source for your host for **every** App, including smoke owner and framework Apps. Every consumer (GitHub refresh and scoped clients, fetch, upgrade preflight, smoke and smoke watch) uses the same helper.

On every mint, the Linux loader walks from `/` using directory descriptors and `O_NOFOLLOW` for each component, then checks and reads the same nonblocking file descriptor. It refuses symlinks, non-regular files, files over 16 KiB, a different effective owner, group/other permissions, special bits, and POSIX access ACLs. Filesystems without extended attributes pass the ACL rule. Ancestors must be root/service-user owned and not group/other writable; sticky writable folders such as `/tmp` are refused. A `.git` entry in any ancestor is refused. The opened file's mount type must not be `drvfs` or `9p`: on WSL2 keep keys on the distribution's Linux filesystem, never a Windows drive. Reads are bounded to the checked length and a one-byte EOF probe; changed or unreadable files fail closed. Diagnostics name only the rule, never a key path or contents.

Signing uses `/usr/bin/openssl` by default, with no PATH search. Optional `openssl_path` selects another absolute path. On Debian, Ubuntu and WSL Ubuntu, Fedora/RHEL and Arch, the distribution OpenSSL normally lives at `/usr/bin/openssl`; install it through the distribution's normal administration process if absent. For other layouts, configure the root-managed executable explicitly. Both the supplied path and every symlink target/ancestor must be root-owned and not group/other writable (symlink ownership is checked; its mode bits are not access controls). The resolved target must be a regular executable file. The resolved path is run, so replacement requires root authority. An unsafe executable or signing failure gives a fixed error and never falls back.

Never put the PEM, JWT or installation token in a config, command argument, environment variable, receipt or log. Key bytes are read afresh only for a mint and passed to OpenSSL on stdin, with the existing minimal signing environment and anonymous pipe for JWT claims. No runtime dependency is added. Installation tokens remain cached only in process memory, with unchanged permissions and refresh timing. Widening a key's permissions after caching blocks the next mint, without extra network requests or sessions on cached polls. Explicit environment-token authentication remains available.

Native Linux loader/signing evidence (real modes, POSIX ACL, sticky ancestor and distribution OpenSSL) is required before merge; mock-based tests on macOS are not that evidence. Linux-only synthetic tests exercise these facts in disposable protected scratch. A WSL2/Linux check with the actual service on the outside developer's machine is separate release evidence under #272.


`lifecycle/app_tokens.py` authenticates the JWT with `GET /app`, checks its App ID and bot login, looks up only the configured repository installation, and requests a token with an explicit one-element repository list and permissions. It verifies returned scope/permissions/expiry and independently checks the token's accessible repository list. Tokens remain in memory and refresh before expiry; refresh repeats the GraphQL identity preflight before repository access. A configured App failure never falls back to an environment/owner token.

Install **both** Apps on the single target repository, then run the [first identity
check from the fixed export](../INSTALL.md#github-apps-and-service). A 404 during
installation lookup can indicate a missing installation. Check the repository
selection and App settings before proceeding.

This check runs the same GraphQL identity preflight used by the lifecycle transport and posts one fixed comment per App. It stops on an identity mismatch and reports the actual public login. Local receipts persist an attempt **before** a POST; a later invocation can reconcile an existing exact comment, but never blindly repeat an uncertain write. Receipts contain only public identities/comment links and retry state. No workflow labels or task states change. A mismatch is a failed check, never permission to edit policy to match the returned login.

The read-only CI step `Verify guard token identity (read-only)` runs `python -I lifecycle/core.py --config .github/task-lifecycle.json guard-identity` with `GITHUB_TOKEN`, requiring `github-actions[bot]`. Its permissions/triggers are unchanged. This proves that token's identity query in Actions using the guard code, not that the event-driven lifecycle guard has been installed or that transitions have been live-tested. The owner still installs the reviewed guard separately on the default branch for the combined trial.

Sources: [GitHub JWT claims and RS256](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-json-web-token-jwt-for-a-github-app), [repository installation and token scope endpoints](https://docs.github.com/en/rest/apps/apps), [installation repository listing](https://docs.github.com/en/rest/apps/installations#list-repositories-accessible-to-the-app-installation).

## Policy, labels and guard setup

The optional public-policy `statuses_version` field is an integer, never a boolean;
omitting it means version 1. It is refused in private configuration. It must match
the positive integer in `lifecycle/statuses-version`, which travels with `core.py`.
Missing or malformed runtime version data stops the guard with a plain message.
`STATUS_NAMES` reads all 13 current names as themselves; it does not rewrite stored
records or label history, and newly written records use only current names.

`transitions` is the complete, version-controlled allowed state/actor graph. `approved` is owner-only; `accepted` is owner-only unless acceptance is explicitly delegated to the Product actor. Configuration cannot grant approval to an automated actor. Each issue has exactly one current `status:*` label:

`draft → approved → dispatched → in-progress → committed → in-review`, then correction, primary/owner escalation, PR, acceptance and merge states as allowed by the graph. A passing review stays `in-review` with a distinct result record until its PR opens. Owner approvals later in the lifecycle are new events, not retries of an old approval.

Run setup once with the dedicated runner credentials:

```sh
python -m lifecycle.core --config '<PRIVATE_LIFECYCLE_JSON>' setup-labels
```

The owner installs `templates/task-lifecycle.yml` as `.github/workflows/task-lifecycle.yml` through a reviewed merge. Provide a **public-policy-only** `.github/task-lifecycle.json`: repository, actor logins, transitions, thresholds and environment-variable names. Leave machine paths as placeholders; the guard uses `RUNNER_TEMP` for its own ephemeral state. Do not copy the populated local machine configuration into GitHub. Nothing in this work package activates the template in this repository automatically.

The template handles issue opened/edited/label events and PR opened/edited/reopened/updated/closed events. It checks out only the repository's default branch, never PR head code, uses pinned actions, has no secrets and runs no dependencies/build scripts. Its write permission is limited to issues. Install it on the default branch before expecting enforcement; labels alone are not a security boundary. Events may be processed after a delay; service admission fails closed on ambiguous/mismatched states.

One click approves a draft: sign in as the configured owner, open the issue's **Labels** picker and add `status:approved`. Leave `status:draft` selected: for a permitted draft → approved transition, the guard removes it and attests approval from that owner label event. Other combinations of status labels, or approval by another identity, do not authorize work.

For owner `approved` label events, the guard records an approved body SHA with the authenticated owner and a unique matching label-event ID. The hash uses the issue body in that event, even if the body changes before draft cleanup. A delayed guard for an earlier label event preserves the current owner approval and removes draft, but waits for the authenticated approval webhook to attest scope. The live body and matching timestamps cannot substitute for that snapshot: edits can share the same timestamp second. A missing/ambiguous timestamp/event snapshot is not guessed: dispatch waits for reconciliation/re-approval. The service requires the trusted guard attestation and an unchanged issue body before claiming work. Editing approved scope invalidates approval, and edits/closure/revocation observed before dispatch or a later phase stop further model phases. During a GitHub outage an already-admitted frozen assignment may continue; use local `CANCEL` for immediate cancellation of the currently owned process group.

If approval fails, read the guard comment and check the lifecycle workflow in **Actions**. First fix the reported cause, such as a label-removal permission error. As the configured owner, add `status:approved` again (remove it first if still present). You can leave `status:draft` selected, including after a rejected attempt; the guard removes draft and verifies the fresh owner event. Other conflicting status labels must be resolved, and the transition must still be permitted by policy. This creates a fresh owner event for the current body; merely re-running an old workflow does not approve later edits. Wait for the guard's approval record before expecting work to start. See the [troubleshooting playbook](../starter-kit/docs/troubleshooting.md#approval-failed-or-the-story-did-not-start).

PR synchronization accepts only same-repository PRs from configured trusted actors with `Closes #N`, an exact matching successful task-review record, and the configured base branch. A name-colliding check cannot provide gate evidence: complete check-run collections, exact head, registered trusted workflow, run event and PR/head binding must agree. Missing evidence is explicitly unavailable. Closed-unmerged PRs go to `needs-owner`. Merged PRs record the merge SHA. GitHub closes the linked issue automatically on the default branch. Acceptance and merge authority are not inferred from a digest or an agent verdict.

To finish a story built by hand, use `Refs #N` in its PR and merge the work first. Close any open runner PR **before** finishing. As the configured owner, add `status:merged` from any status except `merged`, leaving the old label selected. The guard removes the previous status without a restored notice, checks the first permitted merge label event against the owner's authenticated history, and publishes one workflow-authored `finish` record with `reason: finished_by_owner` and that event ID. It closes an open issue only after confirming the record on the issue. A closed story with no merged record or label can also be finished this way. Later issue events recover a dropped or failed finish run, including a body edit while both labels remain.

Readers trust only strict workflow-authored finish records; owner-account comments never count as merged records, even when that account also has the Product role. The workflow gains no transition rights. An already-finished story gets no second finish. A finish is final; a mistake needs a new story. `accepted` and delegated acceptance remain unchanged. The lifecycle check is unchanged: hand-built `Refs #N` PRs are outside its closing-keyword discovery. Closing a runner PR after finishing fails that check once and changes nothing.

## Delivering to a working branch

When `base_branch` is omitted, the service discovers the repository's default
branch on GitHub when it has work to claim. Leave the setting out to use that
branch. The trusted review gate still requires the target in `allowed_bases`
and its workflow must run for that target. If you rely on the default branch
without `base_branch`, update the lifecycle workflow's framework version too.

To deliver to an existing branch such as `team/develop` or `release-1.2`, set
`base_branch` to its short Git name. The service reserves `runner` and
`runner/` for story branches.

1. On the default branch, set `"base_branch": "team/develop"` in
   `.github/task-lifecycle.json` and include `team/develop` in
   `pull_request_target.branches` in the trusted review-gate workflow
   (normally `.github/workflows/review-gate.yml`).
   Use the same policy in the local service. If you use the pool, set its
   `base_branch` to the same name and keep that local branch up to date.
2. On the working branch, add the name to `allowed_bases` in
   `.github/review-gate.json` and to the `branches` lists in your CI workflow
   (for example, `.github/workflows/ci.yml`).
3. In GitHub, apply branch rules requiring `checks` and `review-gate` on the
   working branch. The supplied ruleset protects only the default branch.

The lifecycle guard still runs on the default branch. Its issue records,
including approvals and owner finishes, count on the target or the default
branch reported by GitHub. Finish or withdraw open stories before changing
`base_branch` or the repository's default branch. If an earlier approval was refused, approve
the story again.

For a merge into a non-default branch, the lifecycle workflow closes the
issue after verifying and recording the merge. If closing fails, rerun the
closed PR's lifecycle workflow. The service checks the closed story for
cleanup on its next poll. The owner opens a separate PR to bring the working
branch into the default branch.

## Polling, records and recovery

```sh
python -m lifecycle.service --config '<PRIVATE_LIFECYCLE_JSON>' run-once
python -m lifecycle.service --config '<PRIVATE_LIFECYCLE_JSON>' serve
python -m lifecycle.service --config '<PRIVATE_LIFECYCLE_JSON>' reconcile
python -m lifecycle.core --config '<PRIVATE_LIFECYCLE_JSON>' flush
```

`serve` uses `poll_seconds`. The kit leaves service installation to the owner. An optional `digest_config` lets the same loop check digest cadence. In a split install, put it in the private config. The public policy still accepts it for compatibility, and the private value takes precedence. Installs older than v0.8.0 refuse `digest_config` in the private config. Leave an existing public value in place until the v0.8.0 entry in the [changelog](../CHANGELOG.md) says it's safe to move. Only owner-approved labels dispatch normal work; `needs-primary` dispatches the configured Primary once. Other states wait. The service claims `(issue, approval event, deterministic job ID)` in durable private JSON before changing GitHub or enqueuing. Records use atomic, exclusive publication; crashes after labels/comments/enqueue are reconciled against the same claim/job rather than creating another job. Owner re-approval has a new event ID and a new job.

Before dispatching each new approved story, the service fetches its target branch
directly from the configured GitHub repository, including private repositories.
It authenticates only with the Runner App, using
an isolated temporary Git repository with no credential helpers or inherited Git
configuration. The exact fetched commit is saved as `start_commit` in the private
claim before worktree creation; the story branch starts from that SHA, never a
local branch. Each story sees the merges included in its own fetch. A later
merge does not update an already running story. All continuations merge
the fetched target into their saved source commit. The claim and the runner
assignment save the branch for recovery and PR delivery. Existing records
without a saved branch still use the configured `base_branch`, or `main` when
it is omitted.

If GitHub's default branch is unavailable or invalid, the service leaves new
stories approved and retries discovery on the next poll. Existing claims and
jobs continue using their own targets.

A failed fetch, missing remote branch or App authentication failure records the
fixed reason `target_branch_fetch_failed` in the claim. The story remains
`status:approved`, without a worktree or queued job; a later poll retries. There
is no local-branch fallback. A claim already pinned before a crash keeps its
recorded start commit during recovery. Use `status` to identify waiting claims
and inspect private claim state for the fixed reason; no Git output or credential
is copied into public evidence.

For older dispatched claims without `start_commit`, recovery first checks the
registered worktree and any durable runner assignment. It records the existing
job's original base commit, or the worktree HEAD if enqueue never completed,
without fetching again or replacing receipts or history. Only claims with no
existing work fetch a new start. Conflicting branch, assignment or history
evidence requires reconciliation rather than starting replacement work.

Issue history consists of fixed-field machine blocks authored by trusted identities. Repository, enclosing issue, author/role, transition, key, types and timestamps are checked. Owner label events supply approval authority; arbitrary comments, including digest replies, never do. Public records contain state, actor, job/event IDs, round, commit SHA, outcome, severity counts and fixed reason codes, plus sanitized stop summaries, findings and builder questions (see limits below). Arguments, logs and task text stay private. P2 follow-up issues contain fixed metadata and reference their source issue; Primary consults private detail during triage.

GitHub updates have a private outbox. Labels/assignments are idempotent; append-only writes are marked attempted **before** sending. A lost response is searched for by its trusted record key. If an attempted comment/issue cannot be found, it remains uncertain for manual reconciliation; it is never blindly reposted. Known rejected writes can retry. A conflict on one issue does not authorize overwriting an owner's state or starting another job. Actions runs have ephemeral local storage: a rerun with missing prior comment proof refuses to repost and requires manual reconciliation. Distinct PR event deliveries are separately keyed; a rerun retains the same delivery/run ID. This conservative rule can leave missing metadata after a failed workflow, rather than risking a duplicate append. `reconcile` reports local/GitHub mismatches without changing either side. Unsynced/uncertain records appear in the stand-up.

Do not delete claims, outbox, digest journals or budgets to force a retry. A process crash is not permission to replay a model phase: an unclean running record becomes interrupted and requires manual reconciliation. Storage loss, compromised trusted accounts and multiple independent private state roots for the same repository are outside the exactly-once claim guarantee. Use one coordinator/state root, protect it, and retain backups. GitHub label updates have no cross-client transaction with local JSON; the guard repairs invalid labels and ambiguous evidence blocks action.

Managed cleanup is restricted to registered worktrees/branches created under the service root with the recorded ownership/head binding. Dirty work, changed history and closed-unmerged tasks are retained for owner reconciliation. For merged tasks, each cleanup attempt fetches the configured target: a branch is deleted only if its head is an ancestor of that fresh target or equals the reviewed PR head of a verified owner or runner merge record, including squash merges. Previously pending branches are rechecked on the next poll; unverifiable branches stay pending with a reason. Deletion compares the verified head so a concurrent branch advance is retained. Cleanup never force-deletes unverified history, signals a recovered PID, edits an adopting project, or controls another service.

After an owner finish, cleanup removes a clean managed worktree. If the branch head is merged into the freshly fetched target, cleanup also removes the branch and saved-work reference. Otherwise it keeps both, marks the claim cleaned and reports `Issue #N: owner finish kept unmerged work` from the next poll until the owner removes the branch. An owner close before the finish retains the existing rule: the saved-work reference is already removed. Dirty or changed worktrees still require reconciliation.

## Serving several repositories

Use one supervisor for repositories that trust each other. All workers and
their agents run as the same user and can read anything that user can read.
**Leave a repository out if its code or data must be protected from the
others.** Each project still needs its own working private lifecycle config,
checkout, worktree root and state. Keep the list outside the repositories in
an owner-only directory. For example, save the following as `repos.json`.

```json
{
  "max_builds": 2,
  "max_heavy_builds": 1,
  "repos": [
    {"id": "first", "config": "/absolute/first/lifecycle.json"},
    {"id": "second", "config": "/absolute/second/lifecycle.json"}
  ]
}
```

Use unique, non-sensitive IDs starting with a letter or digit and containing
only letters, digits, dots, underscores and hyphens. The supervisor checks the
whole list before launching workers. Repository names must be unique even
when case differs. State directories (including digest state), worktree roots
and repository roots must be separate across entries, including nested paths.
Point any stand-up and enabled runner receipts at the same repository as the
worker. Agent sign-in and test scratch can be shared. Workers receive their
own configured token and model key variables. A shared variable name means
the same environment value, so use distinct names for different secrets.

Stop each project's individual service when idle. The supervisor waits if
one still holds its service lock. From the trusted private export, run

```sh
python -m lifecycle.supervisor --repos /absolute/repos.json serve
```

Each worker polls independently. A failed worker restarts after 30 seconds.
`max_builds` is an integer from 1 to 32 and defaults to 2. The limit covers
building, testing and review across this list, including delivery.
`max_heavy_builds` is an integer from 1 to `max_builds` and defaults to 1.
Put `**Load:** heavy` on its own line in the approved story to count it towards
both limits. The supervisor uses the text saved with the claim. While a story
waits for a heavy place, ordinary stories can still use available build places.
The line has no effect without the supervisor.

Each list has independent locks in an adjacent private directory
(`repos.json.state` here). Leave that directory in place. When all places are
taken, a new story stays `status:approved` and recovered jobs and retries keep
their status. They try again on a later poll. Check each repository with
`python -m lifecycle.service --config /absolute/first/lifecycle.json status`.

With multiple repositories on a list, an approved `priority:high` story waiting
for a build place takes precedence over new ordinary work. A heavy story gets
this precedence when it can take a heavy place. Running work, retries and
delivery continue under the existing limits. The marker expires after three of
the waiting repository's poll intervals unless renewed. Ordinary work can still
take a place if its admission check finishes before the marker is published.

Use Ctrl-C or send SIGTERM to the supervisor to stop taking new work and
wait for active builds to finish. Restart with the same command and state.
Stop before editing the list or configs. Existing claims and retry schedules
survive restarts. With parallel stories enabled, each build process holds its
own places across worker restarts. Killing the process running the agent
coordinator itself can still leave a surviving agent outside the count. Reconcile interrupted work before
resuming it. Start the supervisor by hand. Shared upgrades are disabled.

## Product clarifications and owner decisions

Product-role membership does not grant scope or story approval. The Product App may answer a clarification only with verified repository evidence and citations. `product_policy` requires repository sources and citations and routes `scope_change`, `acceptance_criteria_change` and `story_approval` to the owner. Those constraints cannot be disabled by config. Unknown requests and missing/unsupported citations also escalate; no new approval is inferred from an answer.

The bounded v0.4 clarification interface is extractive: one to five short quotes from configured repository text-file globs, each pinned to a full commit SHA and exact line range. Contents are fetched only from the configured repository, Git blob integrity is checked, quotes must match exactly, and the reply contains computed commit/line permalinks. There is no free-form model answer that could attach a valid citation to an invented claim. Broader Product acceptance/planning automation remains out of scope.

Submit a private structured request through the Product App client:

```sh
python -m lifecycle.product --config '<PRIVATE_LIFECYCLE_JSON>' --request '<PRIVATE_REQUEST_JSON>'
```

A clarification request has `id`, `issue`, `kind: "clarification"`, and `citations` entries with `path`, `ref` (full commit SHA), `start`, `end` and exact `quote`. Decision requests use the owner-only kind; they cannot be answered through repository quoting. The App marks `needs-owner` and notifies the owner without copying request prose. This CLI/API accepts explicit structured requests; it never polls comments for commands. A Product clarification is informational and does not change the issue's current state. Both the owner's and App's Product roles are recognized, but neither Product-role membership nor a forged owner comment can substitute for a trusted guard approval snapshot or independent Runner review.

## Push-back and the single disagreement exchange

Current reviewer schema uses **P0/P1/P2 only**. Critical maps to P0; high and medium map to P1; low/minor map to P2. Historical mapping is documented for interpretation, not permission to rewrite old receipts or reuse old verdicts. Unknown severity fails validation.

- In any round, reserve P0/P1 (rework required) for missed required criteria in cases the story describes or ordinary use would reach, broken existing behaviour, failed or unconfirmed required tests, wrongly weakened tests, or risks to safety, privacy, approvals or data. Report all other findings as P2 follow-ups, which do not block by default. Projects can strengthen severity blocking but cannot make P0/P1 nonblocking.
- Lifecycle jobs allow an initial attempt plus at most **two correction rounds**, configured in `pushback`. Each new head has a fresh independent review. Exhaustion routes to `needs-primary`; an unresolved Primary job routes to the owner instead of creating an endless chain.
- Reviewer `blocked` or missing actionable findings goes directly to `needs-owner`, without a correction loop. Review-only jobs never run a correction worker.
- The lifecycle worker schema adds nullable `disagreement: {kind: technical|product|scope, reason: string}`. Once, on a clean previously reviewed head, the worker can record a disagreement without changing files. The reviewer reconsiders that same exact head once. Remaining technical disagreement goes to Primary; product/scope questions go to the owner. The reason stays private; no arbitrary argument is posted or executed.
- Primary receives the previous head and private findings and keeps the original review base, so its resulting work is independently reviewed across the complete feature range. PR gate formatting failures do not consume these rounds.

Standalone runner operation without `lifecycle_config` keeps its existing two-attempt bound and default worker schema. Configure/migrate review prompts to the canonical severity names before enabling the new mode.

## Stand-up setup and cadence

```sh
python -m digest.standup --config '<PRIVATE_DIGEST_JSON>'
python -m digest.standup --config '<PRIVATE_DIGEST_JSON>' --id '<UNIQUE_ON_DEMAND_ID>'
```

The first command checks configured IANA timezone, weekdays and local time. The on-demand ID bypasses the scheduled time, not pause/identity/budget/privacy controls; reuse of the ID never creates another issue. `paused` or `pause_dates` skip a day. An owner-authored `digest:skip` label on a published report defers its reporting window. Skips never approve or merge anything; the next digest becomes overdue after `overdue_after_skips` consecutive skips (default three). Items carry forward, including completed items from skipped windows.

Facts come from complete GitHub collections and trusted lifecycle records, plus protected local runner jobs and commit/refusal records. There are six sections: decisions, meaningful assumptions, demo readiness, completed work, progress/risk, usage/cost. Empty sections are omitted; if the first three are all empty, **no report or model call** is made. Stale thresholds are per state and use state label-event age; stale work is flagged, not retried. Urgent `blocked`/`needs-owner` states assign the owner independently of digest cadence, pause or model availability.

Issue/PR titles and comment prose are not copied. Every factual item links to its issue/PR; Product usage links to the repository issue list. Ready-to-demo work requires the exact reviewed head. Commits deduplicate by job/round/SHA and only `state: committed` counts as done. Prepared publication is uncertain and needs reconciliation. Refusals expose fixed reason codes, never paths. Runner cost is explicitly unavailable when not recorded.

For assumptions, configure approved public code-to-summary/view pairs in `public_assumptions` and matching `public_assumption_codes` in lifecycle policy. The Product identity can publish a metadata-only code using:

```sh
python -m lifecycle.core --config '<PRIVATE_LIFECYCLE_JSON>' assumption \
  --issue '<ISSUE_NUMBER>' --code '<APPROVED_PUBLIC_CODE>'
```

Only trusted Product records with configured codes enter that section. Preview URLs are explicit operator-approved HTTPS config, with no credentials/query data. These configured public strings/links are an intentional publication boundary; review them before enabling a public repository. No raw agent text is used as an assumption summary or Product view.

## Model privacy, cost and failure behavior

The Claude Messages API writes only a short non-factual introduction, constrained to eligible safe sentences. This intentionally limits stylistic variety: unsupported prose is discarded, so model output cannot introduce a number, state, link, SHA, name, list item or alleged fact. All six factual sections and fallback wording are deterministic. The API receives no issue bodies, findings, refusal paths, logs or task text. If the API fails or prose validation fails, factual sections still post with “summary unavailable”.

With `model.enabled: false` (or omitted), the digest requires no model identifier/key/prices, makes no model call or budget reservation, and publishes deterministic facts with “Model disabled”. Enabling the model explicitly requires all configured model/budget fields.

A UTC-month private budget ledger records a conservative byte-based input-token estimate, configured output cap, configured prices and reserved USD estimate before the call. It refuses a model call whose reservation would exceed `monthly_budget_usd`; factual publication continues. Failed/ambiguous calls keep their reservation and are not called again for the same digest ID. Reported API token usage is retained when valid; estimates are not an exact provider invoice or a substitute for provider-side limits. Set and review current prices yourself; no credential, price, model name or subscription assumption is shipped in code.

Private state contains full assignments and findings. Stand-up reports use whitelisted fields, fixed prose, IDs, issue links and commit metadata only. Public-repository users must explicitly accept that these facts become public. Replies to digest issues are never collected as decisions, approvals or instructions. A report issue has a dedicated marker/author/label and is excluded from task automation, preventing recursive digests.

## Limits

Builder summaries, reviewer findings and builder questions are posted publicly on
the issue, cleaned of paths, tokens, account names and active mentions. Mentions
are made inert; questions containing private-looking text are withheld in full.
These filters reduce accidental disclosure but cannot establish that arbitrary
agent prose is suitable for publication.

Sources: [GitHub issue events](https://docs.github.com/en/rest/issues/events), [labels](https://docs.github.com/en/rest/issues/labels), [assignees](https://docs.github.com/en/rest/issues/assignees), [GitHub App installation authentication](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation), and [Claude Messages API](https://platform.claude.com/docs/en/api/messages/create).

## Validation and combined live acceptance

Tests use fake GitHub/model clients and synthetic actors, timestamps, scopes and temporary Git repositories. They cover repeated polling, re-approval, crash boundaries, outages, uncertain writes, actor/scope guard failures, fixed-field privacy, budget/skip behavior, push-back and disagreement. Run the repository's scanner, Ruff and full pytest suite before publishing a PR. No test uses real tokens, model accounts or other projects/services.

The owner chose **implementation and tests now; combined live trial pending separate runner/Product identities**. After identities and the owner-merged default-branch workflow are ready, run one combined trial using disposable local worktrees/state and clearly marked throwaway issues in the authorized repository. Verify owner approval and guard rejection; owner/App Product role mapping, a cited repository clarification, and owner escalation for scope/AC/story-approval requests; repeated polling without duplicate jobs; runner commit, one correction/disagreement path and fresh review; PR open/close/merge lifecycle as authorized; stale/unsynced risk; one Product-authored digest; model/budget fallback; skip without approval; and urgent notification independent of cadence. Capture exact source/head, transition keys, sanitized receipts, budget and digest evidence. Close/delete throwaway issues/branches as authorized and remove local worktrees/state/auth copies. Never substitute synthetic evidence for this live acceptance or use the owner's token as an automated identity. No release tag is authorized by this package.

## Service status and independent outage alerts

```sh
python -m lifecycle.service --config '<PRIVATE_LIFECYCLE_JSON>' status
python -m lifecycle.service --config '<PRIVATE_LIFECYCLE_JSON>' watchdog
```

`status` reads local files only: it does not initialize state, change file permissions,
load credentials or contact GitHub. It reports whether a coordinator holds the lifetime
lock, the last successful poll and its age, the scheduled next poll, claims and jobs
with their issues, and locally recorded reconciliation work. With no state it reports
not running, never polled, and unknown next poll. Running means the local coordinator
lock is held; it does not prove GitHub is reachable. Remote discrepancies still require
the existing read-only `reconcile` command. A stopped service's next poll is only a
schedule, not a promise that work will run.

Each completed successful poll writes `heartbeat.json` in private lifecycle state.
Skipped polls (interval not reached or another poll holding the lock) and failed polls
do not refresh it. The factual stand-up includes “Service last polled N minutes ago”,
or “never” before its first successful poll. Polls execute jobs synchronously, so a
long-running job can delay the next heartbeat; choose the threshold to include the
expected job duration as well as the poll interval.

Public status publication is best effort: any failure records only its exception
class in private `public-heartbeat-failure.json` and dispatch continues in the same
poll. The next poll retries publication. After a successful listing finds no status
issue or comment marker, creation retries immediately, including after a deleted
artifact or an ambiguous create. Duplicate status comments are tolerated; only the
oldest matching comment is updated. This retry exception applies only to service
status, not lifecycle records or other append-only writes.

In `serve` mode, `Unavailable` (including `Uncertain`) from a poll or stand-up
keeps the loop alive. The retry wait starts at `poll_seconds`, doubles on each
consecutive failure, caps at 600 seconds, and resets after success. Retry receipts
in private state record times, a count and the exception class, never its message.
`run-once` and `enqueue-only` still exit on transport errors.

Policy rejections are contained to their issue: the service continues polling and
`status` shows a `Rejected transitions` count from the durable outbox. A new
rejection still fails a workflow run, after allowing other issues to flush.
Confirmed rejection comments make their conflict entries final; later flushes skip
them. Unconfirmed comments hold back only that issue. An uncertain append is
searched for under the publishing identity and record marker, never blindly
repeated. Older attempted rejections require matching trusted comment evidence;
an attempted flag alone is not confirmation. Missing evidence requires operator
reconciliation.

One `can_start` decision guards dispatch (including Primary and owner-selected
continuations), recovery, both delivery-resume paths and phase admission. It
refuses closed issues, `merged` or `accepted` labels, any trusted `merged` record,
or a latest trusted `accepted` record. A re-approved accepted story can start
again, while a merged record remains final. Finished claims are marked locally
and queued runner records are superseded without GitHub writes. Phase admission
retains its working-set and dispatch-ownership checks. Verified owner-merge
backfill, guarded local cleanup and the service heartbeat retain their existing
behavior.

After the first successful poll and stand-up following failures, the existing
`agentic-last-poll-v1` status comment adds one line: “Polls first failed: …;
recovered: …; failed polls: N; exception class: Unavailable.” Times are UTC;
the class can also be `Uncertain`. The next successful cycle removes the line.
Unexpected errors while handling a story are isolated to that story. Active work
stops at `blocked` with `unexpected_error`, and its claim is finished permanently;
re-approval creates a new job rather than replaying the stopped job. The public
notice names only the exception class and originating framework function, never
the exception message. A story at `pr-open`, a finished or suspended claim, or an
approval whose event is not yet known gets a private reconciliation record instead.
`lifecycle status` lists these records under “Waiting for reconciliation”. Their
issues are retried even when incremental listings omit them, and records clear
only after the issue and all its claims are handled without error. Ambiguous
status labels are silently skipped. GitHub unavailability still pauses polling;
durable state integrity mismatches and errors outside a story remain service-wide.
Those service-wide exceptions propagate and exit non-zero. Before exiting, the loop writes
only the exception class and originating framework function to private
`service-error.json`. On the next start, after a successful cycle, the same comment
adds “Service restarted after … in ….” and removes the private record. This line
also disappears after the next successful cycle. Neither line includes exception
messages, request paths, URLs or tokens. Failed notice publication retains the
private receipts for retry; these notices do not resolve ambiguous writes.

Run `serve` under the supplied launchd job on macOS or the [systemd user unit](../INSTALL.md#linux-user-units)
on Linux so service-wide errors restart automatically. The supervisor also covers
failures outside the poll's GitHub retry loop. Polls skipped by the interval or lock do not
consume recovery receipts or count as successful recovery.

Alerts are **opt-in**. A build runs inside the poll, so choose a threshold
longer than your longest poll, including builds. Add `"heartbeat_alert_seconds": 600` to your private combined
lifecycle JSON (or the policy JSON referenced by `policy_file`), choosing an integer
at least as large as `poll_seconds`. Existing configs without this key keep alerts
disabled. This example is a starting point; use a longer threshold for long jobs.
Do not edit the kit's existing public policy to try the feature.

The owner must schedule `watchdog` independently of `serve`, for example every minute
using the separate launchd template below or the Linux user timer. It runs even when `serve` has
stopped, never dispatches work, and does not depend on digest cadence, pauses, or a
model. It uses the configured **Product** identity to create an urgent issue assigned
to the owner. The first watchdog check alerts immediately if no successful poll exists.
These report issues cannot dispatch stories. One private journal and lock per state
root suppress repeated alerts for the same outage; a fresh heartbeat clears the active
outage on the next watchdog check. Later outages can raise a new issue. Recovery does
not close the earlier issue automatically.

Each locked watchdog run records its time in private `watchdog-run.json`. If both
the poll and the watchdog's previous run are older than the alert threshold, it
waits once after waking before alerting, with no GitHub request during the wait.
The outage journal records that wake time: checks keep waiting through one threshold
from it, but never start another wait for the same heartbeat. A poll clears the
wait; an existing alert or alert attempt takes priority over waiting. A missing
previous run keeps the existing immediate-alert behaviour.

This sleep signal has limits. A sleep a little shorter than the threshold can
still alert. A brief wake, such as a background "dark wake", with no service poll
before the next sleep can alert on the following wake. A service that died during
sleep is reported up to one threshold after waking. A clock set backwards past
the recorded wake ends the wait instead of extending it.

Known rejected writes can retry. A lost create response is reconciled using the
trusted Product author and deterministic marker before another write is considered.
An attempted alert absent from GitHub remains uncertain, visible in `status`, and
requires owner reconciliation; do not delete journals to force a retry. Watchdog
errors and JSON results go to the owner's logs. Keep this state durable and shared
with `serve`. Neither command can send alerts while the host is asleep/offline, the
watchdog itself is stopped, credentials are unavailable, or GitHub is unavailable.

## Optional owner-run macOS login setup

The kit supplies `templates/lifecycle-serve.plist.example` and
`templates/lifecycle-watchdog.plist.example`. The owner's `units.py --install`
installs and loads these jobs on request. See the [units command in step 3](../INSTALL.md#3-turn-on-the-owners-selected-features)
for the regular install, or use the manual steps below.
The owner may copy them into private files named `org.example.agentic-lifecycle.plist`
and `org.example.agentic-lifecycle-watchdog.plist` under `$HOME/Library/LaunchAgents`.
Use a distinct pair of labels and filenames for each private state root. Keep the
watchdog's `StartInterval` shorter than `heartbeat_alert_seconds`.

For a framework service's opt-in `main` upgrades, do one final manual re-pin and
record its commit as private `upgrade.initial_commit`. Confirm that the smoke
watcher's `framework_runner` equals the service's `actors.runner`, enable
`smoke_reporting`, and load the watcher if needed. Copy
`templates/lifecycle-launch.sh` once to an owner-only location **outside** the
versions folder. Use `templates/lifecycle-serve-upgrade.plist.example` in place of
the serve plist, with the same label so there is only one serve job. Its argv is
`/bin/sh <launcher> <versions folder> <first install> <service command...>`.
It exports `ADT_VERSIONS_DIR`, changes into the chosen install and execs the
command. Use the absolute Python from your existing environment. Set the private
`upgrade.versions_dir` to that same folder and `track` to `main`; the first install
is the fixed install from the last manual re-pin. The original serve template
remains compatible and unchanged. Watchdog and smoke-watch stay on fixed approved
installs, updated by the owner by hand.
An adopting project uses the same launcher with paired `framework_repository`
and `framework_runner` settings for public framework reads and exports; see
[Upgrading](quickstart.md#upgrading) for its framework `smoke_agent`, first-install
`initial_commit` and the owner-maintained workflow, guard, gate and rules copies.

After export and before running any candidate code, upgrades read the candidate's
`lifecycle/statuses-version` as bytes. A missing file means version 1; malformed
data refuses that commit. A candidate requiring a higher rules version stays
uninstalled while normal polling continues. Its commit, running commit and required
version are saved separately in the private `status-rules-refusal.json` file in the
versions folder. Every status comment shows the owner instructions in this file,
including after restart, until an upgrade check reads another main commit. An
unreadable advisory file is ignored and does not disable upgrades. The switch
record and installed rules and guard remain unchanged by this version refusal.

The private `<versions folder>/switch` has line-based keys `current`, `previous`,
`pending`, `pending_since`, `pending_starts`, `refused` and `notice`. Both writers
replace it atomically; neither sources it. The launcher writes only before exec;
the service writes only with the poll lock. To retry a refused commit, run:

```sh
python -m lifecycle.service --config /absolute/private/lifecycle.json upgrade-clear <40-hex-commit>
```

This takes the poll lock and refuses while a poll holds it. A clear during launcher
startup may be lost: run it again. Never clear a refusal without investigating the
private check failure. Preserve the switch record and current/previous installs.
A malformed record runs the first install unchanged and disables upgrades with a
status notice. A pending version under `serve` starts a daemon timer at its first
poll and exits with code 70 at the original ten-minute wall-clock deadline unless
confirmation has atomically written the switch record, allowing launchd to restart
the launcher and roll it back even when polls fail or the process sleeps.
See [Upgrading](quickstart.md#upgrading) for confirmation and
rollback limits. The owner installs or loads the upgrade variant by hand. `units.py` refuses upgrade settings.

Before loading either file:

1. Replace every `__PLACEHOLDER__` with an absolute local value, XML-escaping values
   such as `&`. Use the Python executable from your existing environment and the kit
   directory containing `lifecycle/`. Argument array entries preserve spaces.
2. Set private lifecycle config and separate stdout/stderr log files for each agent.
   Create their parent directories with owner-only permissions and protect both
   config and logs. Keep rendered plists and local paths out of source control.
3. Use the existing App/Keychain authentication setup for Runner and Product. Login
   agents do not inherit an interactive shell's environment; never place tokens or
   private keys in a plist. Confirm the configured identities can authenticate in
   that login context. No new dependencies or OS settings are required by the kit.
4. Opt into the heartbeat threshold described above and inspect `status`. Run a
   deliberate watchdog check only when ready for it to assign a real outage issue.

Owner-run installation, after preparing and inspecting those private files:

```sh
plutil -lint "$HOME/Library/LaunchAgents/org.example.agentic-lifecycle.plist"
plutil -lint "$HOME/Library/LaunchAgents/org.example.agentic-lifecycle-watchdog.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/org.example.agentic-lifecycle.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/org.example.agentic-lifecycle-watchdog.plist"
```

The serve template uses `RunAtLoad` and `KeepAlive` to start at login and restart after
exit, with throttling to avoid a tight crash loop. The watchdog is a separate short
command with `RunAtLoad` and `StartInterval` (60 seconds). Both are login agents,
so they require a logged-in owner; neither is a system daemon. Inspect their private
logs and use `status` to verify polling. Do not run another coordinator on the same
state root; the lifetime lock rejects a concurrent `serve` command.

Owner-run uninstall (unload the watchdog first to avoid alerts for an intentional stop):

```sh
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/org.example.agentic-lifecycle-watchdog.plist"
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/org.example.agentic-lifecycle.plist"
rm "$HOME/Library/LaunchAgents/org.example.agentic-lifecycle-watchdog.plist"
rm "$HOME/Library/LaunchAgents/org.example.agentic-lifecycle.plist"
```

Retain private state and logs for reconciliation. On Linux and WSL2 use the
[systemd user units](../INSTALL.md#linux-user-units). The ordinary serve unit
restarts on failure. The upgrade variant replaces it under the same name and
also restarts after a successful switch exits 0. Both variants wait 30 seconds
between starts on automatic restart. The launcher retains the three-start and
ten-minute rollback limits. Leave the watchdog and optional smoke timer on fixed
approved installs. Measure the watchdog's awake schedule on the target before
choosing the alert threshold.

After an owner merges a reviewed PR, a story stopped at `needs-owner` for
`owner_merge_required` becomes `merged`. Both the workflow and the service verify
the linked PR is merged and its head matches a trusted successful task review;
other stop reasons remain for owner reconciliation. The service backfills closed
stories on its next poll and uses the existing guarded cleanup path. Local
`status` reports removed worktrees and continuation references as counts only.
Rejected queued transitions comment on the issue and fail the workflow instead
of silently discarding the transition. Merge records grant neither approval nor
acceptance.

New owner-merge stop records include the PR number for direct lookup. Lookup results,
including completed closed-PR scans for older records without a PR number, are cached
in private state by issue, update time and stop record. Unchanged unverified issues
are not queried for PRs again;
issue updates or a new stop allow a fresh scan. Read failures remain retryable,
and a verified candidate is retained before writes for recovery without rescanning.
Cached candidates still require fresh merge-authority verification before writes.

App installation tokens are reused in process memory per repository, App, role
and permission set until five minutes before expiry. Tokens are never cached on
disk or shared across processes. A 401, or an authenticated git failure, invalidates
the rejected token; the affected client refreshes on its next request. All token
consumers, including standalone runner imports, share the same locked cache.

### Stop notice identity

Runner stop records are keyed by issue, lifecycle event and code; Product requests
before approval keep their own record keys. Manual stops use the stop label event.
Delivery evidence (PR link, reviewed head and optional smoke result) is rendered in
the stop record's notice at send time. Approval rejections retain their existing
notices. An owner stop is always noticed, even when the previous label remains.

The runner adds the new status before removing the old one. Before restoring
a mismatch, the guard waits one second, then reads the events and issue again
and works out the last permitted status from the fresh history. If the latest
status addition was a permitted runner change and only that status remains,
the guard leaves it alone without a comment. It still restores and explains
unauthorized changes and persistent conflicts. If either read fails, the guard
run fails without restoring from the earlier snapshot.

Restorations with exactly job `guard`, kind `guard` and reason
`invalid_status_change` are excluded by `records()` from status, dispatch ownership
and owner-merge evidence, including the 25 older parseable restoration records.
`label-stop` records retain their existing behavior. A later guard recognizes a
restoration only through an unedited workflow-authored data block naming the exact
restored label event. If that event cannot be read back, no event is claimed and a
later run may add one notice. Product and workflow stops without a matching recent
record still receive a notice; a lost producer comment retried later may duplicate it.

New minor follow-ups include their finding's severity, criterion and detail above
the follow-up marker. New review notices show at most ten current findings and an
“and N more” line when needed. Text is filtered through `public_quote` (100
characters for criteria, 600 for details) at send time; findings already shown in
stop details are not repeated. Supplemental prose fits within GitHub's 65,536
character comment limit without changing the record data block or metadata.

A reviewed worktree changed during required checks stops with
`checks_worktree_changed` (“Needs a fix”) in the job, receipt, lifecycle notice and
stand-up; smoke category validation recognizes the same registered code. Its
public text asks the owner to re-approve to build again. Private verification
retains `reviewed_worktree_changed` and `source_unchanged=False`; this work cannot
be continued, and no reviewer is dispatched or interrupted check replayed.

### Continuing and restarting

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
`status:merged` to finish. The old delivery loop ends permanently without
another notice; the PR and auto-merge setting stay as they are. A merge may first
produce a public "blocked → merged was rejected" comment and one failing lifecycle
check; adding `status:merged` finishes the story. Auto-merge may still merge it
by itself.


## Waiting on agent sign-in or usage limits

Set `system_retry_minutes` in the private lifecycle config, or in a single config
without `policy_file`. It defaults to `[5, 20, 60]`; `[]` disables automatic
retries. Configure zero to five integer delays from 1 to 1,440 minutes. The attempt
count spans both codes and every phase in one job. Each delay starts when that
failure is saved, using the service poll clock. The first poll at or after the saved
`not_before` runs the same phase. Changing the schedule changes status-comment
content and follows the usual edit limit.

The service keeps polling and updating its heartbeat while a job waits. Its pinned
status comment shows `#N: waiting on the system (<code>), retry k of N no earlier
than YYYY-MM-DD HH:MM UTC`. The stand-up does not call that wait stale or in need
of attention. Waiting claims remain active and prevent upgrades. No new claim or
running-state lifecycle record is published for a retry.

Before considering any new claim, the service cancels waiting jobs whose admission
changed. A changed story body ends with the held code and normal saved-work stop.
A close, newer owner approval, or other label outside running states ends locally
without a stop record or saved continuation head. An owner's `status:draft`
withdrawal instead saves eligible waiting work and publishes `owner_withdrew`
with continuation, as below. Normal closed-story cleanup still runs. A later
claim can use older verified saved work, or starts fresh; a locally cancelled
attempt's unpublished work is deliberately excluded.

## Approved-story queue

By default one story per repository runs at a time. Approved `priority:high` stories
go first, then current owner approval order; a re-approval takes a new position.
Priority is trusted only when its latest add/remove event came from the owner or
Product, and never bypasses approval, dependencies or the occupied slot.

Write dependencies in `## Dependencies` or `### Dependencies`, on the first
`Depends on` line. Before its first full stop, use only positive `#N` references
separated by `, `, ` and ` or `, and `. For example:

```markdown
## Dependencies
Depends on #12 and #15. Additional explanation goes here.
```

`Depends on nothing.` or no such line means no dependencies. The approved claim
freezes this text. Merged/accepted status, a verified merge record, or a completed
close by the owner releases a dependency. A non-owner or not-planned close does
not. Bad references (including pull requests, unknown issues, self-references and
cycles) and closed-unmerged dependencies stop with `dependency_closed_unmerged`,
without an upgrade-blocking claim error. Reconcile the named dependency or fix
the line and re-approve. The service does not retry these decisions.

At the default limit of 1, a story keeps the slot through its open PR, including a retired delivery waiting
for owner merge. Closing/merging that PR, closing the issue, or stopping without
an open PR frees it. An explicitly scheduled automatic retry retains the slot;
same-story re-approvals and continuations do not wait for themselves. Already
dispatched stories continue normally.

To build independent stories together, set `"max_parallel_stories": 2` in the
private lifecycle configuration before starting the service. Use an integer
from 1 to 32. Above 1, the service keeps polling during builds, tests and
reviews. Each job uses its own worktree, branch, runner state and child process.
The supervisor's shared and heavy limits still apply to each build.
While a parallel service or a build it left behind is running, `run-once` and
`enqueue-only` refuse to dispatch against the same state. You can still run `status`.

Before approval, add one line to each story that can run alongside others.

```markdown
**Files:** src/parser.py, tests/parser/
```

Use comma-separated repository-relative paths with letters, numbers, dots,
hyphens, underscores and slashes. Folders include
their descendants. The queue compares the approved lists, ignoring case,
redundant slashes and `.` components. Missing, ambiguous or wildcard lists
make the story run alone. The list describes expected changes and does not
restrict what the builder can edit. An open PR or scheduled retry still
reserves its files but uses no build place while idle. A conflicting story
stays approved. Run `status` to see which issue it is waiting for.
Waiting reserves nothing: a story that must run alone starts when no other
story holds files, so a steady flow of other approvals can delay it. Give it a
`**Files:**` line, or hold the other approvals until it starts.

On SIGINT or SIGTERM the parallel service stops taking work and waits for
its builds to finish. After a service crash, restart with the same private
configuration and state. The service recognizes live builds by their runner
locks. An abandoned running phase still requires reconciliation.
If a build exits before saving progress, the service gives independent
approvals a turn and retries up to twice, even across restarts. After three
empty attempts it blocks that story for the owner to investigate and re-approve.
New approvals that keep every place busy can delay those retries.

Status and stand-up show what each waiting story depends on, rather than calling
it stale. Status may lag one poll. Unchanged waiting adds no dependency requests;
an occupied slot's PR is read once per poll. Waiting does not block a service
upgrade.

### Owner withdrawal

The configured owner withdraws an active story by adding `status:draft`. Only the owner's newest authenticated status label event counts; comment text and Product identities cannot authorize withdrawal. Adding `status:approved` while draft remains is re-approval. Merged and accepted stories cannot be withdrawn.

After an accepted owner withdrawal, canonical state ignores later runner status advancement until the owner's next permitted status action. Workflow actions remain effective, including the PR-close transition to `needs-owner` described below. The guard leaves only draft without a restoration notice. Claimed or queued work is ended; a running agent stops at its next build, check, review or delivery boundary. `CANCEL` remains the only immediate stop. Withdrawal wins over any concurrent phase, service or delivery stop. Progress records stay local, and the work holder posts one `owner_withdrew` notice without a separate delivery reason or transition-rejection comment. Without a claim or running job, nothing is posted.

Eligible work is saved through the existing runner policy and continues through the normal verified continuation path after re-approval. Failed jobs, missing saved heads and failed saves carry no continuation: their notice asks the owner to re-approve to start again. No assignment or save authorization changes. Events are fetched for withdrawal only for draft issues with claims.

An open PR remains open and auto-merge is disabled. If cancellation cannot be confirmed, the notice adds “Auto-merge may still be on. Owner: check the pull request.” above its unchanged record. Re-approving while the PR remains open gives `pr_open_reapproval`. Closing it moves the story to `needs-owner` with `pr_closed_unmerged`; re-approve afterwards to rebuild from saved work. Merging it first produces a draft → merged rejection comment and one failing lifecycle check until the owner adds `status:merged` to attest the finish.
