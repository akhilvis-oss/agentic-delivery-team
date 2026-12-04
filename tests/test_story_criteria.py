"""Approved criteria must survive the runner's existing PR body grammar."""

from pathlib import Path

import pytest

from lifecycle import core
from test_delivery_draft import delivery, drafting, set_story, setup  # noqa: F401
from test_runner_integration import STORY, advance, integration, runner


def with_sample(lines, *, close=True):
    fence = "```"
    block = f"  {fence}text\n{lines}\n"
    if close:
        block += f"  {fence}\n"
    return STORY.replace("- AC-2:", block + "- AC-2:")


@pytest.mark.parametrize("heading", ["##", "###"], ids=["product", "issue-form"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("case", ["title", "peer", "top-level", "delimiter", "row", "unclosed"])
def test_fenced_criteria_that_change_parsing_are_refused(heading, newline, case):
    if case == "title":
        story = "~~~markdown\n## Acceptance criteria\n- AC-10: Sample.\n~~~\n\n" + STORY
    else:
        samples = {"peer": f"{heading} Notes", "top-level": "# Run it",
                   "delimiter": "---", "row": "- AC-10: Sample.", "unclosed": "{}"}
        story = with_sample(samples[case], close=case != "unclosed")
    story = story.replace("## Acceptance criteria", heading + " Acceptance criteria")
    story = story.replace("## Out of scope", heading + " Out of scope").replace("\n", newline)

    with pytest.raises(integration.DraftRefused, match="^story_criteria_unreadable$"):
        integration.criteria(story)


@pytest.mark.parametrize("story", [
    with_sample('{"key": "value"}'),
    with_sample("#include <stdio.h>"),
    with_sample("### Deeper heading"),
    with_sample("  ## Indented heading"),
    STORY.replace("- AC-2:", "    ## Indented code\n- AC-2:"),
    STORY + "\n\n~~~\n- AC-10: Example after the section.\n~~~",
])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_harmless_criteria_samples_keep_original_bytes(story, newline):
    expected = story.split("\n", 1)[1].split("\n\n## Out of scope", 1)[0]

    original, ids = integration.criteria(story.replace("\n", newline))

    assert original == expected.replace("\n", newline)
    assert ids == ["AC-1", "AC-2"]


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_harmless_issue_form_fences_keep_original_bytes(fence, newline):
    expected = newline.join([
        "- AC-1: Preserve the sample.", f"{fence}markdown", "#### Deeper heading",
        fence, "- AC-2: Keep both criteria.",
    ])
    story = newline.join(["### Acceptance criteria", expected, "", "### Out of scope", "Other work."])

    original, ids = integration.criteria(story)

    assert original == expected
    assert ids == ["AC-1", "AC-2"]


@pytest.mark.parametrize("heading", ["##", "###"], ids=["product", "issue-form"])
def test_draft_stops_when_criteria_have_no_ac_lines(drafting, monkeypatch, heading):  # noqa: F811
    case, state = drafting
    config, _, job, client = case
    set_story(case, monkeypatch, f"{heading} Out of scope\nOther work.",
              story=f"{heading} Acceptance criteria\nDescribe the outcome.")

    with pytest.raises(integration.DraftRefused, match="^story_criteria_unreadable$"):
        integration.draft(runner, config, job, {"repository": "example/kit"},
                          config["integration"], client, "synthetic-receipt")

    assert not state["reads"]
    assert not client.pushed and not client.writes and client.pr is None


@pytest.mark.parametrize("story", [
    "## Acceptance criteria\nDescribe the outcome.",
    "## Acceptance criteria\n- AC-1: First.\n- AC-1: Repeated.",
])
def test_legacy_body_uses_criteria_stop(drafting, monkeypatch, story):  # noqa: F811
    case, _ = drafting
    config, _, job, _ = case
    set_story(case, monkeypatch, "## Notes\nApproved.", story=story)

    with pytest.raises(integration.DraftRefused, match="^story_criteria_unreadable$"):
        integration.body_for(runner, config, job, {"repository": "example/kit"},
                             config["integration"], "synthetic-receipt")


def test_unpushed_legacy_delivery_checks_criteria_without_redrafting(drafting, monkeypatch):  # noqa: F811
    case, state = drafting
    config, path, job, client = case
    set_story(case, monkeypatch, "## Notes\nApproved.", story=with_sample("---"))
    job["integration"] = {"stage": "new"}
    runner.save_job(config, path, job)

    advance(case)

    assert job["integration"]["reason"] == "story_criteria_unreadable"
    assert not client.pushed and not client.writes and client.pr is None
    assert not state["reads"]


@pytest.mark.parametrize("tier", integration.TIERS)
def test_fenced_criteria_stop_before_any_delivery_write(drafting, monkeypatch, tier):  # noqa: F811
    case, state = drafting
    config, _, job, client = case
    state["paths"] = ["application.py"]
    config["integration"]["declared_tier"] = tier
    set_story(case, monkeypatch, "## Notes\nApproved.", story=with_sample("---"))

    advance(case)

    assert job["integration"]["reason"] == "story_criteria_unreadable"
    assert not client.pushed and not client.writes and client.pr is None
    assert not state["reads"]


def test_harmless_criteria_with_ids_keep_original_evidence(drafting, monkeypatch):  # noqa: F811
    case, state = drafting
    _, _, job, client = case
    state["rules"]["requirement_ids"] = {"pattern": "REQ-[0-9]+", "allowed": None}
    story = with_sample("#include <stdio.h>\n### Deeper heading\n  ## Indented heading")
    set_story(case, monkeypatch, "## Requirement IDs\n- AC-1: REQ-1\n- AC-2: REQ-2", story=story)

    advance(case)

    assert job["integration"]["reason"] == "owner_merge_required"
    expected = story.split("\n", 1)[1].split("\n\n## Out of scope", 1)[0]
    assert expected in client.pr["body"]
    assert integration.load_gate().validate(client.pr, state["paths"], state["rules"]) == []


def test_delivery_enabled_stops_before_first_agent_without_gate_rules(setup, monkeypatch):  # noqa: F811
    config, state, _, _ = setup
    config.update(lifecycle_config=str(state / "synthetic-lifecycle.json"),
                  integration={"enabled": True, "declared_tier": "standard"})
    lifecycle = runner.lifecycle_api()
    monkeypatch.setattr(lifecycle, "load_config", lambda _: {"pushback": {"max_correction_rounds": 2}})
    monkeypatch.setattr(lifecycle, "sync_job", lambda *_: None)
    issue = {"issue": 1, "event": 2, "primary": False}
    path = runner.enqueue(config, "criteria-story", with_sample("- AC-10: Example."),
                          github_number=1, lifecycle=issue)
    monkeypatch.setattr(runner, "execute", lambda *_: pytest.fail("unexpected agent session"))

    runner.run_once(config, task_id="criteria-story")

    job = runner.read(path)
    assert job["status"] == "blocked" and job["round"] == 0
    assert job["blocked_reason"] == runner.block_reason("story_criteria_unreadable")


def test_criteria_stop_reason_is_consistent_and_documented():
    code = "story_criteria_unreadable"
    expected = (
        "The story's acceptance criteria can't be read reliably: a code block inside them contains a "
        "heading, a `---` line or an AC line, or the AC lines are missing or repeated. Owner: move "
        "code samples like that out of Acceptance criteria, then re-approve."
    )
    assert integration.REASONS[code] == core.STOP_REASONS[code] == expected
    assert runner.block_reason(code) == {"reason_code": code, "reason": expected}
    assert core.STOP_KINDS[code] == "Needs a fix"
    guide = Path(__file__).resolve().parents[1] / "starter-kit/docs/troubleshooting.md"
    assert f"| Needs a fix | `{code}` |" in guide.read_text()
