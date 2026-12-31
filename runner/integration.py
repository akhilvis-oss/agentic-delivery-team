"""Opt-in standalone delivery, using trusted tool code and repository-scoped identity.

Agent output never selects API endpoints, credentials, merge policy or public prose.
Write intents are durable before transport; uncertain writes require reconciliation.
"""

import base64
import fnmatch
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
import urllib.error
import urllib.request
import urllib.parse

TIERS = ["light", "standard", "domain-critical", "control-critical"]
CHECK_OUTPUT_LIMIT = 4096
RELEASE_PATHS = ["changelog*", "*/changelog*", "releases/*", "*/releases/*",
                 "*release-notes*", "*release_notes*"]
REASONS = {
    "delivery_disabled": "Delivery is off for this repository. Owner: enable delivery in the service configuration, then re-approve to publish the reviewed work.",
    "publication_failed": "Publishing the reviewed commit or pull request failed; reconcile before retrying.",
    "publication_uncertain": "A publication write may have completed; inspect GitHub before retrying.",
    "stale_head": "The pull request or local head changed; a fresh review is required.",
    "pr_evidence_incomplete": "The pull request's review sections from the runner's public evidence are missing, repeated or not public-safe for the tier its changes need. Owner: fix the runner's public evidence, then re-approve to rebuild from the saved work.",
    "requirement_ids_unsupported": "This project's gate rules require requirement IDs, which runner pull requests don't support yet. Owner: set `requirement_ids` to null in the gate rules, then re-approve, or deliver this story by hand.",
    "requirement_ids_invalid": "The story's Requirement IDs section doesn't match this project's gate rules: each criterion needs one line with explicit, allowed IDs. Owner: fix the section, then re-approve.",
    "requirement_ids_missing": "This change needs control-critical review, and this project's gate requires requirement IDs, but the approved story has none. Owner: add a Requirement IDs section mapping each criterion (for example `- AC-1: ID`), then re-approve to rebuild from the saved work.",
    "story_criteria_unreadable": "The story's acceptance criteria can't be read reliably: a code block inside them contains a heading, a `---` line or an AC line, or the AC lines are missing or repeated. Owner: move code samples like that out of Acceptance criteria, then re-approve.",
    "gate_category_higher": "The trusted base rules require a higher review category than declared.",
    "required_check_failed": "A required check failed; inspect the pull request checks before correcting.",
    "merge_conditions_missing": "Merge evidence is missing or contradicted; owner reconciliation is required.",
    "owner_merge_required": "This reviewed pull request needs your merge.",
    "auto_merge_disable_uncertain": "Auto-merge cancellation could not be confirmed; the owner must inspect the pull request.",
}


class EvidenceMissing(ValueError):
    pass


class DraftRefused(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class OwnerMergeRequired(RuntimeError):
    """GitHub definitively refused repository auto-merge; no write occurred."""


class CheckFailure(NamedTuple):
    name: str
    link: str
    output: str = ""
    correctable: bool = False


def smoke_notice(client, cfg, head):
    """Report advisory App results only on the reviewed commit."""
    try:
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            return "Smoke: pending on the reviewed head."
        latest = {}
        rows = (client.smoke_statuses(head) if hasattr(client, "smoke_statuses") else
                client.pages(f"/commits/{head}/statuses"))
        for row in rows:
            context = row.get("context", "")
            if (re.fullmatch(r"smoke/[a-z0-9][a-z0-9_-]{0,79}", context)
                    and row.get("creator", {}).get("login") == cfg["actors"]["runner"]):
                latest.setdefault(context, row.get("state"))
        if latest:
            return "\n".join(context + (": passed" if state == "success" else
                                      ": failed" if state in {"failure", "error"} else ": pending")
                             + " on the reviewed head." for context, state in sorted(latest.items()))
    except Exception:
        pass
    return "Smoke: pending on the reviewed head."


def options(config):
    value = config.get("integration", {"enabled": False})
    if not isinstance(value, dict) or type(value.get("enabled")) is not bool:
        raise ValueError("Integration requires an explicit enabled boolean")
    if type(value.get("smoke_reporting", False)) is not bool:
        raise ValueError("Smoke reporting requires a boolean")
    if not value["enabled"]:
        return None
    if (not config.get("lifecycle_config") or config.get("pool_slot") or config.get("phase_context")
            or value.get("declared_tier") not in TIERS
            or not isinstance(value.get("public_evidence", ""), str)):
        raise ValueError("Standalone lifecycle integration needs a declared tier and public evidence")
    if (not isinstance(value.get("checks_name", "checks"), str)
            or not value.get("checks_name", "checks").strip()):
        raise ValueError("Checks name must be a nonempty string")
    second = value.get("second_reviewer")
    if (not isinstance(value.get("release_paths", []), list)
            or any(not isinstance(p, str) or not p for p in value.get("release_paths", []))):
        raise ValueError("Release paths must be a list of additional patterns")
    if second is not None and (
        not isinstance(second, dict) or set(second) != {"actor", "provider"}
        or not re.fullmatch(r"[A-Za-z0-9-]+(?:\[bot\])?", second["actor"])
        or not re.fullmatch(r"[A-Za-z0-9_-]+", second["provider"])
        or not isinstance(value.get("reviewer_provider"), str)
        or second["provider"] == value["reviewer_provider"]
    ):
        raise ValueError("Invalid second reviewer configuration")
    return value


def load_gate():
    spec = importlib.util.spec_from_file_location(
        "_integration_gate", Path(__file__).resolve().parents[1] / "gate/review_gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


def client_for(core, cfg, config=None):
    integration_enabled = options({} if config is None else config) is not None

    class DeliveryGitHub(core.GitHub):
        def smoke_statuses(self, head):
            # Delivery tokens deliberately lack commit-status authority. Reuse
            # the harness's isolated status-only scope for this advisory read.
            return core.app_client(cfg, status_only=True).pages(
                f"/commits/{head}/statuses")

        def write_allowed(self, method, path):
            return super().write_allowed(method, path) or (
                method == "POST" and bool(re.fullmatch(r"/pulls(?:/[1-9]\d*/reviews)?", path))) or (
                method == "PUT" and bool(re.fullmatch(r"/pulls/[1-9]\d*/merge", path))) or (
                integration_enabled and method == "PATCH" and bool(re.fullmatch(r"/pulls/[1-9]\d*", path)))

        def enable_auto_merge(self, pr):
            return self.auto_merge(pr, True)

        def disable_auto_merge(self, pr):
            return self.auto_merge(pr, False)

        def auto_merge(self, pr, enable):
            self.ensure_actor()
            mutation = "enablePullRequestAutoMerge" if enable else "disablePullRequestAutoMerge"
            query = ("mutation($id:ID!){" + mutation + "(input:{pullRequestId:$id"
                     + (",mergeMethod:MERGE" if enable else "") + "}){pullRequest{id}}}")
            req = urllib.request.Request(
                "https://api.github.com/graphql", method="POST",
                data=json.dumps({"query": query, "variables": {"id": pr["node_id"]}}).encode(),
                headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            try:
                with self.opener.open(req, timeout=30) as response:
                    result = json.loads(response.read())
                errors = result.get("errors", [])
                if enable and errors and all(
                    e.get("type") in {"UNPROCESSABLE", "FORBIDDEN"}
                    and re.search(
                        r"auto[ -]?merge (?:is )?(?:not allowed|disabled|not enabled) "
                        r"(?:for|on|in) (?:this |the )?repository"
                        r"|repository (?:does not allow|has disabled) auto[ -]?merge",
                        e.get("message", ""), re.I)
                    for e in errors
                ):
                    raise OwnerMergeRequired()
                if enable and errors and all(e.get("type") == "UNPROCESSABLE"
                                  and "clean status" in e.get("message", "").lower() for e in errors):
                    return False
                if result.get("errors") or not result.get("data", {}).get(mutation):
                    raise core.Unavailable("Auto-merge rejected")
                return True
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    self.invalidate_app_token()
                raise core.Uncertain("Auto-merge outcome unknown") from None
            except (OSError, ValueError):
                raise core.Uncertain("Auto-merge outcome unknown") from None

        def push(self, runner, config, head, *, previous_head=None):
            self.ensure_actor()
            # Never use origin, a credential helper, user config, hooks or the
            # source repository's executable config for an authenticated push.
            # The independent disposable copy has no remote or includes.
            with tempfile.TemporaryDirectory(prefix="delivery-", dir=config["state_dir"]) as scratch:
                checkout = runner.verification_copy(config, head, Path(scratch))
                ref = "refs/heads/" + config["branch"]
                lease = []
                if previous_head is not None:
                    # A lease closes the race with other pushes (including a
                    # deletion or rewind). It may only publish a fast-forward.
                    if head == previous_head:
                        raise ValueError("Correction must have a new head")
                    runner.trusted_git({**config, "worktree": str(checkout), "agent": {}},
                                       "merge-base", "--is-ancestor", previous_head, head,
                                       extra_env={"GIT_NO_REPLACE_OBJECTS": "1"})
                    lease = ["--force-with-lease=" + ref + ":" + previous_head]
                env = {k: v for k, v in os.environ.items() if k in {"PATH", "SYSTEMROOT", "LANG"}}
                auth = base64.b64encode(("x-access-token:" + self.token).encode()).decode()
                env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                           HOME=scratch, XDG_CONFIG_HOME=scratch,
                           GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1",
                           GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                           GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + auth)
                try:
                    subprocess.run(
                        ["git", "-C", str(checkout), "-c", "credential.helper=",
                         "-c", "core.hooksPath=" + os.devnull, "-c", "http.followRedirects=false",
                         "push", "--porcelain", *lease, "https://github.com/" + cfg["repository"] + ".git",
                         head + ":" + ref],
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=120)
                except (OSError, subprocess.SubprocessError):
                    self.invalidate_app_token()
                    raise

    return (DeliveryGitHub(cfg, integration_enabled=True) if integration_enabled
            else DeliveryGitHub(cfg))


def reviewed(runner, config, job):
    head = job.get("head_commit")
    history = job.get("review_history", [])
    tests = job.get("verification_runs", [])
    recorded_review = dict(history[-1]["result"]) if history else None
    # Lifecycle policy promotes P2-only rework to acceptance. Compare the
    # effective verdict without changing the original independent review record;
    # every other field must still match the reviewed evidence exactly.
    if (recorded_review and recorded_review.get("status") == "needs_changes"
            and recorded_review.get("findings")
            and all(f["severity"] == "P2" for f in recorded_review["findings"])):
        recorded_review["status"] = "ready_for_integration"
    if (job["assignment"]["kind"] != "work" or not runner.SHA.fullmatch(head or "")
            or not job["assignment"].get("lifecycle")
            or job["assignment"]["lifecycle"]["issue"] != job.get("github_number")
            or job.get("reviewed_head") != head or not history
            or history[-1].get("head") != head
            or history[-1].get("session") != job.get("review_session")
            or not job.get("review_session")
            or recorded_review != job.get("review")
            or job["review"]["status"] != "ready_for_integration"
            or any(f["severity"] in {"P0", "P1"} for f in job["review"]["findings"])
            or not tests or tests[-1]["head"] != head or tests[-1]["status"] != "passed"
            or not any(c["state"] == "committed" and c["commit_sha"] == head
                       and c["committed_by"] == "runner" for c in job.get("runner_commits", []))):
        raise EvidenceMissing("Missing exact-head independent review and required-test evidence")
    runner.verify_assignment(config, job)
    try:
        runner.ensure_reviewable(config, job)
    except RuntimeError:
        raise ValueError("Reviewed checkout changed") from None


def story_headings(text, title):
    return re.finditer(r"^(#{2,3})[ \t]+" + re.escape(title) + r"[ \t]*\r?$",
                       text, re.M | re.I)


def story_boundary(heading):
    return re.compile(r"(?m)^#{1," + str(len(heading[1])) + r"}[ \t]+|^---[ \t]*\r?$")


def story_section(text, title, *, trim=True):
    """Read a story section through the next peer/higher heading or separator.

    Issue forms use level-three headings; product stories use level two.
    Horizontal whitespace and an optional CR keep LF and CRLF boundaries alike.
    """
    heading = next(story_headings(text, title), None)
    if not heading:
        return None
    following = story_boundary(heading).search(text, heading.end())
    section = text[heading.end():following.start() if following else len(text)]
    return section.strip() if trim else section


CRITERION_LINE = re.compile(r"(?m)^- (AC-[1-9]\d*):")


def criteria(text, *, fences=None):
    # Preserve every criterion byte, including continuation lines. The immutable
    # owner-approved story, never a worker paraphrase, is the sole source.
    visible, unclosed = story_without_fences(text) if fences is None else fences
    unreadable = DraftRefused("story_criteria_unreadable")
    if any(visible[heading.start()] != "#" for heading in story_headings(text, "Acceptance criteria")):
        raise unreadable
    heading = next(story_headings(visible, "Acceptance criteria"), None)
    first = CRITERION_LINE.search(text) if heading is None else heading
    if first is None:
        raise unreadable
    start = first.start() if heading is None else heading.end()
    boundary = re.compile(r"(?m)^##? |^---\s*$") if heading is None else story_boundary(heading)
    following = boundary.search(visible, start)
    end = following.start() if following else len(text)
    if (unclosed is not None and start <= unclosed < end
            or any(visible[row.start()] != text[row.start()]
                   for pattern in (boundary, CRITERION_LINE)
                   for row in pattern.finditer(text, start, end))):
        raise unreadable
    source = text[start:end].strip()
    match = CRITERION_LINE.search(source)
    if not match:
        raise unreadable
    block = source[match.start():].rstrip()
    ids = CRITERION_LINE.findall(block)
    if len(ids) != len(set(ids)):
        raise unreadable
    return block, ids


def story_tier(text):
    section = story_section(text, "Review tier")
    return None if section is None else next(
        (line.strip().lower() for line in section.splitlines() if line.strip()), "")


def story_without_fences(text):
    """Return the masked text and the offset of an unclosed fence, if any."""
    visible, fence, opened_at = [], "", None
    for physical_line in re.finditer(r"(?m)^.*$", text):
        line = physical_line[0]
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            opened_at = physical_line.start()
        else:
            visible.append(line)
            continue
        visible.append(re.sub(r"[^\r\n]", " ", line))
    return "\n".join(visible), opened_at if fence else None


def requirement_ranges(gate, rules):
    # A pattern can load successfully but fail inside the gate's expressions.
    gate.requirement_ids("", rules)
    pattern = rules["requirement_ids"]["pattern"]
    return re.compile(rf"(?:{pattern})\s*(?:\.\.|[-–])\s*(?:(?:{pattern})|\d+)")


def requirement_mapping(visible, gate, rules, ranges, criteria_ids):
    headings = list(story_headings(visible, "Requirement IDs"))
    if not headings:
        return None
    ac_heading = next(story_headings(visible, "Acceptance criteria"), None)
    invalid = DraftRefused("requirement_ids_invalid")
    if len(headings) != 1 or not ac_heading or headings[0][1] != ac_heading[1]:
        raise invalid
    settings = rules["requirement_ids"]
    allowed = None if settings.get("allowed") is None else set(settings["allowed"])
    mapping = {}
    section = story_section(visible, "Requirement IDs", trim=False)
    # Preserve Unicode whitespace in IDs until validation. Only LF and CRLF end rows.
    for line in re.split(r"\r?\n", section):
        if not line.startswith("- "):
            continue
        match = re.fullmatch(r"- (AC-[1-9]\d*):[ \t]*(.*)", line)
        if not match or match[1] not in criteria_ids or match[1] in mapping:
            raise invalid
        ids = re.split(r"[ ,]+", match[2].strip(" ,"))
        if (ranges.search(match[2])
                or any(re.search(r"[|`\s]", item) or gate.requirement_ids(item, rules) != {item}
                       or (allowed is not None and item not in allowed) for item in ids)):
            raise invalid
        mapping[match[1]] = ids
    if mapping.keys() != set(criteria_ids):
        raise invalid
    return mapping


def without_closing_keywords(text):
    return re.sub(
        r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)(?::\s*|\s+)"
        r"(?=(?:#[1-9]\d*|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9]\d*|"
        r"https?://github\.com/[^/\s]+/[^/\s]+/issues/[1-9]\d*))",
        "[keyword removed] ", text, flags=re.I)


def body_for(runner, config, job, cfg, opts, receipt_url, *, invalid_story_tier=False,
             requirements=None, story_criteria=None):
    story = job["assignment"]["task_text"]
    original, ids = criteria(story) if story_criteria is None else story_criteria
    decisions = story_section(story, "Owner decisions")
    original = without_closing_keywords(original)
    if decisions:
        decisions = without_closing_keywords(decisions)
    quoted_decisions = ("\n".join("> " + line for line in decisions.splitlines())
                        if decisions and decisions != "_No response_"
                        else "None in the approved story.")
    head = job["head_commit"]
    receipt = runner.public_receipt(runner.read(
        Path(config["state_dir"]) / "receipts" / (job["id"] + ".json")))
    # The evidence link contains only the runner's fixed summaries and SHA/count
    # metadata. Raw argv, output, paths and agent prose stay private.
    counts = [r.get("reported_counts") for r in job["verification_runs"][-1].get("results", [])]
    tier_note = ("An invalid story review tier was ignored.\n" if invalid_story_tier else "")
    body = (f"## Review tier\nTier: {opts['declared_tier']}\n{tier_note}\n"
            f"## Maker summary\nMaker context: runner job {job['id']}\n"
            f"Closes #{job['github_number']}\n\n"
            f"## Test evidence\nTested head: {head}\n"
            f"Runner required checks: PASS. Reported counts: {json.dumps(counts)}\n"
            f"Sanitized receipt: {receipt_url}\n```json\n{json.dumps(receipt, indent=2)}\n```\n\n"
            "## Assumptions\nThe reviewer receives the builder's private result with any "
            "assumptions, choices, optional omissions and reasons for test changes.\n\n"
            f"## Original acceptance criteria\nIssue: https://github.com/{cfg['repository']}/issues/"
            f"{job['github_number']}\n{original}\n\n"
            f"## Owner decisions\n{quoted_decisions}\n\n"
            "## Acceptance evidence\n| Criterion | Evidence | Result |\n| --- | --- | --- |\n")
    body += "".join(f"| {ac} | {receipt_url}; fresh review {job['review_session']} | PASS: reviewed on {head} |\n"
                    for ac in ids)
    if opts["declared_tier"] == "control-critical":
        id_column = "| Requirement IDs " if requirements else ""
        id_separator = "| --- " if requirements else ""
        if requirements:
            declared = dict.fromkeys(item for ac in ids for item in requirements[ac])
            body += "\n## Requirement IDs\n" + ", ".join(declared) + "\n"
        body += ("\n## Acceptance and evidence matrix\n"
                 f"| Criterion {id_column}| Changed paths | Commands and results | Evidence link | Maker state | Checker verdict |\n"
                 f"| --- {id_separator}| --- | --- | --- | --- | --- |\n")
        for ac in ids:
            mapped = f"| {', '.join(requirements[ac])} " if requirements else ""
            body += f"| {ac} {mapped}| Reviewed commit diff | Runner checks PASS | {receipt_url} | VERIFIED | PENDING |\n"
        body += "\n## Independent Checker\nVerdict: PENDING\n"
    return body + "\n" + opts.get("public_evidence", "")


def draft(runner, config, job, cfg, opts, client, receipt_url, *, saved=None):
    """Choose once from target rules, then validate fixed public evidence.

    After pushing, persisted drafts keep their original rules and tier.
    Existing deliveries without a draft retain their original configured tier.
    """
    from lifecycle.core import base_branch

    story = job["assignment"]["task_text"]
    fences = story_without_fences(story)
    story_criteria = criteria(story, fences=fences)
    gate = load_gate()
    target = base_branch(cfg, saved=job["assignment"])
    if saved is None:
        try:
            branch = client.request("GET", "/branches/" + urllib.parse.quote(target, safe=""))
            target_sha = branch["commit"]["sha"]
            if not runner.SHA.fullmatch(target_sha):
                raise ValueError("Invalid target head")
            rules = trusted_rules(client, cfg, target_sha, gate)
            paths = runner.git(config, "diff", "--no-renames", "--name-only", "-z",
                               job.get("review_base") or job["base_commit"], job["head_commit"]).split("\0")
            if paths and paths[-1] == "":
                paths.pop()
            minimum, _, _ = gate.required_tiers(paths, rules)
        except Exception:
            raise DraftRefused("publication_failed") from None
        value = story_tier(story)
        invalid = value is not None and value not in TIERS
        tier = max([opts["declared_tier"], minimum, *([value] if value in TIERS else [])],
                   key=TIERS.index)
        saved = {"chosen_tier": tier, "invalid_story_tier": invalid,
                 "target_sha": target_sha, "rules": rules, "changed_files": paths}
    requirements = None
    if saved["chosen_tier"] == "control-critical" and saved["rules"].get("requirement_ids") is not None:
        rules = saved["rules"]
        try:
            ranges = requirement_ranges(gate, rules)
        except Exception:
            raise DraftRefused("publication_failed") from None
        requirements = requirement_mapping(fences[0], gate, rules, ranges, story_criteria[1])
        if requirements is None:
            raise DraftRefused("requirement_ids_missing")
    body = body_for(runner, config, job, cfg, {**opts, "declared_tier": saved["chosen_tier"]},
                    receipt_url, invalid_story_tier=saved["invalid_story_tier"],
                    requirements=requirements, story_criteria=story_criteria)
    errors = gate.validate({"body": body, "head": {"sha": job["head_commit"]},
                            "base": {"ref": target}},
                           saved["changed_files"], saved["rules"])
    from lifecycle.private_content import scan_text
    findings = list(scan_text(body))
    if errors or findings:
        for error in errors:
            print("PR evidence: " + error, file=sys.stderr)
        for number, finding in findings:
            print(f"PR evidence: private-content finding at line {number}: {finding}", file=sys.stderr)
        raise DraftRefused("pr_evidence_incomplete")
    return saved, body


# Seconds between reads while a pushed head isn't visible yet, 10 in all.
PUSH_READ_DELAYS = (0.5, 0.5, 1, 1, 2, 2, 3)


def snapshot(pr):
    return {"head": pr["head"]["sha"], "body": pr.get("body"), "base": pr["base"].get("sha"),
            "state": pr["state"], "title": pr.get("title"), "draft": pr.get("draft"),
            "auto_merge": pr.get("auto_merge"), "updated": pr.get("updated_at"), "changed_files": pr.get("changed_files")}


def release_work(runner, config, job, opts):
    paths = runner.git(config, "diff", "--no-renames", "--name-only", "-z",
                       job.get("review_base") or job["base_commit"], job["head_commit"]).split("\0")
    if paths and paths[-1] == "":
        paths.pop()
    return opts.get("release", False) or any(
        fnmatch.fnmatchcase(path.lower(), pattern.lower())
        for path in paths if path for pattern in RELEASE_PATHS + opts.get("release_paths", []))


def bound_pr(client, cfg, config, job, delivery, *, expected=None):
    from lifecycle.core import base_branch

    pr = client.request("GET", f"/pulls/{delivery['pr']}")
    actual = snapshot(pr)
    if expected is not None and pr.get("merged"):
        raise ValueError("PR merged")
    expected = expected or {"head": job["reviewed_head"], "body": delivery["body"]}
    if (pr["number"] != delivery["pr"]
            or delivery.get("node_id") is not None and pr.get("node_id") != delivery["node_id"]
            or any(actual[k] != v for k, v in expected.items())
            or pr["head"]["ref"] != config["branch"]
            or pr["head"]["repo"]["full_name"] != cfg["repository"]
            or pr["base"]["repo"]["full_name"] != cfg["repository"]
            or pr["base"]["ref"] != base_branch(cfg, saved=job.get("assignment", {}))):
        raise ValueError("PR binding changed")
    return pr


def load_rules(raw, gate):
    with tempfile.TemporaryDirectory(prefix="trusted-gate-") as scratch:
        config_path = Path(scratch) / "review-gate.json"
        config_path.write_bytes(raw)
        return gate.load_config(config_path)


def trusted_rules(client, cfg, target_sha, gate):
    # Config comes from the immutable target BASE, never the story checkout.
    encoded = client.request("GET", "/contents/.github/review-gate.json?ref=" + target_sha)
    rules = load_rules(base64.b64decode(encoded["content"], validate=False), gate)
    if rules["repo_url"] != "https://github.com/" + cfg["repository"] or rules["tiers"]["order"] != TIERS:
        raise ValueError("Unsupported trusted rules")
    return rules


def category(client, cfg, pr, gate):
    rules = trusted_rules(client, cfg, pr["base"]["sha"], gate)
    def api(path):
        prefix = "/repos/" + cfg["repository"]
        if not path.startswith(prefix + "/"):
            raise ValueError("Foreign API path")
        return client.request("GET", path[len(prefix):])
    errors, receipt = gate.evaluate(
        {"repository": {"full_name": cfg["repository"]}, "pull_request": pr}, api, rules)
    return errors, receipt["minimum_tier"]


def check_link(cfg, pr, check_id):
    return (f"https://github.com/{cfg['repository']}/pull/{pr['number']}"
            f"/checks?check_run_id={check_id}")


def required_test(core, cfg, client, pr, opts):
    head, name = pr["head"]["sha"], opts.get("checks_name", "checks")
    runs = []
    # Use complete, paginated collections; unknown or duplicate identities stop.
    for page in range(1, 1001):
        result = client.request("GET", f"/commits/{pr['head']['sha']}/check-runs?per_page=100&page={page}")
        runs.extend(result["check_runs"])
        if len(result["check_runs"]) < 100:
            break
    if len(runs) != result["total_count"] or len({r['id'] for r in runs}) != len(runs):
        return "merge_conditions_missing"
    # Only trusted Actions checks from the configured workflow count. A matching
    # check name from an App or another workflow cannot authorize a merge.
    workflow_path = opts.get("checks_workflow", ".github/workflows/ci.yml")
    endpoint = "/actions/workflows/" + urllib.parse.quote(Path(workflow_path).name)
    workflow = client.request("GET", endpoint)
    if workflow["path"] != workflow_path:
        return "merge_conditions_missing"

    def matches(run):
        return (run["workflow_id"] == workflow["id"] and run["event"] == "pull_request"
                and run["head_sha"] == head and any(p["number"] == pr["number"] and p["head"]["sha"] == head
                                                   for p in run.get("pull_requests", [])))

    prefix = f"https://github.com/{cfg['repository']}/actions/runs/"
    checks = [row for row in runs if row["name"] == name]
    # Other jobs can identify the run even if the configured test never started.
    candidates = {}
    for check in checks or runs:
        match = re.fullmatch(re.escape(prefix) + r"([1-9]\d*)/job/[1-9]\d*", check.get("details_url") or "")
        if (match and check.get("app", {}).get("slug") == "github-actions"
                and type(check["id"]) is int and check["id"] > 0 and check.get("head_sha") == head):
            run = client.request("GET", "/actions/runs/" + match[1])
            if matches(run):
                candidates[int(match[1])] = run
                continue
        if checks:
            return "merge_conditions_missing"
    if not checks:
        if not candidates:
            # A cancelled workflow may have produced no jobs at all.
            try:
                result = client.request("GET", f"{endpoint}/runs?event=pull_request&head_sha={head}&per_page=100")
            except core.Unavailable:
                return "pending"
            candidates = {r["id"]: r for r in result["workflow_runs"] if matches(r)}
        latest = max(candidates, default=None)
        if type(latest) is int and latest > 0 and candidates[latest].get("status") == "completed":
            return CheckFailure(name, prefix + str(latest))
        return "pending"
    latest = max(checks, key=lambda r: r["id"])
    if latest["status"] != "completed":
        return "pending"
    if latest.get("conclusion") == "success":
        return "pass"
    failed = latest.get("conclusion") == "failure"
    output = latest.get("output") if failed else None
    text = "\n".join(output[k][:CHECK_OUTPUT_LIMIT] for k in ("title", "summary", "text")
                     if isinstance(output.get(k), str) and output[k]) if isinstance(output, dict) else ""
    return CheckFailure(name, check_link(cfg, pr, latest["id"]), text[:CHECK_OUTPUT_LIMIT], failed)


def merge_evidence(core, cfg, client, pr, opts, job, owner_only=False):
    tests = required_test(core, cfg, client, pr, opts)
    failure = {}
    gate = core.trusted_gate(cfg, client, pr, strict_snapshot=True, failure=failure)
    correction = job["integration"].get("test_correction")
    if isinstance(tests, CheckFailure) and (not tests.correctable or correction):
        return tests
    if gate == "fail":
        return CheckFailure("review-gate", check_link(cfg, pr, failure["id"]))
    if tests != "pass":
        return tests
    if gate != "pass":
        if owner_only and not correction:
            return "owner_merge_required"
        return "pending"
    if owner_only:
        return "pass"
    reviews = client.pages(f"/pulls/{pr['number']}/reviews")
    comments = client.comments(pr["number"])
    if any(r.get("state") in {"CHANGES_REQUESTED", "PENDING"} for r in reviews):
        return "merge_conditions_missing"
    trusted = {cfg["actors"].get(role) for role in ("owner", "runner", "product")} - {None}
    second = opts.get("second_reviewer")
    if second:
        trusted.add(second["actor"])
    if any((c.get("user") or {}).get("login") in trusted
           and re.match(r"(?:Checker|Second review): (?:CHANGES REQUIRED|BLOCKED)", c.get("body") or "")
           for c in [*comments, *reviews]):
        return "merge_conditions_missing"
    if not any(r.get("state") in {"COMMENTED", "APPROVED"}
               and r.get("commit_id") == job["reviewed_head"]
               and (r.get("user") or {}).get("login") == cfg["actors"]["runner"]
               and (r.get("body") or "").startswith("Checker: PASS\n")
               and ("Reviewer session: " + job["review_session"]) in r["body"] for r in reviews):
        return "merge_conditions_missing"
    if opts["declared_tier"] == "domain-critical" and second:
        if not any((r.get("user") or {}).get("login") == second["actor"]
                   and r.get("state") in {"COMMENTED", "APPROVED"}
                   and r.get("commit_id") == job["reviewed_head"]
                   and (r.get("body") or "").startswith("Second review: PASS\n")
                   and ("Provider: " + second["provider"]) in r["body"] for r in reviews):
            return "pending"
    if (pr.get("draft") or pr.get("mergeable") is not True
            or pr.get("mergeable_state") not in {"clean", "unstable"}):
        return "pending"
    return "pass"


def disable_withdrawn_merge(runner, config, path, job, client=None):
    delivery = job.get("integration", {})
    if not delivery.get("pr") or job.get("withdrawal_merge_checked"):
        return
    # Save an attempt before a mutation: recovery never blindly repeats it.
    if job.get("withdrawal_merge_attempted"):
        job["withdrawal_auto_merge_uncertain"] = True
        return
    job["withdrawal_merge_attempted"] = True
    runner.save(path, job)
    try:
        core = runner.lifecycle_api()
        cfg = core.load_config(config["lifecycle_config"])
        client = client or client_for(core, cfg, config)
        pr = client.request("GET", f"/pulls/{delivery['pr']}")
        if pr.get("auto_merge") or delivery.get("stage") == "auto_merge_enabled" or delivery.get("intent") == "auto_merge":
            if client.disable_auto_merge(pr) is not True:
                raise core.Uncertain("Auto-merge cancellation unconfirmed")
        job["withdrawal_merge_checked"] = True
    except Exception:
        job["withdrawal_auto_merge_uncertain"] = True
    runner.save(path, job)


def authorize_delivery(core, client, config, job, *, correction=False):
    # Publication and PR corrections require online admission.
    try:
        if (job.get("lifecycle_unsynced")
                or core.admit_phase(config["lifecycle_config"], job) is not True):
            raise EvidenceMissing("Current lifecycle authorization unavailable")
        issue = client.issue(job["github_number"])
    except (ValueError, core.Unavailable):
        raise EvidenceMissing("Current lifecycle authorization unavailable") from None
    allowed = {"pr-open"} if correction else {"in-review", "pr-open"}
    if not job["integration"].get("pr"):
        allowed = {"in-review"}
    if (issue.get("state") != "open" or issue.get("body") != job["assignment"]["task_text"]
            or core.state(issue) not in allowed):
        raise EvidenceMissing("Current lifecycle authorization changed")
    return core.state(issue)


def check_correction_dispatch(runner, cfg, config, job):
    delivery = job["integration"]
    if runner.digest(options(config)) != delivery.get("options_sha256"):
        raise EvidenceMissing("Delivery settings changed")
    core = runner.lifecycle_api()
    client = client_for(core, cfg, config)
    authorize_delivery(core, client, config, job, correction=True)
    bound_pr(client, cfg, config, job, delivery, expected=delivery["test_correction"]["source"])


def advance(runner, config, path, job, client=None):
    if job.get("delivery_retired"):
        return
    opts = options(config)
    if job["status"] != "ready_for_integration":
        return
    if not opts:
        if (config.get("lifecycle_config") and job["assignment"].get("lifecycle")
                and not config.get("pool_slot") and not config.get("phase_context")):
            reason = "delivery_disabled"
            job.update(status="needs_owner", updated_at=runner.now(), blocked_reason={
                "reason_code": reason, "reason": REASONS[reason]})
            runner.save_at_stop(config, path, job, job["head_commit"])
            runner.save_job(config, path, job)
        return
    runner.integration_api()  # Register fixed public reasons before persistence.
    delivery = job.setdefault("integration", {"stage": "new", "draft_pending": True})
    if delivery["stage"] in {"merged", "owner", "blocked"}:
        return
    correction = delivery.get("test_correction")
    core = runner.lifecycle_api()
    try:
        cfg = core.load_config(config["lifecycle_config"])
        target = core.base_branch(cfg, saved=job["assignment"])
        client = client or client_for(core, cfg, config)
    except Exception:
        delivery.update(stage="blocked", reason="publication_failed")
        job.update(status="blocked", updated_at=runner.now(), blocked_reason={
            "reason_code": "publication_failed", "reason": REASONS["publication_failed"]})
        runner.save_at_stop(config, path, job, job["head_commit"])
        runner.save_job(config, path, job)
        return

    def persist():
        job["updated_at"] = runner.now()
        runner.save_job(config, path, job)

    def is_withdrawn():
        binding = job["assignment"].get("lifecycle")
        if not binding:
            return False
        try:
            issue = client.issue(binding["issue"])
            # Legacy/custom delivery transports may delegate event reads to
            # the lifecycle reader. Both paths use authenticated API actors.
            labels = {x["name"] if isinstance(x, dict) else x for x in issue.get("labels", [])}
            if "status:draft" not in labels:
                return False
            reader = client if hasattr(client, "events") else core.GitHub(cfg)
            return core.withdrawal(cfg, reader, issue, binding["event"])
        except Exception:
            # Missing withdrawal evidence grants no new permission. The normal
            # delivery authorization below still fails closed on unavailable reads.
            return False

    def cancel_auto_merge():
        if delivery.get("disable_attempted"):
            return False
        delivery["disable_attempted"] = True
        persist()
        try:
            return client.disable_auto_merge({"node_id": delivery["node_id"]}) is True
        except Exception:
            return False

    def stop(reason, owner=False):
        if is_withdrawn():
            runner.withdrawal_stop(config, path, job, client)
            return
        if (delivery.get("stage") == "auto_merge_enabled" or delivery.get("intent") == "auto_merge"):
            if not cancel_auto_merge():
                reason, owner = "auto_merge_disable_uncertain", True
        delivery.update(stage="owner" if owner else "blocked", reason=reason,
                        smoke_reporting=opts.get("smoke_reporting", False))
        job.update(status="needs_owner" if owner else "blocked", blocked_reason={
            "reason_code": reason, "reason": REASONS[reason]})
        runner.save_at_stop(config, path, job, job["head_commit"])
        persist()
        try:
            client.notify(job["github_number"])
            if delivery.get("pr"):
                client.notify(delivery["pr"])
        except Exception:
            job["lifecycle_unsynced"] = True
            runner.save(path, job)

    def authorize():
        return authorize_delivery(core, client, config, job, correction=bool(correction))

    def write(label, operation):
        if label != "merge_record":
            authorize()
        if delivery.get("intent"):
            raise core.Uncertain("Unreconciled write intent")
        delivery["intent"] = label
        persist()
        value = operation()
        delivery.pop("intent")
        return value

    def read_pr(expected=None):
        return bound_pr(client, cfg, config, job, delivery, expected=expected)

    def failed_check(failure, pr, allow_correction):
        auto = delivery["stage"] == "auto_merge_enabled"
        delivery["check_failure"] = {"name": failure.name, "link": failure.link}
        if (not allow_correction or not failure.correctable or correction or pr.get("auto_merge") and not auto
                or job["round"] >= runner.max_attempts(config, job["assignment"], cfg)):
            stop("required_check_failed", True)
            return
        fresh = read_pr(snapshot(pr))
        if authorize() != "pr-open":
            # Only the workflow can open the issue for correction.
            if auto:
                stop("required_check_failed", True)
            else:
                delivery.pop("check_failure")
            return
        if auto:
            if not cancel_auto_merge():
                stop("auto_merge_disable_uncertain", True)
                return
            delivery["stage"] = "checking"
            delivery.pop("disable_attempted")
            expected = {**snapshot(pr), "auto_merge": None}
            expected.pop("updated")
            fresh = read_pr(expected)
        # Consume the retry and queue the next round in one durable write.
        delivery.update(stage="new", draft_pending=True, test_correction={
            "round": job["round"] + 1, "source": snapshot(fresh),
            "check": {**delivery.pop("check_failure"), "output": failure.output},
        })
        for field in ("worker", "review", "reviewed_head", "review_session", "disagreement"):
            job.pop(field, None)
        job["status"] = "queued"
        persist()

    try:
        if is_withdrawn():
            runner.withdrawal_stop(config, path, job, client)
            return
        reviewed(runner, config, job)
        if delivery.get("disable_attempted"):
            stop("auto_merge_disable_uncertain", True)
            return
        second = opts.get("second_reviewer")
        if second and second["actor"] in {cfg["actors"]["runner"], cfg["actors"]["owner"]}:
            stop("merge_conditions_missing", True)
            return
        intent = delivery.get("intent")
        if intent and not (correction and (delivery["stage"], intent) in {
                ("receipted", "edit_pr"), ("correction_edited", "push")}):
            stop("publication_uncertain")
            return
        policy_hash = runner.digest(opts)
        if delivery["stage"] == "new" and not delivery.get("options_sha256"):
            delivery["options_sha256"] = policy_hash
            persist()
        if delivery.get("options_sha256") != policy_hash:
            stop("merge_conditions_missing", True)
            return
        if not delivery.get("pr") or (correction and delivery["stage"] in {"new", "receipted", "correction_edited"}):
            authorize()
        if correction and job["reviewed_head"] == correction["source"]["head"]:
            delivery["check_failure"] = {key: correction["check"][key] for key in ("name", "link")}
            stop("required_check_failed", True)
            return
        if delivery["stage"] == "new" and (delivery.get("draft_pending") or "draft" in delivery):
            # A recovered pre-push draft can outlive its target's gate policy.
            if correction:
                read_pr(correction["source"])
            draft_opts = {**opts, "declared_tier": delivery.get("chosen_tier", opts["declared_tier"])}
            saved, _ = draft(runner, config, job, cfg, draft_opts, client,
                             "https://github.com/" + cfg["repository"] + "/issues/"
                             + str(job["github_number"]) + "#issuecomment-1")
            delivery.update(draft=saved, chosen_tier=saved["chosen_tier"])
            delivery.pop("draft_pending", None)
            persist()
        opts = {**opts, "declared_tier": delivery.get("chosen_tier", opts["declared_tier"])}
        legacy_criteria = None
        if delivery["stage"] == "new" and not correction:
            if "draft" not in delivery:
                legacy_criteria = criteria(job["assignment"]["task_text"])
            write("push", lambda: client.push(runner, config, job["head_commit"]))
            delivery["stage"] = "pushed"
            persist()
        if delivery["stage"] == "pushed" or (correction and delivery["stage"] == "new"):
            receipt = runner.public_receipt(runner.read(
                Path(config["state_dir"]) / "receipts" / (job["id"] + ".json")))
            posted = write("receipt", lambda: client.request(
                "POST", f"/issues/{job['github_number']}/comments",
                {"body": "Sanitized task receipt\n```json\n" + json.dumps(receipt, indent=2) + "\n```"}))
            delivery["receipt_url"] = posted["html_url"]
            if "draft" in delivery:
                _, delivery["body"] = draft(runner, config, job, cfg, opts, client,
                                             posted["html_url"], saved=delivery["draft"])
            else:
                delivery["body"] = body_for(runner, config, job, cfg, opts, posted["html_url"],
                                            story_criteria=legacy_criteria)
            # Persist body before creating; never regenerate from mutable config.
            delivery["stage"] = "receipted"
            persist()
        if correction:
            source = correction["source"]

            def edit_pr():
                # GitHub has no conditional PATCH. Read again immediately before the edit.
                read_pr(source)
                payload = {"body": delivery["body"]}
                pr = read_pr(source)
                client.request("PATCH", f"/pulls/{pr['number']}", payload)

            def push_correction():
                read_pr(correction["edited"])
                client.push(runner, config, job["head_commit"], previous_head=source["head"])

            def confirm_push(expected):
                # GitHub can show the old head for a moment after a push.
                head = expected.pop("head")
                for delay in (*PUSH_READ_DELAYS, None):
                    pr = read_pr(expected)
                    if pr["head"]["sha"] == head:
                        return pr
                    if pr["head"]["sha"] != source["head"]:
                        raise ValueError("PR head changed")
                    if delay is not None:
                        time.sleep(delay)
                raise core.Uncertain("Pushed head is not visible")

            # Confirm an interrupted write exactly like a new one, without replaying it.
            for stage, label, operation in (("receipted", "edit_pr", edit_pr),
                                            ("correction_edited", "push", push_correction)):
                if delivery["stage"] != stage:
                    continue
                if not delivery.get("intent"):
                    write(label, operation)
                try:
                    expected = {**source, "body": delivery["body"]}
                    expected.pop("updated")
                    if label == "push":
                        expected["head"] = job["reviewed_head"]
                        expected.pop("changed_files")
                    confirmed = confirm_push(expected) if label == "push" else read_pr(expected)
                except ValueError:
                    if delivery.get("intent"):
                        raise core.Uncertain("Unconfirmed correction") from None
                    raise
                delivery.pop("intent", None)
                if label == "edit_pr":
                    correction["edited"] = snapshot(confirmed)
                delivery["stage"] = "created" if label == "push" else "correction_edited"
                persist()
        if delivery["stage"] == "receipted":
            pr = write("create_pr", lambda: client.request("POST", "/pulls", {
                "title": f"Implement approved story #{job['github_number']}",
                "head": config["branch"], "base": target, "body": delivery["body"]}))
            delivery.update(pr=pr["number"], node_id=pr["node_id"], stage="created")
            persist()
        pr = read_pr()
        if pr.get("merged"):
            if correction and correction.get("passed_head") != job["reviewed_head"]:
                stop("merge_conditions_missing", True)
                return
            delivery["stage"] = "merged"
            persist()
            return
        if pr["state"] != "open":
            stop("merge_conditions_missing", True)
            return
        authorize()
        if delivery["stage"] == "created":
            write("checker", lambda: client.request("POST", f"/pulls/{pr['number']}/reviews", {
                "commit_id": job["reviewed_head"], "event": "COMMENT",
                "body": "Checker: PASS\nReviewed head: " + job["reviewed_head"]
                        + "\nReviewer session: " + job["review_session"]
                        + "\nReceipt: " + delivery["receipt_url"]}))
            delivery["stage"] = "checking"
            persist()
            pr = read_pr()
        owner_only = opts["declared_tier"] == "control-critical" or release_work(runner, config, job, opts)
        gate = load_gate()
        for attempt in range(2):
            fresh = pr if not attempt else read_pr(snapshot(pr))
            if fresh.get("merged") or fresh["state"] != "open":
                raise ValueError("PR no longer open")
            evidence = merge_evidence(core, cfg, client, fresh, opts, job, owner_only)
            if not attempt:
                errors, minimum = category(client, cfg, fresh, gate)
                if TIERS.index(minimum) > TIERS.index(opts["declared_tier"]):
                    if isinstance(evidence, CheckFailure):
                        delivery["check_failure"] = {"name": evidence.name, "link": evidence.link}
                    stop("gate_category_higher", True)
                    return
            if isinstance(evidence, CheckFailure):
                failed_check(evidence, fresh, allow_correction=owner_only or not errors)
                return
            if errors and not owner_only or evidence == "pending" and delivery["stage"] == "auto_merge_enabled":
                stop("merge_conditions_missing", True)
                return
            if evidence == "pending":
                return
            if evidence != "pass":
                stop(evidence, evidence in {"merge_conditions_missing", "owner_merge_required"})
                return
        if correction:
            read_pr(snapshot(fresh))
            sync = config.get("_lifecycle_sync_job") or core.sync_job
            sync(config["lifecycle_config"], job, None, job["reviewed_head"])
            if job.get("lifecycle_unsynced"):
                return
            correction["passed_head"] = job["reviewed_head"]
            authorize()
        if owner_only:
            stop("owner_merge_required", True)
            return
        if delivery["stage"] == "auto_merge_enabled":
            return
        if client.request("GET", "/").get("allow_auto_merge") is False:
            stop("owner_merge_required", True)
            return
        try:
            enabled = write("auto_merge", lambda: client.enable_auto_merge(fresh))
        except OwnerMergeRequired:
            # A definitive refusal means the mutation did not enable auto-merge.
            # Clear the intent before stopping so cancellation is unnecessary.
            delivery.pop("intent")
            stop("owner_merge_required", True)
            return
        delivery["stage"] = "auto_merge_enabled" if enabled else "direct_merge_recheck"
        persist()
        if not enabled:
            final = read_pr()
            errors, minimum = category(client, cfg, final, gate)
            if snapshot(final) != snapshot(fresh) or errors or minimum == "control-critical":
                stop("merge_conditions_missing", True)
                return
            evidence = merge_evidence(core, cfg, client, final, opts, job)
            if isinstance(evidence, CheckFailure):
                if evidence.correctable:
                    failed_check(evidence, final, allow_correction=True)
                    return
                delivery["check_failure"] = {"name": evidence.name, "link": evidence.link}
            if evidence != "pass":
                stop("merge_conditions_missing", True)
                return
            merged = write("direct_merge", lambda: client.request(
                "PUT", f"/pulls/{final['number']}/merge",
                {"sha": job["reviewed_head"], "merge_method": "merge"}))
            if merged.get("merged") is not True:
                stop("publication_failed")
                return
            delivery["stage"] = "merged"
            persist()
            write("merge_record", lambda: client.request(
                "POST", f"/issues/{final['number']}/comments", {
                    "body": "Verified direct merge of " + job["reviewed_head"]
                            + "\nReviews relied on: Checker session " + job["review_session"]
                            + "\nReceipt: " + delivery["receipt_url"]
                            + ("\nSecond reviewer: " + opts["second_reviewer"]["actor"]
                               if opts.get("second_reviewer") else "")}))
            persist()
    except core.Uncertain:
        stop("publication_uncertain")
    except DraftRefused as exc:
        stop(exc.reason, exc.reason != "publication_failed")
    except EvidenceMissing:
        stop("merge_conditions_missing", True)
    except ValueError:
        stop("stale_head", True)
    except Exception:
        stop("publication_failed")
