"""Owner-visible stops and polling, using synthetic transports and temporary state."""

import copy
import hashlib
import json
from pathlib import Path
import sys

import pytest

from lifecycle import core, product, service
from test_lifecycle import Hub, configured_service, policy
import test_runner as fixtures

setup = fixtures.setup


def stopped_job(**worker):
    return dict(id="question-job", round=1, status="needs_owner",
                assignment={"lifecycle": {"issue": 1, "event": 101}},
                worker=dict(status="blocked", **worker))


@pytest.mark.parametrize("target", ["needs-owner", "needs-primary", "blocked"])
def test_every_stop_defaults_to_fixed_reason_and_posts_action(tmp_path, target):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-review")
    record = core.public_record(cfg, 1, "stopped", 1, target)
    assert record["reason"] in core.STOP_REASONS
    core.queue(cfg, record)
    core.flush(cfg, hub.client())
    comment, = hub.client().comments(1)
    assert "owner:" in comment["body"] and "re-approve" in comment["body"]
    assert core.records(cfg, [comment], 1)[0]["reason"] == record["reason"]
    with pytest.raises(ValueError, match="Unknown stop reason"):
        core.public_record(cfg, 1, "stopped", 1, target, reason="arbitrary_text")


def test_builder_question_is_quoted_verbatim_and_survives_retry(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-progress")
    question = 'May I add the optional dependency?\nOr should I keep the current implementation?'
    job = stopped_job(owner_question=question)
    core.sync_job(cfg["config_path"], job, hub.client())
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    assert "\n".join("> " + line for line in question.split("\n")) in comment["body"]
    assert 'add the answer to the story under "Owner decisions", then re-approve' in comment["body"]
    record, = core.records(cfg, [comment], 1)
    assert record["owner_question"] == question and record["reason"] == "owner_question"


@pytest.mark.parametrize("question", [
    "May I read /private/fixture/secret?", "Use C:\\private\\fixture?",
    "Ask owner-fixture?", "Contact person@example.invalid?",
    "token=" + "a" * 24, "sk-" + "x" * 25, "Provider response: raw data",
    "Should I use account customer-fixture for this integration?",
    "Should I reuse the access token " + "abcdef1234567890" * 2 + "?",
    "Should I use the password synthetic-fixture?",
    "Should I reuse API key synthetic-fixture?",
    "Should I use login customer-fixture?",
    "Should I reuse credentials from customer-fixture?",
    "Ask @" + "ghp_" + "x" * 30 + "?",
    "Ask @" + "sk-" + "x" * 25 + "?",
])
def test_private_question_is_withheld_in_full(tmp_path, question):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-progress")
    job = stopped_job(owner_question=question)
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    assert question not in comment["body"]
    assert "customer-fixture" not in comment["body"]
    assert "abcdef1234567890" not in comment["body"]
    record, = core.records(cfg, [comment], 1)
    assert record["reason"] == "question_withheld" and "owner_question" not in record


def test_test_failure_counts_and_names_are_bounded_without_paths_or_logs(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-progress")
    job = stopped_job(blocked_check="story_tests", blocked_cause="attempts_exhausted",
                      failed_tests={"count": 8, "names": [f"test_case_{i}" for i in range(8)]
                                    + ["/private/fixture/test_bad.py::test_secret[secret]"]})
    job["worker_check_attempts"] = 3
    job["worker"]["summary"] = "PRIVATE LOG AND PROVIDER RESPONSE"
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    assert "Failing tests: 8" in comment["body"]
    assert "test_case_0" in comment["body"] and "test_case_4" in comment["body"]
    assert "test_case_5" not in comment["body"] and "/private" not in comment["body"]
    assert "PRIVATE LOG" not in comment["body"] and "test_secret" not in comment["body"]


def test_unrelated_failure_stops_and_posts_only_bare_test_names(tmp_path, monkeypatch):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    settings = runner.read(cfg["runner_config"])
    settings["verification"]["commands"] = [[sys.executable, "-m", "pytest"]]
    core.save(cfg["runner_config"], settings)
    names = ["tests/x.py::test_first", "test_first[True]",
             "tests/x.py::Suite::test_second[private::test_hidden]", "test_third[True]"]

    def execute(config, state, path, job, role):
        assert role == "worker"
        result = fixtures.result("blocked")
        result.update(blocked_check="story_tests", blocked_cause="unrelated_failure",
                      failed_tests={"count": len(names), "names": names})
        return result

    monkeypatch.setattr(runner, "execute", execute)
    service.poll(cfg, hub.client(), clock=lambda: 100)
    job, = service.jobs(cfg)
    assert job["status"] == "needs_owner" and not job.get("verification_runs")
    notice, = [c["body"] for c in hub.comments_by_issue[1] if "Failing tests:" in c["body"]]
    assert "worker_story_tests_unrelated_failure" in notice
    assert "Failing tests: 4. First failures: test_first, test_second, test_third." in notice
    assert "tests/x.py" not in notice and "test_hidden" not in notice and "[True]" not in notice


def test_failure_names_still_require_valid_bounded_functions():
    names = [None, "test_one - log", "test_bad-name", "test_" + "a" * 101,
             "test_invalid[unfinished", "test_a[::test_hidden]"]
    names += [f"tests/x.py::test_{i}[value]" for i in range(6)]
    assert core.safe_failures({"count": 12, "names": names}) == {
        "count": 12, "names": ["test_a", "test_0", "test_1", "test_2", "test_3"]}


def test_unrelated_failure_on_correction_names_current_tests(tmp_path):
    job = stopped_job(blocked_check="story_tests", blocked_cause="unrelated_failure",
                      failed_tests={"count": 1, "names": ["tests/x.py::test_current"]})
    job["round"] = 2
    job["verification_runs"] = [{"round": 1, "results": [
        {"status": "failed", "reported_counts": {"failed": 1},
         "failed_tests": {"count": 1, "names": ["test_previous"]}}]}]
    record, = core.job_records(policy(tmp_path), job)
    assert record["failed_tests"] == {"count": 1, "names": ["test_current"]}


def test_runner_test_output_only_exports_function_names(tmp_path):
    text = ("FAILED /private/fixture/tests.py::test_one[private-value] - SECRET\n"
            "FAILED tests/sample.py::TestSuite::test_two - PROVIDER RESPONSE\n"
            "2 failed, 3 passed in 0.12s\n")
    failures = fixtures.runner.verification_failures(text)
    assert failures == {"count": 2, "names": ["test_one", "test_two"]}
    cfg = policy(tmp_path)
    job = stopped_job()
    job["verification_runs"] = [{"results": [{"status": "failed", "reported_counts": {"failed": 2},
                                               "failed_tests": failures, "output_tail": text}]}]
    record, = core.job_records(cfg, job)
    assert record["failed_tests"] == failures and "/private" not in core.record_body(record)


def approval_event(cfg, hub):
    return dict(action="labeled", label={"name": "status:approved"},
                sender={"login": cfg["actors"]["owner"]}, issue=copy.deepcopy(hub.issues[1]))


def test_same_second_reapproval_attested_exactly_once(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    original = hub.approve()
    hub.event(1, "needs-owner", "runner")
    latest = hub.event(1, "approved", "owner")
    assert original["created_at"] == latest["created_at"]
    event = approval_event(cfg, hub)
    core.attest_approval(cfg, hub.client("workflow"), event)
    core.attest_approval(cfg, hub.client("workflow"), event)
    proofs = [r for r in core.records(cfg, hub.client().comments(1), 1)
              if r["kind"] == "approval" and r["event"] == latest["id"]]
    assert len(proofs) == 1


@pytest.mark.parametrize("fresh_first", [False, True])
@pytest.mark.parametrize("same_second", [False, True])
def test_delayed_webhook_cannot_attest_stale_scope_or_reject_new_approval(
    tmp_path, fresh_first, same_second
):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(body="Original approved story.")
    old = approval_event(cfg, hub)
    hub.event(1, "needs-owner", "runner")
    hub.issues[1]["body"] = "Revised story with the owner's answer."
    latest = hub.event(1, "approved", "owner")
    if not same_second:
        latest["created_at"] = hub.issues[1]["updated_at"] = "2026-01-02T10:01:00+00:00"
    fresh = approval_event(cfg, hub)
    client = hub.client("workflow")
    if fresh_first:
        core.attest_approval(cfg, client, fresh)
    for _ in range(2):
        with pytest.raises(core.Unavailable):
            core.attest_approval(cfg, client, old)
        assert core.state(hub.issues[1]) == "approved"
        assert not any(call[0] == "DELETE" for call in hub.calls)
    core.attest_approval(cfg, client, fresh)
    core.attest_approval(cfg, client, fresh)
    proofs = [r for r in core.records(cfg, client.comments(1), 1) if r["kind"] == "approval"]
    assert len(proofs) == 1
    assert proofs[0]["event"] == latest["id"]
    assert proofs[0]["scope_sha256"] == hashlib.sha256(fresh["issue"]["body"].encode()).hexdigest()
    core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "approved"
    explanations = [c["body"] for c in client.comments(1) if "ignored" in c["body"]]
    assert len(explanations) == 1 and "re-approve" in explanations[0]
    assert all(cfg["state_dir"] not in body and "Original approved story" not in body
               for body in explanations)


def test_replayed_snapshot_cannot_add_a_second_scope_to_proven_event(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    client = hub.client("workflow")
    event = approval_event(cfg, hub)
    core.attest_approval(cfg, client, event)
    event["issue"]["body"] = "A different same-second snapshot."
    with pytest.raises(core.Unavailable):
        core.attest_approval(cfg, client, event)
    assert len([r for r in core.records(cfg, client.comments(1), 1)
                if r["kind"] == "approval"]) == 1
    assert not core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "approved"


def test_event_read_outage_on_replay_recovers_only_after_history_returns(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    client = hub.client("workflow")
    event = approval_event(cfg, hub)
    core.attest_approval(cfg, client, event)
    events = client.events

    def unavailable(*args):
        raise core.Unavailable("synthetic history outage")

    monkeypatch.setattr(client, "events", unavailable)
    with pytest.raises(core.Unavailable):
        core.attest_approval(cfg, client, event)
    # A webhook has no label-event ID. Without history a replay cannot be
    # distinguished from another same-second approval, even of the same body.
    assert {"name": "status:approved"} not in hub.issues[1]["labels"]
    assert any("could not be attested" in c["body"] for c in client.comments(1))
    monkeypatch.setattr(client, "events", events)
    core.guard_issue(cfg, client, 1)
    # History now proves that the original attestation is still current.
    assert core.state(hub.issues[1]) == "approved"


@pytest.mark.parametrize("revised_story", [False, True])
def test_history_outage_rejects_reapproval_after_attested_cycle(
    tmp_path, monkeypatch, revised_story
):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    client = hub.client("workflow")
    core.attest_approval(cfg, client, approval_event(cfg, hub))
    original = hub.events_by_issue[1][-1]
    hub.event(1, "needs-owner", "runner")
    if revised_story:
        hub.issues[1]["body"] = "Revised story with an Owner decisions answer."
    latest = hub.event(1, "approved")
    assert latest["created_at"] == original["created_at"]
    event = approval_event(cfg, hub)
    events = client.events

    def unavailable(*args):
        raise core.Unavailable("synthetic history outage")

    monkeypatch.setattr(client, "events", unavailable)
    with pytest.raises(core.Unavailable, match="evidence unavailable"):
        core.attest_approval(cfg, client, event)
    assert {"name": "status:approved"} not in hub.issues[1]["labels"]
    explanations = [c["body"] for c in client.comments(1) if "could not be attested" in c["body"]]
    assert len(explanations) == 1
    assert "add it again" in explanations[0] and cfg["state_dir"] not in explanations[0]
    assert event["issue"]["body"] not in explanations[0]
    monkeypatch.setattr(client, "events", events)
    core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "needs-owner"
    retry = hub.event(1, "approved")
    fresh = approval_event(cfg, hub)
    core.attest_approval(cfg, client, fresh)
    core.attest_approval(cfg, client, fresh)
    proofs = [r for r in core.records(cfg, client.comments(1), 1) if r["kind"] == "approval"]
    assert [r["event"] for r in proofs] == [original["id"], retry["id"]]
    core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "approved"


def test_uncertain_approval_intent_cannot_be_rebound_to_another_scope(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    client = hub.client("workflow")
    event = approval_event(cfg, hub)
    request = client.request

    def uncertain(method, path, data=None):
        if method == "POST" and core.PREFIX in data.get("body", ""):
            raise core.Uncertain("synthetic lost publication")
        return request(method, path, data)

    monkeypatch.setattr(client, "request", uncertain)
    with pytest.raises(core.Unavailable):
        core.attest_approval(cfg, client, event)
    monkeypatch.setattr(client, "request", request)
    # Restore the label to model the guard observing approval while its first
    # publication is still uncertain; the cycle and event ID are unchanged.
    hub.issues[1]["labels"] = [{"name": "status:approved"}]
    event["issue"]["body"] = "Conflicting snapshot while publication is uncertain."
    with pytest.raises(core.Unavailable):
        core.attest_approval(cfg, client, event)
    intents = [core.read(p)["record"] for p in (Path(cfg["state_dir"]) / "outbox").glob("*.json")]
    assert len([r for r in intents if r["kind"] == "approval"]) == 1
    assert not any(r["kind"] == "approval" for r in core.records(cfg, client.comments(1), 1))


def test_valid_proof_takes_precedence_over_old_rejection_marker(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    hub.approve()
    proof, = core.records(cfg, hub.client().comments(1), 1)
    client = hub.client("workflow")
    client.request("POST", "/issues/1/comments", {"body": (
        f"<!-- agentic-approval-rejected:{proof['event']}:synthetic -->"
    )})
    assert not core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "approved"


def test_failed_attestation_removes_approval_explains_and_guard_does_not_restore(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    hub.event(1, "approved")  # ambiguous events within the same approval cycle
    event = approval_event(cfg, hub)
    with pytest.raises(core.Unavailable, match="ambiguous"):
        core.attest_approval(cfg, hub.client("workflow"), event)
    assert {"name": "status:approved"} not in hub.issues[1]["labels"]
    comment, = hub.client().comments(1)
    assert "could not be attested" in comment["body"] and "add it again" in comment["body"]
    core.guard_issue(cfg, hub.client("workflow"), 1)
    assert core.state(hub.issues[1]) == "needs-owner"
    records = core.records(cfg, hub.client().comments(1), 1)
    assert records[-1]["reason"] == "approval_not_attested"


@pytest.mark.parametrize("ambiguous", [False, True])
@pytest.mark.parametrize("removal_fails", [False, True])
def test_comments_read_outage_still_rejects_explains_and_recovers(
    tmp_path, monkeypatch, ambiguous, removal_fails
):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    if ambiguous:
        hub.event(1, "approved")
    client = hub.client("workflow")
    comments, request = client.comments, client.request

    def unavailable(*args):
        raise core.Unavailable("synthetic comment read outage")

    def write(method, path, data=None):
        if removal_fails and method == "DELETE":
            raise core.Unavailable("synthetic label removal outage")
        return request(method, path, data)

    monkeypatch.setattr(client, "comments", unavailable)
    monkeypatch.setattr(client, "request", write)
    with pytest.raises(core.Unavailable):
        core.attest_approval(cfg, client, approval_event(cfg, hub))
    explanation, = comments(1)
    body = explanation["body"]
    assert "Approval could not be attested" in body and "add it again" in body
    assert cfg["state_dir"] not in body
    assert hub.issues[1]["body"] not in body and "synthetic" not in body
    assert not core.records(cfg, comments(1), 1)
    if removal_fails:
        assert "remove that label yourself" in body
    else:
        assert {"name": "status:approved"} not in hub.issues[1]["labels"]
        assert "guard removed status:approved" in body

    monkeypatch.setattr(client, "comments", comments)
    monkeypatch.setattr(client, "request", request)
    core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "needs-owner"
    retry = hub.event(1, "approved")
    fresh = approval_event(cfg, hub)
    core.attest_approval(cfg, client, fresh)
    core.attest_approval(cfg, client, fresh)
    proofs = [r for r in core.records(cfg, comments(1), 1) if r["kind"] == "approval"]
    assert len(proofs) == 1 and proofs[0]["event"] == retry["id"]


def test_delayed_snapshot_explains_and_preserves_new_proof_during_comment_outage(
    tmp_path, monkeypatch
):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(body="Original synthetic story.")
    old = approval_event(cfg, hub)
    hub.event(1, "needs-owner", "runner")
    hub.issues[1]["body"] = "Revised synthetic story."
    hub.event(1, "approved")
    client = hub.client("workflow")
    core.attest_approval(cfg, client, approval_event(cfg, hub))
    comments = client.comments

    def unavailable(*args):
        raise core.Unavailable("synthetic comment read outage")

    monkeypatch.setattr(client, "comments", unavailable)
    with pytest.raises(core.Unavailable, match="current approval preserved"):
        core.attest_approval(cfg, client, old)
    assert core.state(hub.issues[1]) == "approved"
    assert not any(call[0] == "DELETE" for call in hub.calls)
    explanation = comments(1)[-1]["body"]
    assert "snapshot was ignored" in explanation and "re-approve" in explanation
    assert cfg["state_dir"] not in explanation and old["issue"]["body"] not in explanation


def test_manual_stop_label_also_gets_reason_and_comment(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="needs-owner")
    hub.event(1, "needs-owner")
    core.guard_issue(cfg, hub.client("workflow"), 1)
    core.guard_issue(cfg, hub.client("workflow"), 1)
    record, = core.records(cfg, hub.client().comments(1), 1)
    assert record["reason"] == "owner_requested_stop"


@pytest.mark.parametrize("target", ["needs-owner", "needs-primary", "blocked"])
def test_runner_stop_then_guard_preserves_runner_reason(tmp_path, target):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-review")
    record = core.public_record(cfg, 1, "issue-1-event-101", 1, target,
                                reason="reviewer_reported_blocked", event=101)
    core.queue(cfg, record)
    core.flush(cfg, hub.client())
    core.guard_issue(cfg, hub.client("workflow"), 1)
    core.guard_issue(cfg, hub.client("workflow"), 1)
    recs = core.records(cfg, hub.client().comments(1), 1)
    assert not [r for r in recs if r["job"] == "label-stop"]
    assert len(recs) == 1 and recs[0]["reason"] == "reviewer_reported_blocked"
    assert "owner_requested_stop" not in hub.client().comments(1)[0]["body"]


def test_rejection_history_recheck_outage_removes_label_and_recovers(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    hub.event(1, "approved")  # Ambiguous same-second approval events.
    client = hub.client("workflow")
    events = client.events
    reads = 0

    def fail_recheck(number):
        nonlocal reads
        reads += 1
        if reads > 1:
            raise core.Unavailable("synthetic history recheck outage")
        return events(number)

    monkeypatch.setattr(client, "events", fail_recheck)
    with pytest.raises(core.Unavailable):
        core.attest_approval(cfg, client, approval_event(cfg, hub))
    assert {"name": "status:approved"} not in hub.issues[1]["labels"]
    explanation, = client.comments(1)
    assert "Approval could not be attested" in explanation["body"]
    assert "add it again" in explanation["body"]
    assert "synthetic" not in explanation["body"] and cfg["state_dir"] not in explanation["body"]
    assert not core.records(cfg, client.comments(1), 1)

    monkeypatch.setattr(client, "events", events)
    core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "needs-owner"
    latest = hub.event(1, "approved")
    fresh = approval_event(cfg, hub)
    core.attest_approval(cfg, client, fresh)
    core.attest_approval(cfg, client, fresh)
    proofs = [r for r in core.records(cfg, client.comments(1), 1) if r["kind"] == "approval"]
    assert len(proofs) == 1 and proofs[0]["event"] == latest["id"]


@pytest.mark.parametrize("target", ["needs-owner", "needs-primary", "blocked"])
def test_same_second_repeated_stop_is_deduplicated_by_event(tmp_path, target):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state=target)
    # The fixture's initial stop is Runner-set. Owner manually reasserts it;
    # both notices tested here must describe actual manual label events.
    hub.event(1, target)
    client = hub.client("workflow")
    first = hub.events_by_issue[1][-1]
    core.guard_issue(cfg, client, 1)
    hub.event(1, "approved")
    if target == "needs-primary":
        for status in ["dispatched", "in-progress", "committed", "in-review"]:
            hub.event(1, status, "runner")
        hub.event(1, target, "runner")
    second = hub.event(1, target)
    assert second["created_at"] == first["created_at"]
    core.guard_issue(cfg, client, 1)
    core.guard_issue(cfg, client, 1)
    records = [r for r in core.records(cfg, client.comments(1), 1)
               if r["to"] == target and r["job"] == "label-stop"]
    assert [r["event"] for r in records] == [first["id"], second["id"]]
    assert all(r["reason"] == "owner_requested_stop" for r in records)
    assert all("owner:" in core.record_body(r).lower() for r in records)


def test_rejection_recheck_outage_keeps_newer_proven_approval(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    hub.event(1, "approved")
    client = hub.client("workflow")
    event = approval_event(cfg, hub)
    comments, events = client.comments, client.events
    reads = 0
    newer = None

    def advance_before_proof_read(number):
        nonlocal newer
        if newer is None:
            hub.event(1, "needs-owner", "runner")
            newer = hub.event(1, "approved")
            # Simulate another guard publishing proof during this read without
            # recursively acquiring this invocation's local approval lock.
            core._attest_approval(cfg, hub.client("workflow"), approval_event(cfg, hub))
        return comments(number)

    def fail_recheck(number):
        nonlocal reads
        reads += 1
        if reads > 1:
            raise core.Unavailable("synthetic history recheck outage")
        return events(number)

    monkeypatch.setattr(client, "comments", advance_before_proof_read)
    monkeypatch.setattr(client, "events", fail_recheck)
    with pytest.raises(core.Unavailable, match="current approval preserved"):
        core.attest_approval(cfg, client, event)
    assert core.state(hub.issues[1]) == "approved"
    assert not any(call[0] == "DELETE" for call in hub.calls)
    proofs = [r for r in core.records(cfg, comments(1), 1) if r["kind"] == "approval"]
    assert len(proofs) == 1 and proofs[0]["event"] == newer["id"]
    assert "snapshot was ignored" in comments(1)[-1]["body"]


def test_unavailable_event_read_rejection_survives_recovery(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    client = hub.client("workflow")
    events = client.events

    def unavailable(*args):
        raise core.Unavailable("synthetic event read outage")

    monkeypatch.setattr(client, "events", unavailable)
    with pytest.raises(core.Unavailable, match="evidence unavailable"):
        core.attest_approval(cfg, client, approval_event(cfg, hub))
    assert {"name": "status:approved"} not in hub.issues[1]["labels"]
    monkeypatch.setattr(client, "events", events)
    core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "needs-owner"
    hub.event(1, "approved")
    core.attest_approval(cfg, client, approval_event(cfg, hub))
    core.guard_issue(cfg, client, 1)
    assert core.state(hub.issues[1]) == "approved"


def test_failed_label_removal_still_explains_approval_failure(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue()
    hub.event(1, "approved")
    client = hub.client("workflow")
    request = client.request

    def cannot_remove(method, path, data=None):
        if method == "DELETE":
            raise core.Unavailable("synthetic removal failure")
        return request(method, path, data)

    monkeypatch.setattr(client, "request", cannot_remove)
    with pytest.raises(core.Unavailable, match="removal failure"):
        core.attest_approval(cfg, client, approval_event(cfg, hub))
    comment, = client.comments(1)
    assert "could not confirm removal" in comment["body"]
    assert "remove that label yourself" in comment["body"]


@pytest.mark.parametrize("kind", sorted(product.OWNER_DECISIONS | {"unknown", "clarification"}))
def test_product_stop_has_explanation(tmp_path, kind):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="draft")
    product.answer(cfg, dict(id="decision", issue=1, kind=kind), hub.client("product"))
    comment, = hub.client().comments(1)
    record, = core.records(cfg, [comment], 1)
    assert record["reason"] in core.STOP_REASONS and "Owner:" in comment["body"]


@pytest.mark.parametrize("standup", [False, True])
def test_poll_time_is_public_pinned_and_updated_in_place(tmp_path, standup):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    if standup:
        cfg["digest_config"] = "synthetic-config-reference"
        issue = hub.issue(body="<!-- agentic-digest-v1:synthetic -->")
        issue.update(user={"login": cfg["actors"]["product"]}, labels=[{"name": "report:standup"}])
    service.poll(cfg, hub.client(), clock=lambda: -500)
    service.poll(cfg, hub.client(), clock=lambda: 200)
    assert len(hub.issues) == 1
    comment, = hub.client().comments(1)
    assert "1970-01-01T00:03:20+00:00" in comment["body"] and comment["pin"]
    assert "private" not in comment["body"] and cfg["state_dir"] not in comment["body"]
    assert sum(call[0] == "PUT" for call in hub.calls) == 1
    assert core.read(Path(cfg["state_dir"]) / "public-heartbeat.json")["last_poll"] == 200


def test_heartbeat_ambiguous_issue_create_recovers_without_duplicate(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.fail_write = "after"
    service.poll(cfg, hub.client(), clock=lambda: 100)
    assert core.read(Path(cfg["state_dir"]) / "public-heartbeat-failure.json") == {
        "exception_class": "Uncertain"}
    hub.fail_write = None
    service.poll(cfg, hub.client(), clock=lambda: 200)
    assert len(hub.issues) == 1 and len(hub.client().comments(1)) == 1


@pytest.mark.parametrize("failure", ["before", "after"])
def test_heartbeat_comment_create_recovers_without_duplicate(tmp_path, monkeypatch, failure):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    client = hub.client()
    request = client.request

    def fail_comment(method, path, data=None):
        hub.fail_write = failure if path.endswith("/comments") else None
        return request(method, path, data)

    monkeypatch.setattr(client, "request", fail_comment)
    service.poll(cfg, client, clock=lambda: 100)
    hub.fail_write = None
    monkeypatch.setattr(client, "request", request)
    service.poll(cfg, client, clock=lambda: 200)
    assert len(hub.issues) == 1 and len(client.comments(1)) == 1


def test_heartbeat_uncertain_absent_create_is_retried(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    client = hub.client()
    calls = []

    def lost(*args):
        calls.append(args)
        raise core.Uncertain("synthetic lost reply without creation")

    monkeypatch.setattr(client, "request", lost)
    service.poll(cfg, client, clock=lambda: 100)
    service.poll(cfg, client, clock=lambda: 200)
    assert len(calls) == 2


def test_heartbeat_is_published_before_builder_processing(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)

    def after_heartbeat():
        assert "last poll" in hub.client().comments(1)[0]["body"]
        raise RuntimeError("synthetic long-running builder boundary")

    monkeypatch.setattr(service, "runner_module", after_heartbeat)
    with pytest.raises(RuntimeError, match="builder boundary"):
        service.poll(cfg, hub.client(), clock=lambda: 100)


@pytest.mark.parametrize("error", [core.Unavailable, core.Uncertain, RuntimeError])
def test_any_heartbeat_failure_records_class_and_still_dispatches(tmp_path, monkeypatch, error):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    publish = service.publish_poll

    def fail(*args):
        raise error("synthetic private detail must not be recorded")

    monkeypatch.setattr(service, "publish_poll", fail)
    assert service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100) == [
        "issue-1-event-101"]
    receipt = Path(cfg["state_dir"]) / "public-heartbeat-failure.json"
    assert core.read(receipt) == {"exception_class": error.__name__}
    monkeypatch.setattr(service, "publish_poll", publish)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200)
    assert not receipt.exists()
    assert core.read(Path(cfg["state_dir"]) / "public-heartbeat.json")["last_poll"] == 200


@pytest.mark.parametrize("artifact", ["issue", "comment"])
def test_deleted_heartbeat_with_legacy_intent_recreates_and_dispatches(
        tmp_path, monkeypatch, artifact):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    client = hub.client()
    service.publish_poll(cfg, client, client.pages("/issues?state=all"), 0)
    path = Path(cfg["state_dir"]) / "public-heartbeat.json"
    journal = core.read(path)
    number = journal["issue"]
    # Reproduce state written by the old service, including its sticky intents.
    journal.update(issue_attempted=True, comment_attempted_for=number)
    core.save(path, journal)
    hub.comments_by_issue[number].clear()
    if artifact == "issue":
        del hub.issues[number]
    assert service.poll(cfg, client, run_jobs=False, clock=lambda: 100) == [
        "issue-1-event-101"]
    journal = core.read(path)
    assert journal["last_poll"] == 100
    assert client.comments(journal["issue"])[0]["pin"]
    assert "issue_attempted" not in journal and "comment_attempted_for" not in journal


@pytest.mark.parametrize("artifact", ["issue", "comment"])
def test_ambiguous_absent_heartbeat_recreated_on_next_poll(
        tmp_path, monkeypatch, artifact):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    client = hub.client()
    request = client.request
    failures = []

    def lost(method, path, data=None):
        target = (path == "/issues" if artifact == "issue" else
                  path.endswith("/comments") and "agentic-last-poll-v1" in (data or {}).get("body", ""))
        if method == "POST" and target and not failures:
            failures.append(True)
            raise core.Uncertain("synthetic lost create without persistence")
        return request(method, path, data)

    monkeypatch.setattr(client, "request", lost)
    assert service.poll(cfg, client, run_jobs=False, clock=lambda: 100) == [
        "issue-1-event-101"]
    service.poll(cfg, client, run_jobs=False, clock=lambda: 200)
    journal = core.read(Path(cfg["state_dir"]) / "public-heartbeat.json")
    assert journal["last_poll"] == 200
    assert client.comments(journal["issue"])[0]["pin"]


def test_duplicate_heartbeat_comments_update_only_oldest(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    client = hub.client()
    service.poll(cfg, client, clock=lambda: -500)
    original = hub.comments_by_issue[1][0]
    duplicate = copy.deepcopy(original)
    duplicate["id"] += 10
    hub.comments_by_issue[1].insert(0, duplicate)
    before = copy.deepcopy(duplicate)
    service.poll(cfg, client, clock=lambda: 200)
    assert duplicate == before
    assert "00:03:20" in original["body"]
    assert len(client.comments(1)) == 2


@pytest.mark.parametrize("field", ["summary", "finding", "question"])
@pytest.mark.parametrize("mention", ["@someone", "@org/team"])
def test_agent_mentions_are_posted_inert(tmp_path, field, mention):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-review")
    text = "Please ask " + mention + " about the check."
    job = stopped_job(**({"owner_question": text} if field == "question" else {"summary": text}))
    if field == "finding":
        job["worker"].pop("summary")
        job["review"] = dict(findings=[dict(severity="P1", criterion="AC-1", detail=text)])
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    expected = text.replace("@", "@\u200d")
    assert "> " + expected in comment["body"]
    assert mention not in comment["body"]
    record, = core.records(cfg, [comment], 1)
    if field == "question":
        assert record["owner_question"] == expected
    elif field == "summary":
        assert record["stop_details"]["summary"] == expected
    else:
        assert record["stop_details"]["findings"][0]["detail"] == expected


def test_public_quote_mentions_are_idempotent_and_email_keeps_meaning(tmp_path):
    cfg = policy(tmp_path)
    text = "Contact person@example.invalid or @someone and @org/team. Also .@other and a@org/team."
    expected = ("Contact person@example.invalid or @\u200dsomeone and @\u200dorg/team. "
                "Also .@\u200dother and a@\u200dorg/team.")
    assert core.public_quote(cfg, text, 2000) == expected
    assert core.public_quote(cfg, expected, 2000) == expected


def test_optional_result_fields_accept_legacy_and_block_commit_on_question():
    worker = fixtures.result("blocked")
    fixtures.runner.validate_result(worker, "worker")
    worker.update(owner_question="May I change the scope?", failed_tests={"count": 1, "names": ["test_one"]})
    fixtures.runner.validate_result(worker, "worker")
    assert "owner_question" in fixtures.runner.schema("worker", lifecycle=True)["properties"]
    assert "owner_question" in fixtures.runner.schema("worker")["properties"]
    worker["status"] = "ready_for_review"
    with pytest.raises(ValueError, match="blocked result"):
        fixtures.runner.validate_result(worker, "worker")
    assert "Owner decisions" in fixtures.runner.LIFECYCLE_NOTES["worker"]
    assert "owner_question" in json.dumps(fixtures.runner.schema("worker", lifecycle=True))


def test_next_builder_receives_owner_decisions_and_instruction_to_read_them(setup):
    cfg, _, _, job = setup
    decision = "### Owner decisions\nKeep the current dependency."
    job["assignment"]["task_text"] += "\n\n" + decision
    prompt = fixtures.runner.prompt_for(cfg, job, "worker")
    assert decision in prompt
    assert "Read the story's Owner decisions section before building" in prompt


def test_non_question_stop_posts_builder_summary_and_roundtrips(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-progress")
    summary = "I tried the build. A required compiler was unavailable. I need the operator to restore it."
    job = stopped_job(summary=summary)
    core.sync_job(cfg["config_path"], job, hub.client())
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    assert "> " + summary in comment["body"]
    record, = core.records(cfg, [comment], 1)
    assert record["stop_details"]["summary"] == summary


@pytest.mark.parametrize("status", ["needs_primary_review", "needs_owner", "blocked"])
def test_post_review_stop_posts_all_open_findings(tmp_path, status):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-review")
    job = stopped_job()
    job.update(status=status, review=dict(status="needs_changes", findings=[
        dict(severity="P1", path="example.py", criterion="AC-1", detail="The stop summary is missing."),
        dict(severity="P2", path="example.py", detail="AC-2: The finding omits its criterion."),
    ]))
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    assert "Open finding: P1 — AC-1\n> The stop summary is missing." in comment["body"]
    assert "Open finding: P2 — AC-2\n> AC-2: The finding omits its criterion." in comment["body"]
    record, = core.records(cfg, [comment], 1)
    assert len(record["stop_details"]["findings"]) == 2


def test_empty_finding_criterion_validates_and_stop_recovers_description_ac_ids(tmp_path):
    review = fixtures.result("needs_changes", "reviewer")
    review["findings"] = [dict(severity="P1", path="example.py", criterion="",
                               detail="AC-2 and AC-4 fail; AC-2 also needs recovery.")]
    fixtures.runner.validate_result(review, "reviewer")
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-review")
    job = stopped_job()
    job.update(status="needs_primary_review", review=review)
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    assert "Open finding: P1 — AC-2, AC-4\n> " in comment["body"]
    record, = core.records(cfg, [comment], 1)
    assert record["stop_details"]["findings"][0]["criterion"] == "AC-2, AC-4"


def test_findings_limit_is_visible_and_does_not_include_old_review(tmp_path):
    cfg = policy(tmp_path)
    job = stopped_job()
    job.update(status="needs_primary_review", review=dict(status="needs_changes", findings=[
        dict(severity="P1", criterion="AC-2", detail=f"Open defect {i}") for i in range(13)]),
        review_history=[dict(result=dict(findings=[dict(severity="P0", detail="Resolved defect")]))])
    record, = core.job_records(cfg, job)
    body = core.record_body(record)
    assert body.count("Open finding:") == 10 and "and 3 more" in body
    assert "Open defect 10" not in body and "Resolved defect" not in body


def test_commit_refusal_posts_reason_and_relative_path(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-progress")
    job = stopped_job()
    job["commit_refusals"] = [dict(reason="denied_path", paths=[".github/workflows/example.yml"])]
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    assert "denied_path" in comment["body"] and ".github/workflows/example.yml" in comment["body"]
    assert "owner-delivered PR" in comment["body"] and "execution_failed" not in comment["body"]
    record, = core.records(cfg, [comment], 1)
    assert record["reason"] == "commit_refused"


@pytest.mark.parametrize("private", [
    "/" + "Users/alice/project/file.py", "/private/synthetic/file.py",
    "sk-" + "x" * 25, "token=" + "x" * 24,
    "/" + "home/alice/project " + "private-content: " + "allow",
    "owner-fixture", "<!-- agentic-lifecycle-v1",
])
def test_private_stop_details_are_replaced_and_remaining_prose_posts(tmp_path, private):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-progress")
    job = stopped_job(summary=f"Tried {private}. Need a compiler.")
    job["review"] = dict(findings=[dict(severity="P1", criterion="AC-1", detail=job["worker"]["summary"])])
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    prose = comment["body"].split(core.PREFIX)[0]
    assert private not in prose and "Need a compiler." in prose
    assert comment["body"].count(core.PREFIX) == 1
    assert "[removed:" in comment["body"] or "[less-than]" in comment["body"]
    record, = core.records(cfg, [comment], 1)
    assert record["stop_details"]["summary"] in comment["body"]


@pytest.mark.parametrize("key_type", ["", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "])
@pytest.mark.parametrize("terminated", [True, False])
def test_private_key_blocks_are_removed_from_posted_summaries_and_findings(
        tmp_path, key_type, terminated):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-review")
    header = "-----BEGIN " + key_type + "PRIVATE KEY" + "-----"
    footer = "-----END " + key_type + "PRIVATE KEY" + "-----"
    # Synthetic payload longer than either quote limit verifies redaction first.
    payload = "synthetic-key-payload\n" * 100
    text = "I tried the check.\n" + header + "\n" + payload
    if terminated:
        text += footer + "\nI need the operator to restore the compiler."
    else:
        text += "Unterminated material must also be withheld."
    expected = "I tried the check.\n[removed: private key]"
    if terminated:
        expected += "\nI need the operator to restore the compiler."
    job = stopped_job(summary=text)
    job.update(status="needs_primary_review", review=dict(status="needs_changes", findings=[
        dict(severity="P1", criterion="AC-4", detail=text)]))
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    record, = core.records(cfg, [comment], 1)
    assert record["stop_details"]["summary"] == expected
    assert record["stop_details"]["findings"][0]["detail"] == expected
    assert "> " + expected.replace("\n", "\n> ") in comment["body"]
    for private in (header, footer, "synthetic-key-payload", "Unterminated material"):
        assert private not in comment["body"]


def test_overlong_summary_and_finding_are_cut_with_visible_markers(tmp_path):
    cfg = policy(tmp_path)
    job = stopped_job(summary="s" * 1600)
    job["review"] = dict(findings=[dict(severity="P1", criterion="AC-2", detail="d" * 700)])
    record, = core.job_records(cfg, job)
    details = record["stop_details"]
    assert len(details["summary"]) == 1500 and details["summary"].endswith(" [truncated]")
    assert len(details["findings"][0]["detail"]) == 600
    assert details["findings"][0]["detail"].endswith(" [truncated]")
    assert len(core.record_body(record)) < 65536


def test_fixed_notes_declare_public_summary_and_finding_descriptions():
    for role in ("worker", "reviewer"):
        note = fixtures.runner.LIFECYCLE_NOTES[role]
        assert "public" in note
        for forbidden in ("paths", "account names", "secrets", "prompt text", "log excerpts"):
            assert forbidden in note
    review = fixtures.result("needs_changes", "reviewer")
    review["findings"][0]["criterion"] = "AC-2"
    fixtures.runner.validate_result(review, "reviewer")
    assert "criterion" in fixtures.runner.schema("reviewer")["properties"]["findings"]["items"]["properties"]



def test_maximum_public_stop_stays_bounded_and_refusal_overflow_is_visible(tmp_path):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    hub.issue(state="in-review")
    job = stopped_job(summary="😀\n" * 1000)
    job["review"] = dict(findings=[dict(severity="P1", criterion="AC-2", detail="😀\n" * 400)
                                   for _ in range(11)])
    job["commit_refusals"] = [dict(reason="file_count_limit", paths=[
        f"docs/{i}/" + "x" * 500 for i in range(100)])]
    core.sync_job(cfg["config_path"], job, hub.client())
    comment, = hub.client().comments(1)
    assert len(comment["body"].encode()) < 65536
    assert "more refused paths [truncated]" in comment["body"]
    record, = core.records(cfg, [comment], 1)
    assert record["stop_details"]["more"] == 1
