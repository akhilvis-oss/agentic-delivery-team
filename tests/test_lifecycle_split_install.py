"""Split-install instructions and templates agree with the private-field boundary."""

import ast
import inspect
import json
from pathlib import Path
import re

import pytest

from lifecycle import core


ROOT = Path(__file__).resolve().parents[1]


def install_private_fields():
    text = " ".join((ROOT / "INSTALL.md").read_text().split())
    match = re.search(r"public lifecycle policy: remove (.*?) from that file\.", text)
    assert match, "Keep the install runbook's explicit private-field removal list"
    fields = re.findall(r"`([a-z_]+)`", match.group(1))
    assert fields and len(fields) == len(set(fields))
    return set(fields)


def test_install_private_fields_match_loader():
    # Read the loader's actual literal without maintaining a second field list
    # or changing runtime code solely to expose it to this test.
    tree = ast.parse(inspect.getsource(core.load_config))
    assignments = [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "local_fields"
                for target in node.targets)
    ]
    assert len(assignments) == 1
    private_fields = ast.literal_eval(assignments[0])
    assert isinstance(private_fields, set)
    assert install_private_fields() == private_fields - {"policy_file"}


def test_retry_schedule_only_in_private_template():
    public = core.read(ROOT / "templates/task-lifecycle.example.json")
    private = core.read(ROOT / "templates/app-auth.example.json")
    assert "system_retry_minutes" not in public
    assert private["system_retry_minutes"] == [5, 20, 60]


@pytest.fixture
def split_install(tmp_path):
    policy = core.read(ROOT / "templates/task-lifecycle.example.json")
    for field in install_private_fields():
        policy.pop(field, None)
    filled = json.dumps(policy)
    for placeholder, value in {
        "<OWNER>": "example",
        "<REPOSITORY>": "project",
        "<OWNER_LOGIN>": "owner-fixture",
        "<RUNNER_BOT_LOGIN>": "runner-fixture[bot]",
        "<PRODUCT_BOT_LOGIN>": "product-fixture[bot]",
    }.items():
        filled = filled.replace(placeholder, value)
    assert "<" not in filled, "Populate every public template placeholder locally"
    public_path = tmp_path / "public.json"
    core.save(public_path, json.loads(filled))
    settings = {
        "policy_file": str(public_path),
        "state_dir": str(tmp_path / "state"),
        "repository_root": str(tmp_path / "repository"),
        "worktree_root": str(tmp_path / "worktrees"),
        "runner_config": str(tmp_path / "runner.json"),
        "primary_runner_config": str(tmp_path / "primary.json"),
        "token_env": "FIXTURE_RUNNER_TOKEN",
        "product_token_env": "FIXTURE_PRODUCT_TOKEN",
    }
    private_path = tmp_path / "private.json"
    core.save(private_path, settings)
    return private_path, public_path, settings


@pytest.mark.parametrize("schedule", [None, [3, 15, 45]])
def test_split_install_from_template_loads(split_install, schedule):
    private_path, _, settings = split_install
    if schedule is not None:
        settings["system_retry_minutes"] = schedule
        core.save(private_path, settings)
    cfg = core.load_config(private_path)
    assert cfg["repository"] == "example/project"
    assert cfg["actors"]["owner"] == "owner-fixture"
    assert cfg["system_retry_minutes"] == ([5, 20, 60] if schedule is None else schedule)


def test_split_install_rejects_public_retry_schedule(split_install):
    private_path, public_path, _ = split_install
    public = core.read(public_path)
    public["system_retry_minutes"] = [5, 20, 60]
    core.save(public_path, public)
    with pytest.raises(ValueError, match="Private settings must not appear in public policy"):
        core.load_config(private_path)
