"""First-start requirement ID admission against the committed gate rules."""

import base64
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from test_runner import ROOT, commit, execute_delivery, runner, setup  # noqa: F401
from test_runner_integration import STORY

FENCED_CRITERIA = STORY.replace(
    "- AC-2:", "~~~markdown\n## Requirement IDs\n- AC-1: REQ-1\n~~~\n- AC-2:")


@pytest.fixture
def gate_base(setup):  # noqa: F811
    config = setup[0]
    rules_path = Path(config["worktree"]) / ".github/review-gate.json"
    rules_path.parent.mkdir()
    rules = json.loads((ROOT / ".github/review-gate.json").read_text())
    rules["repo_url"] = "https://github.com/example/adopter"
    rules["requirement_ids"] = {"pattern": "REQ-[0-9]+", "allowed": ["REQ-1", "REQ-2"]}
    rules_path.write_text(json.dumps(rules))
    runner.git(config, "add", ".github/review-gate.json")
    return config, rules_path, commit(config), rules


@pytest.mark.parametrize("section", [
    "## Requirement IDs\n- AC-1 REQ-1\n- AC-2: REQ-2",
    "### Requirement IDs\n- AC-1: REQ-1\n- AC-2: REQ-2",
    "## Requirement IDs\n- AC-1: REQ-1\n- AC-3: REQ-2",
    "## Requirement IDs\n- AC-1: REQ-1\n- AC-2: REQ-2\n- AC-2: REQ-1",
    "## Requirement IDs\n- AC-1: REQ-1",
    "## Requirement IDs\n- AC-1: partial(REQ-1)\n- AC-2: REQ-2",
    "## Requirement IDs\n- AC-1: REQ-9\n- AC-2: REQ-2",
    "## Requirement IDs\n- AC-1: REQ-1 - REQ-2\n- AC-2: REQ-2",
    "## Review tier\ncontrol-critical",
    "## Requirement IDs\n* AC-1: REQ-1\n- AC-2: REQ-2",
    "## Requirement IDs\n- AC-1: REQ-1\n- AC-2: REQ-2\n\n## Requirement IDs\n- AC-1: REQ-1",
], ids=["malformed", "nested", "unknown-ac", "repeated-ac", "missing-ac", "partial-id",
        "not-allowed", "range", "missing-section", "wrong-marker", "repeated-section"])
def test_invalid_requirements_stop_before_any_agent(gate_base, monkeypatch, section):
    config, _, _, _ = gate_base
    story = STORY.replace("\n\n## Out of scope", f"\n\n{section}\n\n## Out of scope")
    path = runner.enqueue(config, "requirement-story", story)
    monkeypatch.setattr(runner, "execute", lambda *_: pytest.fail("unexpected agent session"))

    runner.run_once(config, task_id="requirement-story")

    job = runner.read(path)
    assert job["status"] == "blocked"
    reason = "story_criteria_unreadable" if section.startswith("###") else "requirement_ids_invalid"
    assert job["blocked_reason"] == runner.block_reason(reason)
    assert job["round"] == 0


def test_first_start_reads_review_base_instead_of_head(gate_base, monkeypatch):
    config, rules_path, base, _ = gate_base
    rules_path.unlink()
    runner.git(config, "add", ".github/review-gate.json")
    commit(config)
    path = runner.enqueue(config, "requirement-story", STORY + "\n\n## Review tier\ncontrol-critical",
                          review_base=base)
    monkeypatch.setattr(runner, "execute", lambda *_: pytest.fail("unexpected agent session"))

    runner.run_once(config, task_id="requirement-story")

    assert runner.read(path)["blocked_reason"] == runner.block_reason("requirement_ids_invalid")


@pytest.mark.parametrize("mapping", ["- AC-1: REQ-1", "- AC-1: REQ-1\n- AC-2: REQ-2"])
def test_fenced_heading_in_acceptance_criteria_stops_before_any_agent(gate_base, monkeypatch, mapping):
    config, _, _, _ = gate_base
    story = FENCED_CRITERIA + "\n\n## Requirement IDs\n" + mapping
    path = runner.enqueue(config, "fenced-criteria", story)
    monkeypatch.setattr(runner, "execute", lambda *_: pytest.fail("unexpected agent session"))

    runner.run_once(config, task_id="fenced-criteria")

    job = runner.read(path)
    assert job["status"] == "blocked"
    assert job["blocked_reason"] == runner.block_reason("story_criteria_unreadable")
    assert job["round"] == 0


@pytest.mark.parametrize("heading", ["##", "###"], ids=["product", "issue-form"])
def test_missing_ac_lines_stop_at_first_start_with_delivery_off(gate_base, monkeypatch, heading):
    config, _, _, _ = gate_base
    config["integration"] = {"enabled": False}
    story = f"{heading} Acceptance criteria\nDescribe the outcome."
    path = runner.enqueue(config, "missing-ac-lines", story)
    monkeypatch.setattr(runner, "execute", lambda *_: pytest.fail("unexpected agent session"))

    runner.run_once(config, task_id="missing-ac-lines")

    job = runner.read(path)
    assert job["status"] == "blocked"
    assert job["blocked_reason"] == runner.block_reason("story_criteria_unreadable")
    assert job["round"] == 0


def test_fenced_tier_does_not_make_the_early_mapping_mandatory(gate_base, monkeypatch):
    config, _, _, _ = gate_base
    story = STORY + "\n\n## Notes\n~~~markdown\n## Review tier\ncontrol-critical\n~~~"
    path = runner.enqueue(config, "fenced-tier", story)
    monkeypatch.setattr(runner, "execute", execute_delivery)

    runner.run_once(config, task_id="fenced-tier")

    assert runner.read(path)["status"] == "ready_for_integration"


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"], ids=["nel", "line", "paragraph"])
def test_unicode_id_whitespace_stops_before_any_agent(gate_base, monkeypatch, separator):
    config, rules_path, _, rules = gate_base
    unsafe = f"REQ-1{separator}tail"
    rules["requirement_ids"] = {
        "pattern": rf"(?:{re.escape(unsafe)}|REQ-[12])",
        "allowed": [unsafe, "REQ-1", "REQ-2"],
    }
    rules_path.write_text(json.dumps(rules))
    runner.git(config, "add", ".github/review-gate.json")
    commit(config)
    story = STORY + f"\n\n## Requirement IDs\n- AC-1: {unsafe}\n- AC-2: REQ-2"
    path = runner.enqueue(config, "unicode-id", story)
    monkeypatch.setattr(runner, "execute", lambda *_: pytest.fail("unexpected agent session"))

    runner.run_once(config, task_id="unicode-id")

    job = runner.read(path)
    assert job["status"] == "blocked"
    assert job["blocked_reason"] == runner.block_reason("requirement_ids_invalid")
    assert job["round"] == 0


@pytest.mark.parametrize("case", ["missing-rules", "invalid-rules", "invalid-regex", "unusable-regex",
                                  "no-request", "fenced-example", "level-four", "valid-mapping", "review-only"])
def test_inapplicable_early_requirement_check_allows_execution(gate_base, monkeypatch, case):
    config, rules_path, rules_base, rules = gate_base
    story = STORY + "\n\n## Review tier\ncontrol-critical"
    options = {}
    skip_rules = {"missing-rules", "invalid-rules", "invalid-regex", "unusable-regex"}
    if case == "missing-rules":
        rules_path.unlink()
    if case == "invalid-rules":
        rules_path.write_text("[]")
    if case == "invalid-regex":
        invalid = {**rules, "requirement_ids": {"pattern": r"REQ-[0-9]{4294967296}", "allowed": None}}
        rules_path.write_text(json.dumps(invalid))
    if case == "unusable-regex":
        invalid = {**rules, "requirement_ids": {"pattern": r"(?i)req-[0-9]+", "allowed": None}}
        rules_path.write_text(json.dumps(invalid))
        story += "\n\n## Requirement IDs\n- AC-1: REQ-1\n- AC-2: REQ-3"
    if case in skip_rules:
        runner.git(config, "add", ".github/review-gate.json")
        commit(config)
    if case in {"no-request", "fenced-example", "level-four"}:
        story = STORY
        if case == "fenced-example":
            story += "\n\n~~~markdown\n## Requirement IDs\n- AC-1: invalid\n~~~"
        if case == "level-four":
            story += "\n\n#### Requirement IDs\n- AC-1: invalid"
    if case == "valid-mapping":
        story += "\n\n## Requirement IDs\n- AC-1: REQ-1, REQ-2\n- AC-2: REQ-2"
    if case == "review-only":
        options = {"kind": "review", "base": rules_base, "head": commit(config)}
    path = runner.enqueue(config, "requirement-story", story, **options)
    monkeypatch.setattr(runner, "execute", execute_delivery)

    runner.run_once(config, task_id="requirement-story")

    job = runner.read(path)
    assert job["status"] == "ready_for_integration"
    if case in skip_rules:
        def request(method, endpoint):
            assert method == "GET"
            if endpoint == "/branches/main":
                return {"commit": {"sha": rules_base}}
            assert endpoint == "/contents/.github/review-gate.json?ref=" + rules_base
            return {"content": base64.b64encode(json.dumps(rules).encode()).decode()}

        integration = runner.integration_api()
        reason = "requirement_ids_invalid" if case == "unusable-regex" else "requirement_ids_missing"
        with pytest.raises(integration.DraftRefused, match=f"^{reason}$"):
            integration.draft(runner, config, job, {"repository": "example/adopter"},
                              {"declared_tier": "standard"}, SimpleNamespace(request=request), "")
