"""Approval changes between attestation and the outbox history read."""

import hashlib
from pathlib import Path
from unittest.mock import ANY, Mock, call, patch

import pytest

from lifecycle import core
from test_approval_diagnostics import approval
from test_lifecycle import Crash, WHEN


def remove_label(hub, name):
    hub.counter += 1
    hub.events_by_issue[1].append(dict(
        id=hub.counter, event="unlabeled", label={"name": name},
        actor={"login": hub.cfg["actors"]["owner"]}, created_at=WHEN,
    ))
    labels = hub.issues[1]["labels"]
    labels.remove({"name": name})


@pytest.mark.parametrize("readded_by", [None, "product", "owner"])
def test_removal_during_approval_publication(tmp_path, readded_by):
    cfg, hub, event = approval(tmp_path)
    client = hub.client("workflow")
    events = client.events

    def history(number):
        # The issue still showed approved when flush read it.
        if client.events.call_count == 2:
            remove_label(hub, "status:approved")
            if readded_by == "owner":
                hub.issues[1]["body"] = "Revised scope."
            if readded_by:
                hub.event(1, "approved", readded_by)
        return events(number)

    client.events = Mock(side_effect=history)
    with pytest.raises(core.Unavailable):
        core.attest_approval(cfg, client, event)
    assert core.records(cfg, client.comments(1), 1) == []
    if readded_by == "owner":
        assert core.status_labels(client.issue(1)) == ["status:approved"]
        fresh = hub.events_by_issue[1][-1]
        snapshot = client.issue(1)
        core.guard_issue_event(cfg, client, 1, dict(event, issue=snapshot))
        proof, = core.records(cfg, client.comments(1), 1)
        assert proof["kind"] == "approval"
        assert proof["approved_by"] == cfg["actors"]["owner"]
        assert proof["event"] == fresh["id"]
        assert proof["scope_sha256"] == hashlib.sha256(snapshot["body"].encode()).hexdigest()
        assert core.state(client.issue(1)) == "approved"
        assert core.status_labels(client.issue(1)) == ["status:approved"]
    else:
        assert core.status_labels(client.issue(1)) == []
        core.guard_issue(cfg, client, 1)
        stop, = core.records(cfg, client.comments(1), 1)
        assert stop["reason"] == "approval_not_attested"
        assert core.state(client.issue(1)) == "needs-owner"
        assert core.status_labels(client.issue(1)) == ["status:needs-owner"]


def test_retry_after_approval_label_removed(tmp_path):
    cfg, hub, event = approval(tmp_path)
    client = hub.client("workflow")
    with patch.object(client, "events", side_effect=[client.events(1), Crash]):
        with pytest.raises(Crash):
            core.attest_approval(cfg, client, event)
    path, = (Path(cfg["state_dir"]) / "outbox").glob("*.json")
    assert core.read(path)["status"] == "pending"
    remove_label(hub, "status:approved")
    core.flush(cfg, client)
    assert core.read(path)["status"] == "superseded"
    assert client.comments(1) == []
    assert core.status_labels(client.issue(1)) == []


def test_valid_approval_requests_with_unrelated_removal(tmp_path):
    cfg, hub, event = approval(tmp_path)
    hub.issues[1]["labels"].append({"name": "status:draft"})
    remove_label(hub, "status:draft")
    client = Mock(wraps=hub.client("workflow"), role="workflow")
    assert_valid_approval_requests(cfg, hub, event, client)


@pytest.mark.parametrize("label", [None, "status:approved"])
def test_older_malformed_removal_allows_publication(tmp_path, label):
    cfg, hub, event = approval(tmp_path)
    client = Mock(wraps=hub.client("workflow"), role="workflow")
    approved, = hub.events_by_issue[1]
    older = dict(id=approved["id"] - 1, event="unlabeled", label=label)
    client.events.side_effect = [[approved], [older, approved]]
    assert_valid_approval_requests(cfg, hub, event, client)


def assert_valid_approval_requests(cfg, hub, event, client):
    core.attest_approval(cfg, client, event)
    assert client.method_calls == [
        call.events(1), call.issue(1), call.comments(1),
        call.issue(1), call.comments(1), call.issue(1), call.events(1),
        call.request("POST", "/issues/1/comments", ANY),
    ]
    proof, = core.records(cfg, hub.comments_by_issue[1], 1)
    assert proof["kind"] == "approval"
    assert proof["event"] == hub.events_by_issue[1][0]["id"]


def test_malformed_removal_does_not_hide_later_removal(tmp_path):
    cfg, hub, event = approval(tmp_path)
    client = hub.client("workflow")
    approved, = client.events(1)
    malformed = dict(id=approved["id"] + 1, event="unlabeled", label="status:approved")
    removed = dict(id=approved["id"] + 2, event="unlabeled", label={"name": "status:approved"})
    final = [approved, malformed, removed]
    with patch.object(client, "events", side_effect=[[approved], final, final]):
        with pytest.raises(core.Unavailable):
            core.attest_approval(cfg, client, event)
    path, = (Path(cfg["state_dir"]) / "outbox").glob("*.json")
    assert core.read(path)["status"] == "superseded"
    assert core.records(cfg, client.comments(1), 1) == []
