"""Decision policy tests against inert API metadata and repository fixtures."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from lifecycle import core, service
from test_lifecycle import Hub, WHEN, policy, pr_fixture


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
