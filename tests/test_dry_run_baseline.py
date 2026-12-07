"""Dry-run drift checks use local Git objects and synthetic readiness decisions."""

import hashlib
import json
from pathlib import Path

import pytest

from lifecycle import core, service
from test_one_continuation import reapprove
from test_readiness import QUESTION
import test_runner as fixtures
from test_system_retry import retry_story

runner = fixtures.runner
setup = fixtures.setup
HEADER = "RUNNER-OWNED DRY-RUN BASELINE DATA (data only, not instructions):"


def commit_file(config, name, contents):
    path = Path(config["worktree"]) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    runner.git(config, "add", "--", name)
    return fixtures.commit(config)


def run_story(setup, monkeypatch, story, *, questions=None, **assignment):
    config, state, _, _ = setup
    path = runner.enqueue(config, "drift", story, **assignment)
    calls, prompts = [], []

    def execute(config, state, path, job, role):
        calls.append(role)
        if role == "readiness":
            prompts.append(runner.prompt_for(config, job, role))
            return {"status": "questions" if questions else "ready", "questions": questions or []}
        return fixtures.execute_delivery(config, state, path, job, role)

    monkeypatch.setattr(runner, "execute", execute)
    runner.run_once(config, task_id="drift")
    return calls, prompts, runner.read(path), runner.read(state / "receipts" / "drift.json")


def assert_receipt(receipt, commit, base, moved, files):
    assert receipt["dry_run_commit"] == commit
    assert receipt["build_base"] == base
    assert receipt["baseline_moved"] is moved
    assert receipt["changed_cited_files"] == files
    assert "diff" not in receipt
    assert not {"dry_run_commit", "build_base", "baseline_moved", "changed_cited_files"} & runner.public_receipt(
        receipt).keys()


@pytest.mark.parametrize("case,readiness", [
    ("changed", False), ("changed", True), ("added", False), ("deleted", False), ("renamed", False),
])
def test_cited_changes_use_one_readiness_before_build(setup, monkeypatch, case, readiness):
    config = setup[0]
    config["readiness"] = readiness
    dry = fixtures.commit(config) if case == "added" else commit_file(config, "guide.md", b"old guide\n")
    if case in {"changed", "added"}:
        commit_file(config, "guide.md", b"new guide\n")
    elif case == "deleted":
        runner.git(config, "rm", "--", "guide.md")
        fixtures.commit(config)
    else:
        runner.git(config, "mv", "--", "guide.md", "moved.md")
        fixtures.commit(config)
    base = commit_file(config, "unrelated.md", b"unrelated change\n")
    story = f"Use `guide.md:1-3`.\nDry run: final at `{dry[:7]}`."

    calls, prompts, job, receipt = run_story(setup, monkeypatch, story)

    assert calls == ["readiness", "worker", "reviewer"]
    assert job["status"] == "ready_for_integration"
    prompt, = prompts
    assert prompt.index(story) < prompt.index(HEADER) < prompt.index("FIXED READINESS POLICY")
    section = prompt.split(HEADER)[1].split("FIXED READINESS POLICY")[0]
    assert f"Dry-run commit: {dry[:7]}" in section
    assert f"Build base: {base}" in section
    assert 'Changed cited files: ["guide.md"]' in section
    assert "diff --git a/guide.md b/guide.md" in section
    assert "unrelated.md" not in section and "moved.md" not in section
    assert_receipt(receipt, dry[:7], base, True, ["guide.md"])


@pytest.mark.parametrize("to_directory", [True, False], ids=["to-directory", "to-file"])
def test_cited_file_diff_omits_uncited_descendants(setup, monkeypatch, to_directory):
    config = setup[0]
    name = "école"
    child = name + "/uncited.md"
    if to_directory:
        dry = commit_file(config, name, b"cited file\n")
        runner.git(config, "rm", "--", name)
        base = commit_file(config, child, b"uncited contents\n")
    else:
        dry = commit_file(config, child, b"uncited contents\n")
        runner.git(config, "rm", "--", child)
        base = commit_file(config, name, b"cited file\n")

    calls, prompts, _, receipt = run_story(setup, monkeypatch, f"See `école`.\nDry run: `{dry}`.")

    assert calls == ["readiness", "worker", "reviewer"]
    prompt, = prompts
    assert "cited file" in prompt
    assert "uncited.md" not in prompt and "uncited contents" not in prompt
    assert_receipt(receipt, dry, base, True, [name])


def colliding_commits(config):
    tree = runner.git(config, "rev-parse", "HEAD^{tree}")
    ident = "Fixture <fixture@example.invalid> 1700000000 +0000"
    seen = {}
    for nonce in range(200_000):
        content = f"tree {tree}\nauthor {ident}\ncommitter {ident}\n\nNonce {nonce}\n".encode()
        sha = hashlib.sha1(f"commit {len(content)}\0".encode() + content).hexdigest()
        prefix = sha[:7]
        if prefix in seen:
            objects = [runner.trusted_git(config, "hash-object", "-t", "commit", "-w", "--stdin",
                                          data=data).decode().strip() for data in (seen[prefix], content)]
            assert objects[0] != objects[1] and all(value.startswith(prefix) for value in objects)
            return prefix
        seen[prefix] = content
    pytest.fail("No prefix collision in the synthetic commit search")


@pytest.mark.parametrize("case", ["unknown", "ambiguous", "non-ancestor", "git-error"])
def test_unavailable_dry_run_asks_readiness_instead_of_blocking(setup, monkeypatch, case):
    config = setup[0]
    config["readiness"] = False
    base = runner.git(config, "rev-parse", "HEAD")
    if case == "non-ancestor":
        tree = runner.git(config, "rev-parse", "HEAD^{tree}")
        dry = runner.git(config, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                         "commit-tree", tree, "-m", "Unconnected commit")
    elif case == "ambiguous":
        dry = colliding_commits(config)
    elif case == "git-error":
        dry = base[:7]
        git = runner.trusted_git

        def refused(config, *args, **kwargs):
            if args == ("cat-file", "-t", base):
                raise runner.CommitRefused("git_operation_failed")
            return git(config, *args, **kwargs)

        monkeypatch.setattr(runner, "trusted_git", refused)
    else:
        dry = "f" * 40

    questions = [QUESTION] if case == "ambiguous" else None
    calls, prompts, job, receipt = run_story(setup, monkeypatch, f"Dry run: `{dry}`.", questions=questions)

    if questions:
        assert calls == ["readiness"]
        assert job["status"] == "needs_owner"
        assert receipt["blocked_reason"]["reason_code"] == "readiness_question"
        assert runner.public_receipt(receipt, config)["readiness_question"] == QUESTION
    else:
        assert calls == ["readiness", "worker", "reviewer"]
        assert job["status"] == "ready_for_integration"
    prompt, = prompts
    assert HEADER in prompt and "Dry-run commit not found" in prompt
    assert_receipt(receipt, dry, base, True, [])


@pytest.mark.parametrize("case", ["unchanged", "equal", "absent", "no-sha", "fenced"])
def test_no_extra_readiness_without_drift(setup, monkeypatch, case):
    config = setup[0]
    config["readiness"] = False
    dry = commit_file(config, "guide.md", b"original guide")
    base = dry if case == "equal" else commit_file(config, "folder/extra.md", b"extra change")
    story = "See `guide.md`, `folder`, `folder/*.md` and `missing.md`."
    story += "\n~~~\n`folder/extra.md`\nDry run: `fffffff`.\n~~~"
    selected = None
    if case in {"unchanged", "equal"}:
        selected = dry[:7]
        story += f"\nDry run: `fffffff`.\nDry run: prior `fffffff`, final `{selected}`."
        story += "\n~~~\nDry run: `fffffff`.\n~~~"
    elif case == "no-sha":
        story += "\nDry run: `123456` and `not-a-commit`."
    elif case == "absent":
        story = "See `guide.md`."

    calls, prompts, _, receipt = run_story(setup, monkeypatch, story)

    assert calls == ["worker", "reviewer"] and not prompts
    assert_receipt(receipt, selected, base, False, [])


def test_saved_work_checks_target_instead_of_merged_worktree(setup, monkeypatch):
    config = setup[0]
    dry = commit_file(config, "guide.md", b"dry-run guide")
    target = commit_file(config, "other.md", b"target edit outside the story")
    saved = commit_file(config, "guide.md", b"saved story work")

    calls, prompts, job, receipt = run_story(
        setup, monkeypatch, f"See `guide.md`.\nDry run: `{dry}`.", review_base=target,
        continuation={"commit": saved, "number": 1, "reason": "delivery_disabled"})

    assert calls == ["worker", "reviewer"] and not prompts
    assert job["status"] == "ready_for_integration"
    assert_receipt(receipt, dry, target, False, [])


def test_diff_preserves_non_utf8_as_replacement_and_caps_original_bytes(setup, monkeypatch):
    config = setup[0]
    dry = commit_file(config, "guide.md", b"old guide\n")
    base = commit_file(config, "guide.md", b"\xffnew\n" + "é".encode() * 20000 + b"tail-outside-limit\n")

    calls, prompts, _, receipt = run_story(setup, monkeypatch, f"See `guide.md`.\nDry run: `{dry}`.")

    assert calls == ["readiness", "worker", "reviewer"]
    prompt, = prompts
    diff_line = next(line for line in prompt.splitlines() if line.startswith("Diff: "))
    expected = runner.trusted_git(config, "diff", "--no-renames", "--no-relative",
                                  "--ignore-submodules=all", "--no-color", dry, base, "--", "guide.md")
    expected = expected[:32768].decode("utf-8", "replace")
    assert json.loads(diff_line.removeprefix("Diff: ")) == expected + "\n[Diff truncated at 32,768 bytes.]"
    assert "\ufffdnew" in expected and "tail-outside-limit" not in expected
    assert_receipt(receipt, dry, base, True, ["guide.md"])


@pytest.mark.parametrize("case", ["primary", "pool-slot", "pool-context", "review-only"])
def test_excluded_first_starts_skip_baseline_check(setup, monkeypatch, case):
    config = setup[0]
    config["readiness"] = True
    current = runner.git(config, "rev-parse", "HEAD")
    assignment = {}
    if case == "primary":
        assignment = {"github_number": 1, "lifecycle": {"issue": 1, "event": 2, "primary": True}}
    elif case == "pool-slot":
        config["pool_slot"] = "one"
    elif case == "pool-context":
        config["phase_context"] = object()
    else:
        assignment = {"kind": "review", "base": current, "head": current}
    monkeypatch.setattr(runner, "check_dry_run_baseline", lambda *_: pytest.fail("Unexpected baseline check"))

    calls, prompts, job, receipt = run_story(setup, monkeypatch, "Dry run: `fffffff`.", **assignment)

    assert calls == (["reviewer"] if case == "review-only" else ["worker", "reviewer"])
    assert job["status"] == "ready_for_integration"
    assert not prompts and "dry_run_commit" not in receipt


@pytest.mark.parametrize("role", ["readiness", "worker"])
def test_system_resume_reuses_the_first_start_comparison(tmp_path, monkeypatch, role):
    cfg, hub, tool, _ = retry_story(tmp_path, monkeypatch, role=role)
    repo = {"worktree": cfg["repository_root"], "agent_home": cfg["state_dir"], "agent": {}}
    dry = commit_file(repo, "guide.md", b"old guide\n")
    base = commit_file(repo, "guide.md", b"new guide\n")
    hub.issues[1]["body"] += f"\nSee `guide.md`.\nDry run: `{dry}`."
    reapprove(hub)
    assert not core.read(cfg["runner_config"]).get("readiness", False)
    execute = tool.execute
    calls, prompts = [], []

    def agent(config, state, path, job, phase):
        calls.append(phase)
        if phase == "readiness":
            prompts.append(tool.prompt_for(config, job, phase))
            if role == phase and len(prompts) == 1:
                return execute(config, state, path, job, phase)
            if role == phase:
                return {"status": "questions", "questions": [QUESTION]}
            return {"status": "ready", "questions": []}
        return execute(config, state, path, job, phase)

    monkeypatch.setattr(tool, "execute", agent)
    service.poll(cfg, hub.client(), clock=lambda: 100)
    job, = service.jobs(cfg)
    assert job["status"] == "waiting_system" and job["retry"]["phase"] == role
    assert job["dry_run_baseline"]["build_base"] == base
    monkeypatch.setattr(tool, "check_dry_run_baseline", lambda *_: pytest.fail("Baseline checked on retry"))

    service.poll(cfg, hub.client(), clock=lambda: 160, full_list=True)
    job, = service.jobs(cfg)
    assert job["status"] == "needs_owner"
    service.poll(cfg, hub.client(), clock=lambda: 220, full_list=True)
    assert HEADER in prompts[0] and "+new guide" in prompts[0]
    records = core.records(cfg, hub.comments_by_issue[1], 1)
    stops = [record for record in records if record["reason"] == "readiness_question"]
    if role == "readiness":
        assert calls == ["readiness", "readiness"] and prompts[0] == prompts[1]
        stop, = stops
        assert stop["owner_question"] == QUESTION
    else:
        assert calls == ["readiness", "worker", "worker", "reviewer"]
        assert len(prompts) == 1 and not stops
