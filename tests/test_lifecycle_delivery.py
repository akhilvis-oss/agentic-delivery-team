"""Continuation delivery uses synthetic APIs and temporary repositories only."""

from copy import deepcopy
from pathlib import Path
import sys

import pytest

from lifecycle import core, service
from test_lifecycle import Hub, WHEN, configured_service, owner_merge_fixture, policy, pr_fixture
from test_lifecycle_continuation import approve, newest_claim
from test_lifecycle_fetch import command, remove_saved_branch, transport
from test_lifecycle_owner_finish import FinishClient
import test_runner as fixtures


def settings(cfg, field, integration):
    value = core.read(cfg[field])
    if integration is None:
        value.pop("integration", None)
    else:
        value["integration"] = integration
    value["verification"] = {"scratch_dir": value["verification"]["scratch_dir"],
                             "commands": [[sys.executable, "-c", "print('1 passed')"]],
                             "timeout_seconds": 5}
    core.save(cfg[field], value)


def story(tmp_path, monkeypatch, enabled=False, *, setup=None, pr_base=None):
    cfg, hub, runner = setup or configured_service(tmp_path, monkeypatch)
    hub.issues[1]["body"] = "## Story\nSynthetic story.\n\n- AC-1: Deliver the change."
    # Re-attest the edited synthetic scope before dispatch.
    hub.event(1, "approved", "owner")
    hub.approve()
    if "base_branch" not in cfg:
        # This delivery fixture gives the approval its own default-branch evidence.
        attempt = next(reversed(hub.workflow_attempts.values()))
        attempt["repository"]["default_branch"] = hub.default_branch
    opts = {"enabled": enabled, "declared_tier": "standard"}
    settings(cfg, "runner_config", opts)
    calls, publications = [], []

    def execute(config, state, path, job, role):
        calls.append((job["id"], role))
        job.update(status="running_" + role, updated_at=core.now())
        runner.save_job(config, path, job)
        if role == "worker":
            fixtures.deliver(config)
            return fixtures.result("ready_for_review")
        return fixtures.result("ready_for_integration", "reviewer")

    class Delivery:
        def __init__(self):
            self.client = hub.client()
            self.pr = None

        def issue(self, number):
            return self.client.issue(number)

        def push(self, tool, config, head):
            publications.append(("push", head))
            self.branch = config["branch"]

        def notify(self, number):
            pass

        def request(self, method, path, data=None):
            if path == "/pulls":
                publications.append(("pr", data))
                self.pr = {"number": 9, "node_id": "synthetic", "body": data["body"],
                           "state": "open", "merged": False,
                           "user": {"login": cfg["actors"]["runner"]},
                           "head": {"sha": publications[-2][1],
                           "ref": self.branch, "repo": {"full_name": cfg["repository"]}},
                           "base": {"ref": pr_base or cfg["base_branch"], "repo": {"full_name": cfg["repository"]}}}
                self.client.hub.prs[9] = deepcopy(self.pr)
                return deepcopy(self.pr)
            if path == "/pulls/9":
                return deepcopy(self.pr)
            if path.endswith("/reviews"):
                publications.append(("checker", data))
                return {}
            result = self.client.request(method, path, data)
            result = result or {}
            result.setdefault("html_url", "https://github.com/example/project/issues/1#issuecomment-1")
            return result

    api = runner.integration_api()
    monkeypatch.setattr(runner, "execute", execute)
    monkeypatch.setattr(api, "client_for", lambda *a: Delivery())
    monkeypatch.setattr(api, "category", lambda *a: ([], "standard"))
    def fixed_draft(tool, settings, job, policy, opts, client, receipt_url, *, saved=None):
        return {"chosen_tier": opts["declared_tier"]}, api.body_for(
            tool, settings, job, policy, opts, receipt_url)
    monkeypatch.setattr(api, "draft", fixed_draft)
    monkeypatch.setattr(api, "merge_evidence", lambda *a: "pending")
    return cfg, hub, runner, calls, publications


def test_working_branch_delivery_through_cleanup(tmp_path, monkeypatch):
    cfg, hub, runner, remote, _, network = transport(tmp_path, monkeypatch)
    target = "team/develop"
    command(remote, "branch", "-m", target)
    start = command(remote, "rev-parse", "HEAD")
    cfg["base_branch"] = target
    core.save(cfg["config_path"], dict(core.read(cfg["config_path"]), base_branch=target))
    _, _, _, _, publications = story(tmp_path, monkeypatch, enabled=True, setup=(cfg, hub, runner))
    for row in hub.workflow_attempts.values():
        row["head_branch"] = "main"
    service.poll(cfg, hub.client(), clock=lambda: 100)
    claim = newest_claim(cfg)
    assert claim["start_commit"] == start != command(remote, "rev-parse", "main")
    assert [kind for kind, _ in publications] == ["push", "pr", "checker"]
    assert publications[1][1]["base"] == target
    pr = hub.prs[9]
    workflow = FinishClient(hub, "workflow")
    event = {"repository": {"default_branch": "main"}, "pull_request": pr}
    core.pr_event(cfg, workflow, dict(event, action="opened"))
    assert core.state(hub.issues[1]) == "pr-open"
    command(remote, "fetch", cfg["repository_root"], claim["branch"])
    assert command(remote, "rev-parse", "FETCH_HEAD") == pr["head"]["sha"]
    command(remote, "merge", "--no-ff", "-m", "merge story", "FETCH_HEAD")
    pr.update(state="closed", merged=True, merge_commit_sha=command(remote, "rev-parse", "HEAD"))
    core.pr_event(cfg, workflow, dict(event, action="closed"))
    assert core.state(hub.issues[1]) == "merged" and hub.issues[1]["state"] == "closed"
    service.poll(cfg, hub.client(), run_jobs=False, full_list=True, clock=lambda: 200)
    assert newest_claim(cfg)["cleaned"] and not Path(claim["worktree"]).exists()
    assert [args[-1] for args, _ in network] == ["refs/heads/" + target] * 2


def test_repository_default_is_saved_and_used_for_delivery(tmp_path, monkeypatch):
    cfg, hub, runner, remote, _, network = transport(tmp_path, monkeypatch)
    original = core.read(cfg["config_path"])
    original.pop("base_branch")
    core.save(cfg["config_path"], original)
    cfg.pop("base_branch")
    hub.default_branch = "trunk"
    command(remote, "branch", "-m", "trunk")
    start = command(remote, "rev-parse", "trunk")
    _, _, _, _, publications = story(
        tmp_path, monkeypatch, enabled=True, setup=(cfg, hub, runner), pr_base="trunk")

    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    claim = newest_claim(cfg)
    job, = service.jobs(cfg)
    assert claim["start_commit"] == job["base_commit"] == start
    assert claim["base_branch"] == job["assignment"]["base_branch"] == "trunk"
    assert network[0][0][-1] == "refs/heads/trunk"
    assert hub.calls.count(("GET", "/", None)) == 1

    # Simulate a separate runner reloading policy with a different override.
    core.save(cfg["config_path"], dict(original, base_branch="main"))
    cfg["base_branch"] = "main"
    service.poll(cfg, hub.client(), clock=lambda: 200)
    assert [kind for kind, _ in publications] == ["push", "pr", "checker"]
    assert publications[1][1]["base"] == "trunk"
    assert hub.calls.count(("GET", "/", None)) == 1

    pr = hub.prs[9]
    event = {"repository": {"default_branch": "trunk"}, "pull_request": pr, "action": "opened"}
    workflow = hub.client("workflow")
    pr["base"]["ref"] = "main"
    with pytest.raises(core.Unavailable, match="unsupported lifecycle base"):
        core.pr_event(cfg, workflow, event)
    pr["base"]["ref"] = "trunk"
    core.pr_event(cfg, workflow, event)
    assert core.state(hub.issues[1]) == "pr-open"


@pytest.mark.parametrize("override, target, pinned", [
    ("release", "release", False),
    (None, "main", False),
    ("release", "trunk", True),
    (None, "trunk", True),
])
def test_public_review_matches_legacy_wire_format_when_target_allows(tmp_path, monkeypatch, override, target, pinned):
    cfg = policy(tmp_path)
    if override is None:
        cfg.pop("base_branch")
    else:
        cfg["base_branch"] = override
    monkeypatch.setattr(core, "now", lambda: WHEN)
    head = {"sha": "a" * 40, "ref": "runner/story"}
    job = {"id": "story", "round": 1, "status": "ready_for_integration", "head_commit": head["sha"],
           "review": {"status": "ready_for_integration"},
           "assignment": {"base_branch": target, "lifecycle": {"issue": 1, "event": 2}}}
    legacy = core.public_record(cfg, 1, "story", 1, "in-review", event=2, commit=head["sha"],
                                kind="review", outcome="ready_for_integration", severities=dict(P0=0, P1=0, P2=0))
    actor = cfg["actors"]["runner"]
    legacy.update({"from": "in-review", "actor": actor})
    old_comment = {"user": {"login": actor}, "body": core.record_body(legacy)}
    assert core.records(cfg, [old_comment], 1) == [legacy]
    assert core.reviewed_bases(cfg, [legacy], head) == {override or "main"}

    review, = core.job_records(cfg, job)
    review.update({"from": "in-review", "actor": actor})
    comment = {"user": {"login": actor}, "body": core.record_body(review)}
    assert core.records(cfg, [comment], 1) == [review]
    assert core.reviewed_bases(cfg, [review], head) == {target}
    if pinned:
        assert review["base_branch"] == target and review["key"] != legacy["key"]
    else:
        assert comment == old_comment


def test_close_failure_recovers_on_workflow_rerun(tmp_path, monkeypatch):
    cfg = dict(policy(tmp_path), base_branch="team/develop")
    hub = Hub(cfg)
    pr = owner_merge_fixture(cfg, hub)
    pr["base"]["ref"] = cfg["base_branch"]
    event = {"repository": {"default_branch": "main"}, "action": "closed", "pull_request": pr}
    client = FinishClient(hub, "workflow")
    request = client.request

    def refuse_close(method, path, data=None):
        if method == "PATCH":
            raise core.Unavailable("close failed")
        return request(method, path, data)

    monkeypatch.setattr(client, "request", refuse_close)
    with pytest.raises(core.Unavailable, match="close failed"):
        core.pr_event(cfg, client, event)
    assert hub.issues[1]["state"] == "open"
    rerun = dict(cfg, state_dir=str(tmp_path / "rerun"), uncertain_workflow_resume=True)
    for _ in range(2):
        core.pr_event(rerun, FinishClient(hub, "workflow"), event)
    assert hub.issues[1]["state"] == "closed"
    assert sum(call[0] == "PATCH" for call in hub.calls) == 1
    assert sum(call[0] == "POST" for call in hub.calls) == 1


@pytest.mark.parametrize("case", [
    "default", "malformed_default", "unmerged", "unreviewed", "wrong_stop", "unsynced",
])
def test_workflow_leaves_issue_open_without_verified_working_branch_merge(tmp_path, case):
    cfg = dict(policy(tmp_path), base_branch="main" if case == "default" else "team/develop")
    hub = Hub(cfg)
    if case == "wrong_stop":
        pr = owner_merge_fixture(cfg, hub, reason="execution_failed")
    else:
        pr = pr_fixture(cfg, hub)
        hub.event(1, "pr-open", "workflow")
        pr.update(state="closed", merged=case != "unmerged", merge_commit_sha="b" * 40)
    pr["base"]["ref"] = cfg["base_branch"]
    event = {"repository": {"default_branch": "main"}, "action": "closed", "pull_request": pr}
    if case == "malformed_default":
        event["repository"]["default_branch"] = ["main"]
    workflow = FinishClient(hub, "workflow")
    if case == "unsynced":
        hub.fail_write = "before"
    if case == "unreviewed":
        pr["head"]["sha"] = "c" * 40
        with pytest.raises(core.Unavailable, match="no trusted successful task review"):
            core.pr_event(cfg, workflow, event)
    else:
        core.pr_event(cfg, workflow, event)
    assert hub.issues[1]["state"] == "open"
    assert not any(call[0] == "PATCH" for call in hub.calls)


def test_passing_review_with_delivery_off_saves_reviewed_continuation(tmp_path, monkeypatch):
    cfg, hub, runner, calls, publications = story(tmp_path, monkeypatch)
    service.poll(cfg, hub.client(), clock=lambda: 100)
    job, = service.jobs(cfg)
    assert job["status"] == "needs_owner"
    assert job["blocked_reason"]["reason_code"] == "delivery_disabled"
    assert job["head_commit"] == job["reviewed_head"] and job["continuation"]
    assert core.state(hub.issues[1]) == "needs-owner" and not publications
    record, = [r for r in core.records(cfg, hub.comments_by_issue[1], 1)
               if r["reason"] == "delivery_disabled" and r.get("continuation")]
    assert record["outcome"] == "ready_for_integration"
    body = core.record_body(record)
    assert "Delivery is off for this repository" in body
    assert "Re-approve to continue" in body
    before = list(calls)
    service.poll(cfg, hub.client(), clock=lambda: 200)
    assert calls == before


@pytest.mark.parametrize("enabled", [False, True])
def test_primary_inherits_original_delivery_and_publishes_only_when_enabled(tmp_path, monkeypatch, enabled):
    cfg, hub, runner, calls, publications = story(tmp_path, monkeypatch, enabled)
    execute = runner.execute

    def rework(config, state, path, job, role):
        if role == "reviewer" and not job["assignment"]["lifecycle"]["primary"]:
            job["status"] = "running_reviewer"
            runner.save_job(config, path, job)
            return fixtures.result("needs_changes", "reviewer")
        return execute(config, state, path, job, role)

    monkeypatch.setattr(runner, "execute", rework)
    # Primary's own preference must never override the current main template.
    settings(cfg, "primary_runner_config", {"enabled": not enabled, "declared_tier": "standard"})
    service.poll(cfg, hub.client(), clock=lambda: 100)
    original, = service.jobs(cfg)
    assert original["status"] == "needs_primary_review"
    settings(cfg, "runner_config", {"enabled": not enabled, "declared_tier": "standard"})
    service.poll(cfg, hub.client(), clock=lambda: 200)
    claim = newest_claim(cfg)
    config = core.read(claim["config"])
    assert config["integration"]["enabled"] is not enabled
    primary = next(j for j in service.jobs(cfg) if j["id"] == claim["job"])
    if not enabled:
        assert [p[0] for p in publications] == ["push", "pr", "checker"]
        assert publications[0][1] == primary["reviewed_head"]
    else:
        assert not publications and primary["status"] == "needs_owner"
        assert primary["blocked_reason"]["reason_code"] == "delivery_disabled"


@pytest.mark.parametrize("invalid", [None, {}, {"enabled": True}])
def test_incomplete_primary_template_stops_before_dispatch(tmp_path, monkeypatch, invalid):
    cfg, hub, runner, calls, publications = story(tmp_path, monkeypatch)

    def rework(config, state, path, job, role):
        job["status"] = "running_" + role
        runner.save_job(config, path, job)
        if role == "worker":
            fixtures.deliver(config)
            return fixtures.result("ready_for_review")
        return fixtures.result("needs_changes", "reviewer")

    monkeypatch.setattr(runner, "execute", rework)
    service.poll(cfg, hub.client(), clock=lambda: 100)
    settings(cfg, "runner_config", invalid)
    service.poll(cfg, hub.client(), clock=lambda: 200)
    claim = newest_claim(cfg)
    assert claim["error"] == "delivery_configuration_invalid"
    assert len(service.jobs(cfg)) == 1 and not Path(claim["worktree"]).exists()
    records = core.records(cfg, hub.comments_by_issue[1], 1)
    assert not any(r["job"] == claim["job"] and r["to"] == "dispatched" for r in records)
    assert any("Nothing was dispatched" in c["body"] for c in hub.comments_by_issue[1])


@pytest.mark.parametrize("change", ["none", "legacy", "form", "target", "gate", "scope"])
def test_reviewed_head_reapproval_reuses_review_or_records_fallback(tmp_path, monkeypatch, change):
    cfg, hub, runner, calls, publications = story(tmp_path, monkeypatch)
    api = runner.integration_api()
    advance = api.advance
    if change == "form":
        hub.issues[1]["body"] += ("\n\n### Saved work (optional)\n\n_No response_"
                                  "\n\n### Dependencies\n\n_No response_")
        hub.event(1, "approved", "owner")
        hub.approve()
    if change == "legacy":
        monkeypatch.setattr(api, "advance", lambda *a, **kw: None)
    service.poll(cfg, hub.client(), clock=lambda: 100)
    monkeypatch.setattr(api, "advance", advance)
    original, = service.jobs(cfg)
    if change == "legacy":
        assert original["status"] == "ready_for_integration"
        assert not original.get("continuation")
    source = Path(cfg["repository_root"])
    if change in {"target", "gate"}:
        if change == "gate":
            (source / ".github").mkdir()
            (source / ".github/review-gate.json").write_text("{}\n")
            command(source, "add", ".github/review-gate.json")
        command(source, "commit", "--allow-empty", "-qm", "advance target")
    if change == "scope":
        hub.issues[1]["body"] += "\n- AC-2: More work."
    settings(cfg, "runner_config", {"enabled": True, "declared_tier": "standard"})
    if change == "form":
        hub.issues[1]["body"] = hub.issues[1]["body"].replace(
            "### Saved work (optional)\n\n_No response_",
            "### Saved work (optional)\n\n### Continue from\nCommit: " + original["reviewed_head"])
        hub.event(1, "approved", "owner")
        hub.approve()
    else:
        approve(hub, original["reviewed_head"])
    before = list(calls)
    service.poll(cfg, hub.client(), clock=lambda: 200)
    claim = newest_claim(cfg)
    resumed = next(j for j in service.jobs(cfg) if j["id"] == claim["job"])
    assert [p[0] for p in publications] == ["push", "pr", "checker"]
    assert not resumed.get("lifecycle_unsynced")
    if change in {"none", "legacy", "form"}:
        assert calls == before
        assert publications[0][1] == original["reviewed_head"]
        assert resumed["review_session"] == original["review_session"]
        assert claim["delivery_source"] == original["id"]
        assert resumed["verification_runs"] == original["verification_runs"]
    else:
        reasons = {"target": "target_branch_moved", "gate": "trusted_gate_changed",
                   "scope": "approved_scope_changed"}
        assert claim["delivery_resume_fallback"] == reasons[change]
        assert [role for _, role in calls[len(before):]] == ["worker", "reviewer"]
        assert resumed["review_session"] != original["review_session"]
        if change in {"target", "gate"}:
            assert resumed["review_base"] == command(source, "rev-parse", "main")


@pytest.mark.parametrize("stage", ["enqueued", "finished"])
def test_accepted_legacy_job_is_not_silently_skipped(tmp_path, monkeypatch, stage):
    cfg, hub, runner, calls, publications = story(tmp_path, monkeypatch)
    api = runner.integration_api()
    advance = api.advance
    monkeypatch.setattr(api, "advance", lambda *a, **kw: None)
    service.poll(cfg, hub.client(), clock=lambda: 100)
    job, = service.jobs(cfg)
    assert job["status"] == "ready_for_integration"
    review, = [r for r in core.records(cfg, hub.comments_by_issue[1], 1) if r["kind"] == "review"]
    assert "base_branch" not in review and review["commit"] == job["reviewed_head"]
    claim = newest_claim(cfg)
    remove_saved_branch(cfg, runner, claim)
    claim["stage"] = stage
    path = Path(cfg["state_dir"]) / "claims" / (claim["job"] + ".json")
    core.save(path, claim)
    monkeypatch.setattr(api, "advance", advance)
    before = list(calls)
    service.poll(cfg, hub.client(), clock=lambda: 200)
    job, = service.jobs(cfg)
    assert calls == before and not publications
    assert job["status"] == "needs_owner" and job["continuation"]
    assert job["blocked_reason"]["reason_code"] == "delivery_disabled"
    assert core.state(hub.issues[1]) == "needs-owner"


@pytest.mark.parametrize("ref,records,expected", [
    ("runner/new", [("old", "trunk"), ("new", None)], {"release"}),  # Continued without a new commit.
    ("runner/new", [("new", None), ("new", "trunk")], {"trunk"}),
    ("runner/new", [("old", "trunk")], set()),
    ("other", [("old", "trunk"), ("new", None)], set()),
    (None, [("old", None)], {"release"}),
])
def test_review_counts_for_its_own_job_branch(ref, records, expected):
    evidence = [dict(kind="review", outcome="ready_for_integration", commit="a" * 40, job=job,
                     **({"base_branch": branch} if branch else {})) for job, branch in records]
    assert core.reviewed_bases({"base_branch": "release"}, evidence, {"sha": "a" * 40, "ref": ref}) == expected
