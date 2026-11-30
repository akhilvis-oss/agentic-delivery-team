"""Support issues stay outside the lifecycle until a status label has been applied."""

import copy
from pathlib import Path
import re

import pytest

from lifecycle import core
from test_lifecycle import Hub, policy

ROOT = Path(__file__).resolve().parents[1]
FORMS = ROOT / ".github" / "ISSUE_TEMPLATE"


@pytest.mark.parametrize("label", ["bug", "question"])
@pytest.mark.parametrize("action", ["opened", "edited", "guard_issue"])
def test_untracked_support_issues_have_no_guard_side_effects(tmp_path, monkeypatch, label, action):
    assert re.search(rf"^labels: \[{label}\]$", (FORMS / f"{label}.yml").read_text(), re.M)
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue(state="draft")
    issue["user"] = {"login": "reporter-fixture"}
    issue["labels"] = [{"name": label}]
    client = hub.client("workflow")
    if action == "guard_issue":
        assert not core.guard_issue(cfg, client, 1)
    else:
        event = {"repository": {"full_name": cfg["repository"]}, "action": action,
                 "issue": copy.deepcopy(issue), "changes": {"body": {"from": "old text"}}}
        path = tmp_path / "event.json"
        core.save(path, event)
        monkeypatch.setattr(core, "GitHub", lambda *args: client)
        monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
        assert core.main(["--config", cfg["config_path"], "guard-event", "--event", str(path)]) == 0
    assert hub.calls == []
    assert hub.comments_by_issue[1] == []
    assert issue["labels"] == [{"name": label}]
    assert not Path(cfg["state_dir"]).exists()


@pytest.mark.parametrize("label", ["bug", "question"])
def test_support_label_cannot_bypass_existing_story_history(tmp_path, label):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    issue = hub.issue(state="in-review")
    # Even after status labels have been removed, the issue is still a story.
    issue["labels"] = [{"name": label}]
    client = hub.client("workflow")
    assert core.guard_issue(cfg, client, 1)
    assert core.state(client.issue(1)) == "in-review"
