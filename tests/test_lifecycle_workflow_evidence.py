"""Decision policy tests against inert API metadata and repository fixtures."""

import io
import json
from pathlib import Path
from types import SimpleNamespace
import urllib.error

import pytest

from lifecycle import core, service
from test_lifecycle import Hub, WHEN, configured_service, policy, pr_fixture
from test_story_queue import add, claims, started


@pytest.mark.parametrize("branch, overrides, trusted, lookups", [
    ("team/develop", {}, True, 0),
    ("main", {}, True, 1),
    ("other", {}, False, 1),
    ("main", {"path": ".github/workflows/other.yml"}, False, 0),
    ("main", {"event": "push"}, False, 0),
    ("main", {"repository": {"full_name": "example/other"}}, False, 0),
    (None, {}, False, 0),
])
def test_working_branch_approval_checks_default_only_when_needed(
        tmp_path, branch, overrides, trusted, lookups):
    cfg = dict(policy(tmp_path), base_branch="team/develop")
    hub = Hub(cfg)
    issue = hub.issue()
    hub.approve()
    row, = hub.workflow_attempts.values()
    row.update(head_branch=branch, **overrides)
    for _ in range(2):
        assert bool(core.decision_records(cfg, hub.client(), issue)) is trusted
    assert hub.calls == [("GET", "/", None)] * lookups
    assert len(hub.workflow_reads) == 1


def test_default_branch_read_failure_can_be_retried(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.default_branch = "trunk"
    issue = hub.issue()
    hub.approve()
    row, = hub.workflow_attempts.values()
    row["head_branch"] = hub.default_branch
    reader = hub.client("product")
    request = reader.request
    monkeypatch.setattr(reader, "request", lambda method, path: {} if path == "/" else request(method, path))
    with pytest.raises(core.Unavailable, match="default branch"):
        core.decision_records(cfg, hub.client(), issue, pr_client=reader)
    assert core.decision_records(cfg, hub.client(), issue)[0]["kind"] == "approval"


@pytest.mark.parametrize("default", ["trunk", "runner/default"])
def test_poll_verifies_default_branch_approvals_with_an_override(tmp_path, monkeypatch, default):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["base_branch"] = "release"
    core.save(cfg["config_path"], dict(core.read(cfg["config_path"]), base_branch="release"))
    hub.default_branch = default
    add(hub, 2)
    for attempt in hub.workflow_attempts.values():
        assert attempt["repository"] == {"full_name": cfg["repository"]}
        attempt["head_branch"] = default

    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)

    assert {claim["issue"]: claim["base_branch"] for claim in claims(cfg)} == {
        1: "release", 2: "release",
    }
    assert started(cfg) == [1]
    assert hub.calls.count(("GET", "/", None)) == 1


@pytest.mark.parametrize("field, mismatch", [
    ("path", ".github/workflows/other.yml"),
    ("repository", {"full_name": "example/other"}),
    ("event", "push"),
    ("head_branch", "different"),
    ("id", 999999),
    ("run_attempt", 2),
    ("run_started_at", "2026-01-02T10:01:00Z"),
    ("updated_at", "2026-01-02T09:59:00Z"),
    ("status", "queued"),
])
def test_workflow_attempt_metadata_must_match(tmp_path, field, mismatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue()
    hub.approve()
    metadata, = hub.workflow_attempts.values()
    metadata[field] = mismatch
    client = hub.client()
    assert len(core.records(cfg, client.comments(1), 1)) == 1
    assert core.decision_records(cfg, client, issue, pr_client=hub.client("product")) == []
    assert len(hub.workflow_reads) == 1 and hub.workflow_reads[0][0] == "product"


@pytest.mark.parametrize("created", [None, "bad timestamp", "2026-01-02T10:00:00", "2026-01-02T10:00:01Z"])
def test_workflow_uses_created_time_from_github(tmp_path, created):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue()
    hub.approve()
    comment, = hub.comments_by_issue[1]
    comment.update(created_at=created, updated_at=created)
    assert core.decision_records(cfg, hub.client(), issue) == []


def test_completed_attempt_is_cached_but_in_progress_is_refreshed(tmp_path):
    cfg = policy(tmp_path)
    cfg["lifecycle_workflow"] = ".github/workflows/configured.yml"
    hub = Hub(cfg)
    issue = hub.issue()
    event = hub.approve()
    row, = hub.workflow_attempts.values()
    row.update(status="in_progress", updated_at=None)
    first, = core.decision_records(cfg, hub.client(), issue)
    row.update(status="completed", updated_at=WHEN)
    second, = core.decision_records(cfg, hub.client(), issue)
    third, = core.decision_records(cfg, hub.client(), issue)
    assert first == second == third and first["event"] == event["id"]
    assert len(hub.workflow_reads) == 2
    assert list((Path(cfg["state_dir"]) / "workflow-attempts").glob("*.json"))


def test_guard_checks_attempt_using_workflow_credential(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue()
    hub.approve()
    client = hub.client("workflow")
    assert len(core.decision_records(cfg, client, issue)) == 1
    assert [role for role, _ in hub.workflow_reads] == ["workflow"]


@pytest.mark.parametrize("created,current,accepted", [
    (WHEN, "dispatched", True),
    (WHEN, "approved", False),
    (WHEN, "draft", False),
    (core.WORKFLOW_RECORD_CUTOFF, "dispatched", False),
    (None, "dispatched", False),
])
def test_unbound_record_grandfathering_requires_age_and_progress(tmp_path, created, current, accepted):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue(state=current)
    old = core.public_record(cfg, 1, "owner-finish", 0, "merged", event=1,
                             kind="finish", reason="finished_by_owner")
    old.update({"from": "pr-open", "actor": cfg["actors"]["workflow"]})
    comments = [{"user": {"login": old["actor"]}, "body": core.record_body(old),
                 "created_at": created, "updated_at": created}]
    assert bool(core.decision_records(cfg, hub.client(), issue, comments)) is accepted
    assert hub.workflow_reads == []


def test_bound_record_key_is_independent_of_run_and_attempt(tmp_path):
    cfg = policy(tmp_path)
    first = core.public_record(cfg, 1, "owner-finish", 0, "merged", event=1,
                               kind="finish", reason="finished_by_owner", run={"id": 3, "attempt": 1})
    second = core.public_record(cfg, 1, "owner-finish", 0, "merged", event=1,
                                kind="finish", reason="finished_by_owner", run={"id": 9, "attempt": 2})
    assert first["run"] != second["run"] and first["key"] == second["key"]


def test_conflicting_verified_decisions_stop_only_the_affected_story(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue(1)
    event = hub.approve(1)
    # Two accepted workflow attempt fixtures differ in their approved scope.
    old = core.public_record(cfg, 1, "approval", 0, "approved", event=event["id"],
                             kind="approval", approved_by=cfg["actors"]["owner"],
                             scope_sha256="b" * 64, run=hub.bound_workflow())
    old.update({"from": "approved", "actor": cfg["actors"]["workflow"]})
    hub.comments_by_issue[1].append({"user": {"login": old["actor"]}, "body": core.record_body(old),
                                      "created_at": WHEN, "updated_at": WHEN})
    hub.issue(2, state="draft")
    monkeypatch.setattr(service, "publish_poll", lambda *a: None)
    monkeypatch.setattr(service, "runner_module", lambda: SimpleNamespace())
    client = hub.client()
    with pytest.raises(core.WorkflowRecordConflict):
        core.decision_records(cfg, client, issue)
    assert service.poll(cfg, client, run_jobs=False, clock=lambda: 100) == []
    assert core.state(hub.issues[1]) == "blocked" and core.state(hub.issues[2]) == "draft"
    records = core.records(cfg, client.comments(1), 1)
    stops = [row for row in records if row["reason"] == "workflow_record_conflict"]
    assert len(stops) == 1 and stops[0]["event"] == event["id"]
    assert not list((Path(cfg["state_dir"]) / "claims").glob("*.json"))


def test_direct_pr_read_decides_independently_of_public_history(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    pr = pr_fixture(cfg, hub)
    issue = hub.issues[1]
    prior = core.public_record(cfg, 1, "pr-7", 0, "merged", pr=7, commit="b" * 40)
    prior.update({"from": "pr-open", "actor": cfg["actors"]["workflow"]})
    hub.comments_by_issue[1].append({"user": {"login": prior["actor"]}, "body": core.record_body(prior)})
    reads = []
    product = hub.client("product")
    original = product.request
    monkeypatch.setattr(product, "request", lambda *a: (reads.append(a), original(*a))[1])
    runner = hub.client()
    assert core.can_start(issue, core.decision_records(cfg, runner, issue, pr_client=product))
    pr.update(state="closed", merged=True, merge_commit_sha="c" * 40)
    evidence = core.decision_records(cfg, runner, issue, pr_client=product)
    assert not core.can_start(issue, evidence)
    assert evidence[-1]["commit"] == pr["merge_commit_sha"]
    assert reads == [("GET", "/pulls/7"), ("GET", "/pulls/7")]


def test_transport_uncertainty_during_bound_attempt_never_admits(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    hub.approve()
    product = hub.client("product")
    def fail(*_):
        raise core.Unavailable("Attempt metadata unavailable")
    monkeypatch.setattr(product, "request", fail)
    monkeypatch.setattr(service, "publish_poll", lambda *a: None)
    with pytest.raises(core.Unavailable, match="Attempt metadata unavailable"):
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100, pr_client=product)
    assert not list((Path(cfg["state_dir"]) / "claims").glob("*.json"))


def test_guard_stamps_the_current_issue_attempt_at_issue_entry(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(1, state="draft")
    hub.event(1, "approved")
    run = hub.bound_workflow(identity=70000)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "issues")
    monkeypatch.setenv("GITHUB_RUN_ID", str(run["id"]))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(run["attempt"]))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "guard-state"))
    monkeypatch.setattr(core, "load_config", lambda *_a, **_kw: cfg)
    monkeypatch.setattr(core, "GitHub", lambda _cfg, role: hub.client(role))
    event = {"repository": {"full_name": cfg["repository"]}, "action": "labeled",
             "issue": hub.client().issue(1), "label": {"name": "status:approved"},
             "sender": {"login": cfg["actors"]["owner"]}}
    event_file = tmp_path / "event.json"
    core.save(event_file, event)
    assert core.main(["--config", "synthetic", "guard-event", "--event", str(event_file)]) == 0
    row, = core.records(cfg, hub.client().comments(1), 1)
    assert row["run"] == run
    assert core.decision_records(cfg, hub.client(), hub.issues[1]) == [row]


def test_restoration_notice_requires_same_workflow_checker(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue(state="needs-owner")
    event = hub.events_by_issue[1][-1]
    run = hub.bound_workflow()
    item = core.public_record(cfg, 1, "guard", 0, "needs-owner", kind="guard",
                              reason="invalid_status_change", event=event["id"], run=run)
    item.update({"from": "needs-owner", "actor": cfg["actors"]["workflow"]})
    comments = [{"user": {"login": item["actor"]}, "body": core.record_body(item),
                 "created_at": WHEN, "updated_at": WHEN}]
    client = hub.client("workflow")
    verifier = core.WorkflowRecords(cfg, client)
    row = hub.workflow_attempts[(run["id"], run["attempt"])]
    row.update(status="in_progress", path=".github/workflows/other.yml")
    assert not core.restoration_noticed(cfg, comments, 1, event, "needs-owner", verifier=verifier)
    row.update(status="completed", path=core.LIFECYCLE_WORKFLOW)
    assert core.restoration_noticed(cfg, comments, 1, event, "needs-owner", verifier=verifier)
    assert core.decision_records(cfg, client, issue, comments) == []


def test_missing_workflow_attempt_skips_only_its_story_and_retries_on_next_poll(tmp_path, monkeypatch):
    github = core.GitHub  # configured_service stubs only the normal writer.
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    add(hub, 2)
    missing, sibling = hub.workflow_attempts
    requested = []
    available = False
    product = github(cfg, "product", token="synthetic")
    product.identity_verified = True

    def open_attempt(request, timeout):
        parts = request.full_url.split("/")
        run = int(parts[-3]), int(parts[-1])
        requested.append(run)
        if run == missing and not available:
            raise urllib.error.HTTPError(request.full_url, 404, "fixture missing", {}, None)
        return io.BytesIO(json.dumps(hub.workflow_attempts[run]).encode())

    product.opener = SimpleNamespace(open=open_attempt)
    runner = hub.client()
    service.poll(cfg, runner, run_jobs=False, clock=lambda: 100, pr_client=product)
    assert core.state(hub.issues[1]) == "approved"
    assert started(cfg) == [2]
    assert {claim["issue"] for claim in claims(cfg)} == {2}
    assert requested == [missing, sibling]
    assert len(list((Path(cfg["state_dir"]) / "workflow-attempts").glob("*.json"))) == 1

    # A later authoritative success can prove the earlier record. No 404 cache
    # masks it, and the already dispatched sibling still holds the slot.
    available = True
    service.poll(cfg, runner, run_jobs=False, clock=lambda: 200, full_list=True, pr_client=product)
    assert requested == [missing, sibling, missing]
    assert started(cfg) == [2]
    assert next(claim["waiting"] for claim in claims(cfg) if claim["issue"] == 1) == {"story": 2}


@pytest.mark.parametrize("code,identity_read,failure", [
    (401, False, core.Unavailable),
    (403, False, core.PermissionRefused),
    (503, False, core.Unavailable),
    (404, True, core.Unavailable),
])
def test_other_workflow_http_failures_keep_fail_closed_signal(tmp_path, code, identity_read, failure):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue()
    hub.approve()
    reader = core.GitHub(cfg, "product", token="synthetic")
    reader.identity_verified = not identity_read

    def refuse(request, timeout):
        raise urllib.error.HTTPError(request.full_url, code, "fixture unavailable", {}, None)

    reader.opener = SimpleNamespace(open=refuse)
    with pytest.raises(failure) as caught:
        core.decision_records(cfg, hub.client(), issue, pr_client=reader)
    assert type(caught.value) is failure
    if code == 401:
        assert reader.identity_verified is False


@pytest.mark.parametrize("open_pr", [False, True])
def test_conflict_retires_enqueued_job_and_releases_only_a_slot_without_open_pr(tmp_path, monkeypatch, open_pr):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    client = hub.client()
    service.poll(cfg, client, run_jobs=False, clock=lambda: 100)
    original, = claims(cfg)
    job_path, = (Path(cfg["state_dir"]) / "jobs").glob("*/runner-state/tasks/*.json")
    if open_pr:
        job = runner.read(job_path)
        job["integration"] = {"pr": 77, "stage": "owner"}
        runner.save(job_path, job)
        hub.prs[77] = {"number": 77, "state": "open", "merged": False}
    original_job = job_path.read_bytes()
    disagreement = core.public_record(cfg, 1, "approval", 0, "approved", event=original["event"],
                                      kind="approval", approved_by=cfg["actors"]["owner"],
                                      scope_sha256="b" * 64, run=hub.bound_workflow())
    disagreement.update({"from": "approved", "actor": cfg["actors"]["workflow"]})
    hub.comments_by_issue[1].append({"user": {"login": disagreement["actor"]},
                                    "body": core.record_body(disagreement),
                                    "created_at": WHEN, "updated_at": WHEN})
    add(hub, 2)
    launches = []
    monkeypatch.setattr(runner, "run_once", lambda config, **_: launches.append(config["branch"]))
    service.poll(cfg, client, clock=lambda: 200)
    retired = next(claim for claim in claims(cfg) if claim["issue"] == 1)
    assert retired["stage"] == "finished" and retired["error"] == "workflow_record_conflict"
    assert core.state(hub.issues[1]) == "blocked"
    assert job_path.read_bytes() == original_job
    assert original["branch"] not in launches
    if open_pr:
        assert started(cfg) == [1]
        assert next(claim["waiting"] for claim in claims(cfg) if claim["issue"] == 2) == {"story": 1}
        hub.prs[77]["state"] = "closed"
        service.poll(cfg, client, clock=lambda: 300, full_list=True)
    assert sorted(started(cfg)) == [1, 2]
    assert original["branch"] not in launches
