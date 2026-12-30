"""A second local CLI can handle read-only phases of an existing assignment."""

import json
from pathlib import Path

import pytest

import test_runner as fixtures

runner = fixtures.runner
setup = fixtures.setup


FAKE = '''import json, os, sys, time
from pathlib import Path

role = Path(__file__).parent.name
home = Path(sys.argv[1])
assert str(home) == os.environ[role.upper() + "_HOME"]
assert home.name == ("agent-home" if role == "worker" else "reviewer home")
assert ("WORKER_HOME" in os.environ) == (role == "worker")
assert ("REVIEWER_HOME" in os.environ) == (role == "reviewer")
assert Path(os.environ["HOME"]).stat().st_mode & 0o777 == 0o700
if sys.argv[2] == "--version":
    print(role + " 1")
    raise SystemExit
if sys.argv[2] == "--bad-probe":
    raise SystemExit(1)

_, _, flag, model, schema, output = sys.argv
assert model == "fixture-" + role
properties = json.loads(Path(schema).read_text())["properties"]
phase = "readiness" if "questions" in properties else role
with (Path(__file__).parents[1] / "calls").open("a") as calls:
    print(phase, file=calls)
answer = dict(summary="done", tests=[], limitations=[])
if role == "worker":
    assert flag == "--build"
    Path("delivery.txt").write_text("delivery")
    answer["status"] = "ready_for_review"
else:
    assert flag == "--inspect"
    if phase == "readiness":
        answer = dict(status="ready", questions=[])
    else:
        answer.update(status="ready_for_integration", findings=[])
        fault = os.environ.get("FAULT")
        if fault == "write":
            Path("delivery.txt").write_text("changed")
        if fault == "malformed":
            del answer["findings"]
        if fault == "slow":
            time.sleep(2)
Path(output).write_text(json.dumps(answer))
'''


def definition(state, role):
    tool = fixtures.fake_agent(runner.private_dir(state / role), FAKE)
    return dict(command=[tool, "{agent_home}", "{role_flags}", "{model}", "{schema_file}", "{output_file}"],
                version_command=[tool, "{agent_home}", "--version"], version_pattern=role + " 1",
                environment={role.upper() + "_HOME": "{agent_home}"})


@pytest.fixture
def agents(setup, tmp_path, monkeypatch):
    cfg, state, _, _ = setup
    cfg["agent"] = dict(definition(state, "worker"), worker_flags=["--build"])
    cfg["reviewer_agent"] = dict(definition(state, "reviewer"), reviewer_flags=["--inspect"],
                                 agent_home=str(tmp_path / "reviewer home"))
    monkeypatch.setattr(runner, "check_cli", fixtures.REAL_CHECK_CLI)
    return cfg


def test_separate_reviewer_runs_readiness_and_review_on_saved_job(agents, setup, tmp_path):
    _, state, path, original = setup
    agents["readiness"] = True
    config_path, _ = fixtures.populated_config(setup, tmp_path)
    assert runner.main(["--config", str(config_path), "run-once"]) == 0
    job = runner.read(path)
    assert job["status"] == "ready_for_integration"
    assert job["assignment"] == original["assignment"]
    assert job["cli_version"] == "worker 1"
    assert (state / "calls").read_text().splitlines() == ["readiness", "worker", "reviewer"]
    for settings, role in ((agents, "worker"), (agents["reviewer_agent"], "reviewer")):
        assert Path(settings["agent_home"]).stat().st_mode & 0o777 == 0o700
        env = runner.agent_environment(agents, role)
        assert env[role.upper() + "_HOME"] == settings["agent_home"]
    assert runner.agent_environment(agents, "readiness") == runner.agent_environment(agents, "reviewer")
    assert runner.agent_environment(agents, "worker")["HOME"] != runner.agent_environment(agents, "reviewer")["HOME"]
    assert "REVIEWER_HOME" not in runner.environment(agents)


def test_version_checks_leave_sign_in_directories_alone(agents):
    assert runner.check_cli(agents) == "worker 1"
    assert not Path(agents["agent_home"]).exists()
    assert not Path(agents["reviewer_agent"]["agent_home"]).exists()


@pytest.mark.parametrize("role", ["worker", "reviewer"])
@pytest.mark.parametrize("fault", ["command", "version_command", "version", "nonzero"])
def test_probe_failure_names_role_before_any_session(agents, setup, role, fault):
    _, state, path, _ = setup
    agent = agents["agent" if role == "worker" else "reviewer_agent"]
    if fault == "version":
        agent["version_pattern"] = "other version"
    elif fault == "nonzero":
        agent["version_command"][2] = "--bad-probe"
    else:
        agent[fault][0] = str(state / "missing")
    runner.run_once(agents)
    job = runner.read(path)
    assert job["status"] == "blocked"
    assert not (state / "runs").exists()
    receipt = runner.public_receipt(runner.read(state / "receipts/task.json"))
    assert receipt["blocked_reason"] == job["blocked_reason"] == {
        "reason_code": "prerequisite_failed", "reason": role.capitalize() + " agent compatibility check failed."}
    assert str(state) not in json.dumps(receipt)
    assert role + " 1" not in json.dumps(receipt)


@pytest.mark.parametrize("fault", ["write", "malformed"])
def test_review_cannot_change_worktree_or_omit_findings(agents, setup, fault):
    _, state, path, _ = setup
    agents["reviewer_agent"]["environment"]["FAULT"] = fault
    runner.run_once(agents)
    job = runner.read(path)
    assert (state / "calls").read_text().splitlines() == ["worker", "reviewer"]
    assert job["status"] == "failed" and "reviewed_head" not in job
    if fault == "write":
        assert job["review"]["status"] == "ready_for_integration"
        assert Path(agents["worktree"], "delivery.txt").read_text() == "changed"


def test_separate_reviewer_has_same_deadline(agents, setup):
    _, state, path, job = setup
    agents["reviewer_agent"]["environment"]["FAULT"] = "slow"
    agents["phase_timeout_seconds"] = 0.05
    job.update(round=1, head_commit=job["base_commit"])
    with pytest.raises(TimeoutError, match="reviewer exceeded phase time limit"):
        runner.execute(agents, state, path, job, "reviewer")
    assert "child_pid" not in job


@pytest.mark.parametrize("fault", ["missing", "relative", "worktree", "state_dir", "agent_home",
                                   "symlink", "environment", "flags", "null"])
def test_reviewer_settings_are_validated(agents, setup, tmp_path, fault):
    reviewer = agents["reviewer_agent"]
    if fault == "missing":
        del reviewer["agent_home"]
    elif fault == "relative":
        reviewer["agent_home"] = "relative"
    elif fault == "worktree":
        reviewer["agent_home"] = str(Path(agents["worktree"]) / "private")
    elif fault == "symlink":
        Path(reviewer["agent_home"]).symlink_to(tmp_path / "elsewhere")
    elif fault == "environment":
        reviewer["environment"]["HOME"] = "{agent_home}"
    elif fault == "flags":
        reviewer["command"].remove("{role_flags}")
    elif fault == "null":
        agents["reviewer_agent"] = None
    else:
        reviewer["agent_home"] = agents[fault]
    config_path, _ = fixtures.populated_config(setup, tmp_path)
    with pytest.raises(ValueError):
        runner.load_config(config_path)


def test_verification_scratch_cannot_use_reviewer_home(agents):
    scratch = runner.private_dir(Path(agents["reviewer_agent"]["agent_home"]) / "scratch")
    with pytest.raises(runner.Blocked, match="outside worktrees and agent home"):
        runner.verification_root(agents, {"scratch_dir": str(scratch)})


@pytest.mark.parametrize("pool_setting", ["pool_slot", "phase_context"])
def test_pool_ignores_copied_reviewer_settings(agents, pool_setting):
    agents[pool_setting] = "slot" if pool_setting == "pool_slot" else object()
    agents["agent"]["reviewer_flags"] = ["--slot-review"]
    agents["reviewer_agent"] = None
    assert runner.check_cli(agents) == "worker 1"
    args = runner.command(agents, "reviewer", "out", "schema", "prompt")
    assert args[0] == agents["agent"]["command"][0] and "--slot-review" in args
    assert runner.agent_environment(agents, "reviewer") == runner.agent_environment(agents)
