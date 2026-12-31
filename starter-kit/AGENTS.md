# <PROJECT_NAME>: agent working agreement

## Working agreement

Every coding agent working in this repository follows this agreement. The **owner** decides scope, accepts outcomes and authorises merges. If `features.product_files` is `true` in `.github/agentic-kit.json`, read `docs/product/vision.md`, `docs/product/roadmap.md` and `docs/product/decision-log.md` before starting a task.

## Repository boundaries
- This agreement covers **<OWNER>/<REPOSITORY> only**. Do not create, edit, push, merge, or open or close issues or PRs in any other repository.
- On the local machine, do not edit other projects' folders or worktrees, and do not start, stop or reconfigure their services or scheduled jobs.
- If a task seems to need another repository, stop and ask the owner.

## Source of truth
- The issue is the source of truth. If `features.product_files` is `true` in `.github/agentic-kit.json`, use the product docs with it. Follow the repository when it disagrees with an earlier conversation and say so.
- Work only on stories the owner has approved.
- Copy each story's acceptance criteria into the PR **verbatim**, with their `AC-N` IDs.

## How work is done
- Work on a feature branch and open a PR. Never push to the default branch, and never merge by hand; merges follow **Merge policy**.
- For a lifecycle story, use the story's recorded target branch as the PR base.
- One coherent story per PR. Keep control-critical changes in their own PR, and list risky files first in the description.
- Every behaviour change has tests. Report results exactly as run, with counts; mark anything not run with the reason.
- Build and test commands: `<BUILD_COMMAND>`, `<TEST_COMMAND>`.
- When the local task runner is used, **leave your changes uncommitted**; the runner validates and commits them. Never write to `.git`.

## Assumptions and escalation
- Builders and reviewers stop and ask the owner if a required criterion cannot be met or a choice affects safety, privacy, approvals, data loss or scope, conflicts with an approved decision or the product docs, or would be costly to reverse. All must-ask lists and failed-check stops still apply.
- A story's re-check list stops a build only if a required criterion cannot otherwise be met. **Nice to have** items never stop a build or a review. **Builder notes** guide implementation. File lists are guidance unless the pool uses them to keep stories apart.
- Otherwise the builder picks the simplest option within scope. Report choices, assumptions, optional items left out and each test change with its reason in the PR's `## Assumptions` section. When the runner opens the PR, use the private result's `limitations` field for the reviewer instead.

## Existing tests
- Unless the story forbids it, the builder may update an existing test assertion that the story itself makes wrong. Ask first if it protects approval, the review gate, privacy, isolation, data loss or token permissions and the story does not name that change.
- Remove a test only when the story removes the behaviour it covers. Never delete, skip or weaken a test to make a check pass.
- Reviewers check every changed test in the diff against the story and the builder's reasons.

## Must-ask (stop and ask the owner)
- Changing scope, priorities or anything in `docs/product/`.
- Schema or data migrations; deleting or renaming user-facing features, URLs or data.
- New dependencies, external APIs or paid services.
- Authentication, permissions, credentials or personal data.
- <DOMAIN_SPECIFIC_ITEMS: for example real payments, live orders, messages to real users>
- CI workflows, the review gate or its config, and this file.

## Review
- The author never reviews their own work. An independent reviewer, a fresh session that didn't build it, checks the work against the original issue and the exact head commit. It may use the same model as the author.
- A second reviewer from a different model provider is optional. If you configure one, its PASS is required for domain-critical and control-critical work; if you don't, nothing waits for it. One model reviewing its own kind of work shares its blind spots; a second provider reduces that.
- For lifecycle runner reviews, follow the runner's fixed severity rule in every round. For other reviews, grade findings **P0/P1** (wrong behaviour, missed criterion or safety issue requiring a fix) or **P2** (nonblocking improvement for follow-up).
- At most two correction rounds; then escalate. One disagreement exchange, then technical questions go to the lead engineer and product questions to the owner.
- **Every review finding becomes a test.** A fix for a P0 or P1 finding includes a test that fails without the fix and passes with it, so the lesson is checked on every later story. If a test isn't possible, say why in the PR.

## Merge policy
The owner's advance permission, by the category the trusted `review-gate` check reports:

| Category | Conditions on the current head | Who merges |
| --- | --- | --- |
| Light | Required checks pass | Auto-merge |
| Standard | + independent review PASS | Auto-merge |
| Domain-critical | + a second review from a different model provider, **only if one is configured** | Auto-merge |
| Control-critical | Everything above | **Owner only** |
| Releases | Owner approved the notes | **Owner only** |

If any condition is missing, unclear or negative, leave the PR for the owner. Never bypass checks, dismiss reviews or change branch rules.

## Reporting
End each task with: **what now works; how to run it; tests actually run; assumptions made; limitations; only the owner decisions actually required.**
