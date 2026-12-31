"""Verify first-time lifecycle setup without live accounts, keys or agent calls."""

import ast
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from lifecycle import app_tokens, core, create_app, doctor, private_content, service
from lifecycle import setup as setup_cli


VERSION = "fixture-agent 1.2.3 (test)+build"
CHOICES = {
    "Worker model": "fixture-worker",
    "Reviewer model": "fixture-reviewer",
    "Commit name": "Fixture Builder",
    "Commit email": "builder@example.invalid",
    "One test command as shell-quoted arguments": 'python3 -m pytest "tests with spaces"',
}
APP_LOGINS = {"product": "fixture-product[bot]", "runner": "fixture-runner[bot]"}
FILES = ("lifecycle.json", "runner.json", "primary-runner.json", "profile.json")


def save(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(setup_cli.encoded(data))
    path.chmod(mode)


@pytest.fixture
def install(tmp_path, monkeypatch, request):
    checkout = tmp_path.resolve() / "checkout"
    private = checkout.parent.joinpath(*getattr(request, "param", ("private",)))
    policy = checkout / setup_cli.POLICY
    template = core.read(setup_cli.EXPORT / "templates/task-lifecycle.example.json")
    save(policy, template, mode=0o640)
    cli = checkout.parent / "fixture-cli"
    cli.write_text("fixture")
    cli.chmod(0o700)
    state = SimpleNamespace(
        checkout=checkout, private=private, policy=policy, data=template, cli=cli,
        branch="setup-test", default="origin/main", origin="git@github.com:example/project.git",
        build_exists=True, destinations=[], apps=[], paste_flags=[], doctored=[], probes=[],
        choices=CHOICES.copy(),
        written_keys=set(), input=[],
    )
    monkeypatch.setattr(setup_cli.sys, "platform", "darwin")
    monkeypatch.setattr(setup_cli.shutil, "which", lambda name: str(cli) if name == "codex" else None)

    def user(name):
        if not state.build_exists:
            raise KeyError(name)
        assert name in {"_adtbuild", "adtbuild", "fixture-build"}
        return SimpleNamespace(pw_uid=54321)

    monkeypatch.setattr(setup_cli.pwd, "getpwnam", user)
    monkeypatch.setattr(setup_cli.pwd, "getpwuid", lambda _: SimpleNamespace(pw_name="fixture-user"))
    original_lstat = Path.lstat
    fixture_ancestors = set(checkout.parent.parents)

    def lstat(path):
        if str(path) == "/var/lib/agentic-build":
            return SimpleNamespace(st_mode=(stat.S_IFDIR | 0o700), st_uid=54321)
        info = original_lstat(path)
        # pytest may put the fixture below a shared system temp directory.
        # Model a service home there while keeping all fixture modes real.
        if path in fixture_ancestors and info.st_mode & 0o022:
            return os.stat_result((info.st_mode & ~0o022, *info[1:]))
        return info

    monkeypatch.setattr(Path, "lstat", lstat)

    def commands(argv, **kwargs):
        assert Path(kwargs["cwd"]) == checkout
        if argv[0] == "git":
            output = {
                ("rev-parse", "--show-toplevel"): str(checkout),
                ("symbolic-ref", "--quiet", "--short", "HEAD"): state.branch,
                ("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"): state.default,
                ("remote", "get-url", "origin"): state.origin,
            }[tuple(argv[1:])]
            return subprocess.CompletedProcess(argv, 0 if output else 1, stdout=output)
        if argv[0] == "gh":
            assert argv[1:] == ["api", "user", "--hostname", "github.com", "--jq", ".login"]
            return subprocess.CompletedProcess(argv, 0, stdout="fixture-owner\n")
        assert argv == [str(cli), "--version"]
        assert kwargs["env"]["CODEX_HOME"] == str(private / "agent-home")
        assert Path(kwargs["env"]["HOME"]).name == "agent-cli-home"
        assert kwargs["capture_output"] and kwargs["check"] and kwargs["timeout"] == 10
        state.probes.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=f" {VERSION} \n")

    monkeypatch.setattr(subprocess, "run", commands)

    def interact(prompt):
        state.input.append(prompt)
        if "Confirm [Y/n]" in prompt:
            return ""
        label = prompt.split(" (Enter", 1)[0].removesuffix(": ")
        return state.choices.get(label.strip().removesuffix(":"), "")

    def destination(location):
        state.destinations.append(location)
        if tuple(location.items()) in state.written_keys:
            raise create_app.Refused("fixture unavailable")

    def app(args):
        role = args.role
        repository, _ = create_app.configuration(args.config, role)
        assert repository == "example/project"
        assert (private / "profile.json").exists()
        if state.apps:
            first = state.apps[0]
            assert core.read(private / "lifecycle.json")["app_auth"][first]["app_id"] == 42
            assert core.read(policy)["actors"][first] == APP_LOGINS[first]
        state.apps.append(role)
        state.paste_flags.append(args.paste)
        _, location = create_app.locations(args, repository)
        state.written_keys.add(tuple(location.items()))
        return 42 if role == "product" else 43, APP_LOGINS[role].removesuffix("[bot]"), location

    def offline(args):
        assert args == ["--config", str(private / "lifecycle.json"), "--offline"]
        report = doctor.Report()
        cfg, runners = doctor.check_configs(report, private / "lifecycle.json", None)
        assert all(report.passed(row) for row in ("config/lifecycle", "config/runner", "config/primary-runner"))
        assert len(runners) == 2
        state.doctored.append(cfg)
        return 1  # Service units have not been installed.

    monkeypatch.setattr("builtins.input", interact)
    monkeypatch.setattr(create_app, "check_destination", destination)
    monkeypatch.setattr(create_app, "create", app)
    monkeypatch.setattr(doctor, "main", offline)
    state.run = lambda *args: setup_cli.main([
        "--checkout", str(checkout), "--private-dir", str(private), *args,
    ])
    return state


def edit_profile(install):
    path = install.private / "profile.json"
    data = core.read(path)
    data.update(worker_prompt="Implement the issue <PR_NUMBER>.", reviewer_prompt="Review the change.",
                scope="Use this checkout.", extra_scopes={})
    data["commit_policy"]["deny_patterns"] = []
    save(path, data)


def snapshot(install):
    paths = [install.policy, *(install.private / name for name in FILES)]
    return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths if path.exists()}


def prepared_runners(install):
    assert install.run() == 0
    edit_profile(install)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_fresh_setup_and_rerun_with_real_loaders(install, monkeypatch, capsys, platform):
    monkeypatch.setattr(setup_cli.sys, "platform", platform)
    assert not install.private.exists()
    assert install.run("--plan") == 0
    plan = capsys.readouterr().out
    assert "runner.json\tworker_model\towner\tmissing" in plan
    assert "primary-runner.json\tworker_model\towner\tmissing" in plan
    assert install.probes == install.apps == install.destinations == []
    assert not install.private.exists()
    assert install.run() == 0
    assert "Edit the three profile prompts" in capsys.readouterr().out
    assert install.apps == install.destinations == install.doctored == []
    assert len(install.probes) == 1
    assert stat.S_IMODE(install.private.stat().st_mode) == 0o700
    assert all(stat.S_IMODE((install.private / name).stat().st_mode) == 0o600 for name in FILES)
    assert stat.S_IMODE(install.policy.stat().st_mode) == 0o640
    edit_profile(install)
    assert install.run("--paste") == 0
    assert install.apps == ["product", "runner"]
    assert install.paste_flags == [True, True]
    assert len(install.destinations) == 2
    cfg = core.load_config(install.private / "lifecycle.json")
    core.validate_state(cfg)
    service.validate_local(cfg)
    assert cfg["actors"]["owner"] == "fixture-owner"
    assert all(cfg["actors"][role] == APP_LOGINS[role] for role in APP_LOGINS)
    assert list(cfg["identity_roles"]) == [
        "fixture-owner" if key == "<OWNER_LOGIN>" else
        APP_LOGINS["product"] if key == "<PRODUCT_BOT_LOGIN>" else
        APP_LOGINS["runner"] if key == "<RUNNER_BOT_LOGIN>" else key
        for key in install.data["identity_roles"]
    ]
    for role, settings in cfg["app_auth"].items():
        app_tokens.validate(settings, role)
        if platform == "darwin":
            assert settings["keychain_service"] == f"agentic-delivery.example.project.{role}"
            assert settings["keychain_account"] == "fixture-user"
        else:
            assert settings["key_file"] == str(install.private / "keys" / f"{role}.pem")
    for name in ("runner.json", "primary-runner.json"):
        raw = core.read(install.private / name)
        assert raw["branch"] == "lifecycle-job"
        assert raw["worktree"] == str(install.private / "worktrees")
        assert raw["state_dir"] == str(install.private / "runner-state")
        assert raw["agent"]["command"][0] == raw["agent"]["version_command"][0] == str(install.cli)
        assert raw["agent"]["version_pattern"] == re.escape(VERSION)
        assert raw["verification"]["commands"] == [["python3", "-m", "pytest", "tests with spaces"]]
        assert raw["integration"] == {"enabled": False}
    output = capsys.readouterr().out
    assert "Offline Doctor exit code 1" in output and "setup-labels" in output and "lifecycle.preflight" in output
    assert install.policy.read_bytes() == setup_cli.encoded(core.read(install.policy))
    before = snapshot(install)
    assert install.run("--yes") == 0
    assert snapshot(install) == before
    assert install.apps == ["product", "runner"]
    assert len(install.doctored) == 2
    assert len(install.destinations) == 2


def test_plan_uses_only_known_schema_names_and_masks_all_values(install, monkeypatch, capsys):
    seeded = "fixture-value-that-must-stay-private"
    save(install.private / "lifecycle.json", {"app_auth": {"product": {"app_id": 987654321}},
                                             seeded: seeded})
    save(install.private / "runner.json", {"worker_model": seeded, "agent": {"command": [seeded]}})
    save(install.private / "profile.json", {"worker_prompt": seeded, "extra_scopes": {seeded: seeded}})
    monkeypatch.setattr(setup_cli, "command", lambda *_args, **_kw: pytest.fail("Plan launched a command"))
    before = snapshot(install)
    assert install.run("--plan") == 0
    out = capsys.readouterr()
    assert not out.err and seeded not in out.out and "987654321" not in out.out
    assert str(install.private) not in out.out and str(install.checkout) not in out.out
    assert "runner.json\tworker_model\towner\tset" in out.out
    assert "profile.json\textra_scopes\towner\tset" in out.out
    assert not list(private_content.scan_text(out.out))
    assert snapshot(install) == before


def test_unexpected_plan_error_is_fixed(install, monkeypatch, capsys):
    def broken():
        raise RuntimeError("private diagnostic fixture")
    monkeypatch.setattr(setup_cli, "template_values", broken)
    assert install.run("--plan") == 1
    output = capsys.readouterr()
    assert not output.out and "No changes." in output.err
    assert "private diagnostic fixture" not in output.err


@pytest.mark.parametrize(("mode", "message"), [
    ("root", "unprivileged service user"), ("platform", "macOS or Linux"),
    ("main", "feature branch"), ("default-from-policy", "feature branch"), ("detached", "attached HEAD"),
    ("inside", "outside the checkout"), ("build-user", "build user or its scratch"),
    ("missing-answer", "An owner choice is missing"),
])
def test_preflight_refusals_are_before_writes(install, monkeypatch, capsys, mode, message):
    args = []
    if mode == "root":
        monkeypatch.setattr(setup_cli.os, "geteuid", lambda: 0)
    elif mode == "platform":
        monkeypatch.setattr(setup_cli.sys, "platform", "win32")
    elif mode == "main":
        install.branch = "main"
    elif mode == "default-from-policy":
        install.default, install.branch = "", "main"
    elif mode == "detached":
        install.branch = ""
    elif mode == "inside":
        args = ["--private-dir", str(install.checkout / "private")]
    elif mode == "build-user":
        install.build_exists = False
    else:
        args = ["--yes"]
    before = snapshot(install)
    assert install.run(*args) == 1
    output = capsys.readouterr()
    if mode == "build-user":
        assert 'sudo python3 -I -B "$EXPORT/lifecycle/build_user.py"' in output.out
    assert message in output.err and "No changes." in output.err
    assert snapshot(install) == before and not install.private.exists()
    assert install.probes == install.destinations == install.apps == []


def test_existing_state_stops_a_missing_app(install, capsys):
    install.private.mkdir(mode=0o700)
    save(install.private / "state" / "identity.json", {})
    before = snapshot(install)
    assert install.run() == 1
    assert "state is already bound" in capsys.readouterr().err
    assert snapshot(install) == before and install.probes == []


def test_existing_app_needs_login_when_policy_missing_it(install, capsys):
    save(install.private / "lifecycle.json", {"app_auth": {"product": {
        "app_id": 42, "keychain_service": "fixture-product", "keychain_account": "fixture-user",
    }}})
    before = snapshot(install)
    assert install.run("--yes") == 1
    assert "owner choice is missing for product App login" in capsys.readouterr().err
    assert snapshot(install) == before and not install.apps


def test_existing_app_accepts_known_bot_login_and_refuses_bad_state_binding(install, capsys):
    prepared_runners(install)
    assert install.run() == 0
    save(install.private / "state" / "identity.json", {"repository": "other/project"})
    before = snapshot(install)
    assert install.run("--yes") == 1
    assert "state belongs to another repository or actor configuration" in capsys.readouterr().err
    assert snapshot(install) == before and install.apps == ["product", "runner"]


def test_profile_requires_editing_before_apps_and_yes_requires_owner(install, capsys):
    assert install.run() == 0
    before = snapshot(install)
    assert install.run() == 1
    assert "remove the template placeholders" in capsys.readouterr().err
    assert snapshot(install) == before and install.destinations == install.apps == []
    edit_profile(install)
    before = snapshot(install)
    assert install.run("--yes") == 1
    assert "Missing Apps require the owner" in capsys.readouterr().err
    assert snapshot(install) == before and install.destinations == install.apps == []


def test_profile_rejects_placeholder_in_lists(install, capsys):
    prepared_runners(install)
    path = install.private / "profile.json"
    cfg = core.read(path)
    cfg["commit_policy"]["deny_patterns"] = ["<ADDITIONAL_PROJECT_DENY_PATTERN>"]
    save(path, cfg)
    assert install.run() == 1
    assert "template placeholders" in capsys.readouterr().err
    assert install.apps == []


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_existing_destination_stops_before_any_fill(install, monkeypatch, capsys, platform):
    monkeypatch.setattr(setup_cli.sys, "platform", platform)
    prepared_runners(install)

    def unavailable(_):
        assert "repository" in core.read(install.policy)
        raise create_app.Refused("fixture private value")

    monkeypatch.setattr(create_app, "check_destination", unavailable)
    before = snapshot(install)
    assert install.run() == 1
    output = capsys.readouterr().err
    assert "manual fallback" in output and "No changes." in output
    assert "fixture private value" not in output
    assert snapshot(install) == before and not install.apps


def test_conflict_values_hidden_and_replace_is_explicit(install, capsys):
    prepared_runners(install)
    before = snapshot(install)
    install.choices["Worker model"] = "new-fixture-model"
    assert install.run() == 1
    output = capsys.readouterr().err
    assert "worker_model is already set" in output and "values hidden" in output
    assert "new-fixture-model" not in output and "fixture-worker" not in output
    assert snapshot(install) == before
    assert install.run("--replace") == 0
    assert core.read(install.private / "runner.json")["worker_model"] == "new-fixture-model"
    assert core.read(install.private / "primary-runner.json")["worker_model"] == "new-fixture-model"


def test_partial_fill_rewrites_only_changed_file(install, capsys, monkeypatch):
    prepared_runners(install)
    assert install.run() == 0
    primary = install.private / "primary-runner.json"
    cfg = core.read(primary)
    cfg["reviewer_model"] = "<REVIEWER_MODEL>"
    save(primary, cfg)
    before = snapshot(install)
    calls = []
    original = os.replace

    def replace(source, target, **kwargs):
        calls.append(target)
        return original(source, target, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    assert install.run("--yes") == 0
    assert calls == [primary.name]
    assert core.read(primary)["reviewer_model"] == "fixture-reviewer"
    for path, original_state in before.items():
        if path != primary:
            assert snapshot(install)[path] == original_state
    assert "Wrote primary-runner.json." in capsys.readouterr().out


def test_layout_only_difference_preserved(install):
    prepared_runners(install)
    assert install.run() == 0
    runner = install.private / "runner.json"
    runner.write_text(json.dumps(core.read(runner), sort_keys=True))
    before = snapshot(install)
    assert install.run("--yes") == 0
    assert snapshot(install) == before


def test_public_policy_diff_removes_private_fields_without_printing_values(install, capsys):
    private_value = "fixture-must-stay-out-of-policy-output"
    policy = {**install.data, **{field: private_value for field in setup_cli.LOCAL_FIELDS}}
    save(install.policy, policy, mode=0o640)
    assert install.run() == 0
    output = capsys.readouterr().out
    assert "Local policy diff" in output and "<private value removed>" in output
    assert private_value not in output
    assert not (setup_cli.LOCAL_FIELDS & core.read(install.policy).keys())
    assert stat.S_IMODE(install.policy.stat().st_mode) == 0o640


def test_policy_conflict_refuses_even_with_replace(install, capsys):
    policy = {**install.data, "repository": "another/project"}
    save(install.policy, policy)
    before = snapshot(install)
    assert install.run("--replace") == 1
    assert "existing public policy value differs" in capsys.readouterr().err
    assert snapshot(install) == before and not install.private.exists()


def test_missing_app_save_failure_prints_handover_and_prevents_duplicate(install, monkeypatch, capsys):
    prepared_runners(install)
    original = setup_cli.Snapshot.write

    def fail(self, data, written):
        if self.path.name == "lifecycle.json" and data["app_auth"]["product"].get("app_id") == 42:
            raise OSError("fixture unavailable")
        return original(self, data, written)

    monkeypatch.setattr(setup_cli.Snapshot, "write", fail)
    assert install.run() == 1
    output = capsys.readouterr()
    assert "Private app_auth.product" in output.out and "fixture-product[bot]" in output.out
    assert "fixture unavailable" not in output.err
    assert install.apps == ["product"]
    assert install.run() == 1
    assert "manual fallback" in capsys.readouterr().err
    assert install.apps == ["product"]


def test_second_app_failure_reports_completed_first_role(install, monkeypatch, capsys):
    prepared_runners(install)
    original = create_app.create

    def fail_second(args):
        if args.role == "runner":
            raise create_app.Refused("fixture unavailable")
        return original(args)

    monkeypatch.setattr(create_app, "create", fail_second)
    assert install.run() == 1
    output = capsys.readouterr()
    assert "Wrote lifecycle.json, task-lifecycle.json." in output.err
    assert core.read(install.policy)["actors"]["product"] == APP_LOGINS["product"]
    assert core.read(install.private / "lifecycle.json")["app_auth"]["product"]["app_id"] == 42
    assert core.read(install.policy)["actors"]["runner"] == "<RUNNER_BOT_LOGIN>"


@pytest.mark.parametrize("existing", [False, True])
def test_snapshot_publishes_without_clobbering_later_edits(tmp_path, existing):
    path = tmp_path / "settings.json"
    if existing:
        save(path, {"value": "original"})
    original = setup_cli.Snapshot.read(path, optional=True)
    save(path, {"value": "concurrent"})
    written = []
    with pytest.raises((FileExistsError, setup_cli.Refused)):
        original.write({"value": "setup"}, written)
    assert written == []
    assert core.read(path) == {"value": "concurrent"}
    assert list(tmp_path.iterdir()) == [path]


def test_setup_retains_exclusive_directory_lock(install, capsys):
    install.private.mkdir(mode=0o700)
    with setup_cli.private_root(install.private, lock=True):
        assert install.run() == 1
        assert "Another setup is running" in capsys.readouterr().err


@pytest.mark.parametrize("remote", [
    "https://github.com/example/project.git", "git@github.com:example/project.git",
    "ssh://git@github.com/example/project", "ssh://git@github.com:22/example/project.git",
])
def test_origin_detection(install, remote):
    install.origin = remote
    files = setup_cli.Files(install.checkout, install.private)
    assert setup_cli.detect_repository(files, True) == ("example/project", "fixture-owner")


def test_create_app_returns_reference_and_no_key_material(monkeypatch, capsys):
    location = {"keychain_service": "fixture-service", "keychain_account": "fixture-account"}
    args = SimpleNamespace(config=Path("fixture.json"), role="product")
    pem = b"fixture-key"
    stored = []
    monkeypatch.setattr(create_app, "configuration", lambda *_: ("example/project", {}))
    monkeypatch.setattr(create_app, "locations", lambda *_: ("fixture-app", location))
    monkeypatch.setattr(create_app, "check_destination", lambda _: None)
    monkeypatch.setattr(create_app, "receive_code", lambda *_: "fixture-code")
    monkeypatch.setattr(create_app, "exchange", lambda *_: {})
    monkeypatch.setattr(create_app, "credentials", lambda *_: (42, "fixture-app", pem))
    monkeypatch.setattr(create_app, "store_key", lambda destination, key: stored.append((destination, key)))
    assert create_app.create(args) == (42, "fixture-app", location)
    assert stored == [(location, pem)]
    assert capsys.readouterr() == ("", "")


def test_private_fields_match_loader_and_setup_is_private_export_only():
    tree = ast.parse(inspect.getsource(core.load_config))
    (definition,) = [node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "local_fields" for t in node.targets)]
    assert setup_cli.LOCAL_FIELDS == ast.literal_eval(definition.value)
    entries = core.read(setup_cli.EXPORT / "release-files.json")["entries"]
    (mapping,) = [entry for entry in entries if entry["source"] == "lifecycle/setup.py"]
    assert mapping["kind"] == "private" and mapping["destination"] == mapping["source"]


def test_setup_requires_a_feature_branch_when_default_is_not_main(install):
    files = SimpleNamespace(checkout=install.checkout)
    install.default = "origin/trunk"
    install.branch = "trunk"
    with pytest.raises(setup_cli.Refused, match="feature branch"):
        setup_cli.feature_branch(files, {})
    install.branch = "setup-test"
    assert setup_cli.feature_branch(files, {}) == "setup-test"
    install.default = ""
    with pytest.raises(setup_cli.Refused, match="Refresh origin/HEAD"):
        setup_cli.feature_branch(files, {})


def test_switching_to_default_during_version_probe_stops_before_writes(install, monkeypatch, capsys):
    original = setup_cli.task_runner.check_cli

    def switched(config):
        install.branch = "main"
        return original(config)

    monkeypatch.setattr(setup_cli.task_runner, "check_cli", switched)
    before = snapshot(install)
    assert install.run() == 1
    assert "Use a feature branch" in capsys.readouterr().err
    assert snapshot(install) == before and not install.private.exists()


def test_switching_to_default_in_app_browser_leaves_files_and_prints_handover(install, monkeypatch, capsys):
    prepared_runners(install)
    original = create_app.create

    def switched(args):
        result = original(args)
        install.branch = "main"
        return result

    monkeypatch.setattr(create_app, "create", switched)
    before = snapshot(install)
    assert install.run() == 1
    out = capsys.readouterr()
    assert "Use a feature branch" in out.err and "No changes." in out.err
    assert "Private app_auth.product" in out.out
    assert snapshot(install) == before and install.apps == ["product"]


def test_actor_conflict_after_browser_keeps_app_unconfigured_and_blocks_retry(install, capsys):
    prepared_runners(install)
    policy = core.read(install.policy)
    policy["actors"]["product"] = "existing-product[bot]"
    save(install.policy, policy)
    before = snapshot(install)
    assert install.run() == 1
    out = capsys.readouterr()
    assert "existing public policy value differs" in out.err
    assert "Private app_auth.product" in out.out
    assert snapshot(install) == before
    assert install.run() == 1
    assert "manual fallback" in capsys.readouterr().err
    assert install.apps == ["product"] and snapshot(install) == before


def test_isolated_setup_plan_runs_from_fixed_release_export(tmp_path):
    source = setup_cli.EXPORT
    export = tmp_path / "export"
    for entry in core.read(source / "release-files.json")["entries"]:
        if entry["kind"] in {"framework", "private"}:
            path = export / entry["source"]
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / entry["source"], path)
    checkout = tmp_path / "checkout"
    policy = checkout / setup_cli.POLICY
    save(policy, core.read(source / "templates/task-lifecycle.example.json"))
    private = tmp_path / "private"
    # The child simulates a service user, including when this test runs as root.
    launch = ("import os, runpy, sys; os.geteuid = lambda: 12345; sys.argv = sys.argv[1:]; "
              "runpy.run_path(sys.argv[0], run_name='__main__')")
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", launch, str(export / "lifecycle/setup.py"),
         "--checkout", str(checkout), "--private-dir", str(private), "--plan"],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert ".github/task-lifecycle.json\trepository\tdetected\tplaceholder" in result.stdout
    assert "primary-runner.json\tworker_model\towner\tmissing" in result.stdout
    assert not private.exists()


@pytest.mark.parametrize("use_link", [False, True])
def test_policy_directory_must_remain_the_one_read_before_prompts(install, monkeypatch, capsys, use_link):
    parent = install.policy.parent
    saved = parent.with_name("original-policy-directory")
    before = install.policy.read_bytes(), install.policy.stat().st_mode
    original = setup_cli.task_runner.check_cli

    def directory_changed(config):
        parent.rename(saved)
        if use_link:
            parent.symlink_to(saved, target_is_directory=True)
        else:
            parent.mkdir()
            shutil.copy2(saved / install.policy.name, install.policy)
        return original(config)

    monkeypatch.setattr(setup_cli.task_runner, "check_cli", directory_changed)
    assert install.run() == 1
    assert "No changes." in capsys.readouterr().err
    assert (install.policy.read_bytes(), install.policy.stat().st_mode) == before
    assert (saved / install.policy.name).read_bytes() == before[0]
    assert not install.private.exists()


@pytest.mark.parametrize("install", [(".config", "framework", "private")], indirect=True)
def test_first_run_creates_all_missing_private_directories_with_0700(install):
    directories = (install.private, install.private.parent, install.private.parents[1])
    assert all(not path.exists() for path in directories)
    original_mask = os.umask(0o002)
    try:
        assert install.run() == 0
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o700 for path in directories)
        assert os.umask(0o002) == 0o002
    finally:
        os.umask(original_mask)
    assert install.destinations == install.apps == []


@pytest.mark.parametrize("install", [(".config", "framework", "private")], indirect=True)
@pytest.mark.parametrize("mode", [0o775, 0o707])
def test_first_run_refuses_writable_private_ancestor_before_writes(install, capsys, mode):
    existing_parent = install.private.parents[1]
    existing_parent.mkdir()
    existing_parent.chmod(mode)
    before = snapshot(install)

    assert install.run() == 1

    out = capsys.readouterr()
    assert "group- or world-writable" in out.err and "No changes." in out.err
    assert snapshot(install) == before
    assert stat.S_IMODE(existing_parent.stat().st_mode) == mode
    assert not install.private.parent.exists()
    assert install.probes == install.destinations == install.apps == []


@pytest.mark.parametrize("install", [(".config", "framework", "private")], indirect=True)
def test_first_run_clears_inherited_setgid_on_new_directories(install, monkeypatch):
    existing_parent = install.private.parents[1]
    existing_parent.mkdir(mode=0o755)
    existing_parent.chmod(0o755)
    created = (install.private.parent, install.private)
    setgid = {existing_parent.stat().st_ino}
    mkdir, path_stat, fchmod = Path.mkdir, Path.stat, os.fchmod

    def report_mode(path, *args, **kwargs):
        info = path_stat(path, *args, **kwargs)
        if info.st_ino in setgid:
            return os.stat_result((info.st_mode | stat.S_ISGID, *info[1:]))
        return info

    def inherit_mode(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path in created and path.parent.stat().st_mode & stat.S_ISGID:
            setgid.add(path.stat().st_ino)

    def set_mode(fd, mode):
        fchmod(fd, mode)
        if not mode & stat.S_ISGID:
            setgid.discard(os.fstat(fd).st_ino)

    # Model Linux's setgid inheritance for the fixture on either host.
    monkeypatch.setattr(Path, "stat", report_mode)
    monkeypatch.setattr(Path, "mkdir", inherit_mode)
    monkeypatch.setattr(os, "fchmod", set_mode)

    assert install.run() == 0
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o700 for path in created)
    assert stat.S_IMODE(existing_parent.stat().st_mode) == 0o2755


@pytest.mark.parametrize('failure', [create_app.Refused(text) for text in (
    create_app.OWNER_TYPE, create_app.CERTIFICATE, create_app.UNREACHABLE,
    create_app.RATE_LIMITED, create_app.RECOVERY, create_app.DESTINATION, create_app.KEYCHAIN,
)] + [OSError(), EOFError(), KeyboardInterrupt(), ValueError()])
def test_app_failures_pass_through(install, monkeypatch, capsys, failure):
    prepared_runners(install)

    def fail(_):
        raise failure

    monkeypatch.setattr(create_app, 'create', fail)
    assert install.run() == 1
    text = capsys.readouterr().err
    assert setup_cli.FALLBACK in text
    assert (str(failure) if isinstance(failure, create_app.Refused) else create_app.RECOVERY) in text


@pytest.mark.parametrize('twice', [False, True])
def test_quoting_retry(install, monkeypatch, capsys, twice):
    original = __import__('builtins').input
    answers = iter(['"', '"' if twice else 'python -m pytest -q'])

    def answer(prompt):
        return next(answers) if prompt.startswith('One test command') else original(prompt)

    monkeypatch.setattr('builtins.input', answer)
    assert install.run() == (1 if twice else 0)
    text = capsys.readouterr().err
    assert text.count('Quote the test command as shell arguments') == (2 if twice else 1)
    if twice:
        assert 'No changes.' in text
        assert not install.private.exists()


def test_created_folders_failure(install, monkeypatch, capsys):
    def fail(*args):
        raise OSError()

    monkeypatch.setattr(setup_cli, 'write_policy', fail)
    assert install.run() == 1
    text = capsys.readouterr().err
    assert 'Created private folders; no files written.' in text
    assert 'No changes.' not in text
