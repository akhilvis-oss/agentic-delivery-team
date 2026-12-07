"""Doctor coverage uses a disposable private setup and a closed GitHub transport."""

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import io
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import pytest

from lifecycle import app_tokens, core, doctor, private_content, service, upgrade
from test_lifecycle import policy
import test_runner as fixtures


ROOT = Path(__file__).resolve().parents[1]
VERSION = "Synthetic agent version 8104"
INITIAL = "1" * 40
CURRENT = "2" * 40
FRAMEWORK = "example/framework"
FRAMEWORK_RUNNER = "framework-fixture[bot]"


def save_policy(cfg):
    core.save(cfg["config_path"], {key: value for key, value in cfg.items() if key != "config_path"})


class FakeGitHub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.calls = []
        self.mints = []
        self.status_paths = []
        self.http = {}
        self.bad_identity = set()
        self.bad_keys = set()
        self.status = "success"
        self.status_unavailable = False
        self.issued = {}
        self.logins = {v["app_id"]: cfg["actors"][role] for role, v in cfg["app_auth"].items()}

    def key(self, settings):
        if settings["app_id"] in self.bad_keys:
            raise app_tokens.AuthenticationError(settings["keychain_service"])
        return b"synthetic signing material"

    @contextmanager
    def open(self, req, *, timeout):
        url = urlsplit(req.full_url)
        assert timeout == 30 and url.scheme == "https" and url.netloc == "api.github.com"
        method, path = req.get_method(), url.path
        auth = req.get_header("Authorization", "").removeprefix("Bearer ")
        payload = json.loads(req.data) if req.data else None
        self.calls.append((method, path))

        if method == "GET" and path == "/app":
            app_id = int(auth)
            if app_id in self.http:
                raise urllib.error.HTTPError(req.full_url, self.http[app_id], "synthetic diagnostic", {}, io.BytesIO())
            result = {"id": app_id, "slug": self.logins[app_id].removesuffix("[bot]")}
        elif method == "GET" and path == f"/repos/{self.cfg['repository']}/installation":
            app_id = int(auth)
            result = {"id": app_id, "app_id": app_id}
        elif method == "POST" and (match := re.fullmatch(r"/app/installations/(\d+)/access_tokens", path)):
            app_id = int(match[1])
            assert int(auth) == app_id and payload["repositories"] == [self.cfg["repository"].split("/")[1]]
            self.mints.append((app_id, payload["permissions"]))
            issued = f"synthetic-installation-{len(self.mints)}"
            self.issued[issued] = app_id
            result = {
                "token": issued,
                "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                "permissions": {**payload["permissions"], "metadata": "read"},
                "repositories": [{"full_name": self.cfg["repository"]}],
            }
        elif method == "GET" and path == "/installation/repositories":
            assert auth in self.issued
            result = {"total_count": 1, "repositories": [{"full_name": self.cfg["repository"]}]}
        elif method == "POST" and path == "/graphql":
            assert payload == {"query": "query { viewer { login } }"}
            app_id = self.issued[auth]
            login = "wrong-fixture[bot]" if app_id in self.bad_identity else self.logins[app_id]
            result = {"data": {"viewer": {"login": login}}}
        elif method == "GET" and re.fullmatch(r"/repos/[^/]+/[^/]+/commits/[a-f0-9]{40}/statuses", path):
            self.status_paths.append(path)
            if self.status_unavailable:
                raise OSError("synthetic transport detail")
            if path.startswith(f"/repos/{FRAMEWORK}/"):
                assert not auth
                login = FRAMEWORK_RUNNER
            else:
                assert self.issued[auth] == self.cfg["app_auth"]["runner"]["app_id"]
                login = self.cfg["actors"]["runner"]
            result = [] if self.status is None else [
                {"id": 4, "context": "smoke/codex", "creator": {"login": "wrong-fixture[bot]"}, "state": "success"},
                {"id": 3, "context": "smoke/codex", "creator": {"login": login}, "state": self.status},
                {"id": 2, "context": "smoke/codex", "creator": {"login": login}, "state": "success"},
            ]
        else:
            pytest.fail(f"Unexpected Doctor request: {method} {path}")

        response = io.BytesIO(json.dumps(result).encode())
        response.headers = {}
        yield response


@pytest.fixture
def local(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    cfg["actors"].update(product="product-fixture[bot]", runner="runner-fixture[bot]")
    cfg["identity_roles"].pop("product-fixture")
    cfg["identity_roles"].pop("runner-fixture")
    cfg["identity_roles"].update({cfg["actors"][role]: [role] for role in doctor.ROLES})
    cfg["app_auth"] = {
        role: {"app_id": number, "keychain_service": f"{role}-private-key-fixture",
               "keychain_account": "synthetic-key-user"}
        for role, number in (("product", 91827364), ("runner", 91827365))
    }
    save_policy(cfg)
    Path(cfg["repository_root"]).mkdir()
    profile = tmp_path / "profile.json"
    core.save(profile, {"worker_prompt": "Build.", "reviewer_prompt": "Review.", "scope": "Synthetic.",
                        "extra_scopes": {}, "coordination_files": []})
    agent = {"command": [sys.executable], "version_command": [sys.executable, "-c", f"print({VERSION!r})"],
             "version_pattern": VERSION}
    for field in ("runner_config", "primary_runner_config"):
        template = core.read(cfg[field])
        template.update(
            worktree="<AT_DISPATCH>", branch="<AT_DISPATCH>", state_dir="<AT_DISPATCH>",
            agent_home=str(tmp_path / "agent-auth"), profile=str(profile),
            worker_model="synthetic", reviewer_model="synthetic", agent=agent,
            integration={"enabled": field == "primary_runner_config", "declared_tier": "standard"},
        )
        template["verification"]["commands"] = [[sys.executable, "-c", "raise SystemExit(123)"]]
        core.save(cfg[field], template)
    fake = FakeGitHub(cfg)
    monkeypatch.setattr(app_tokens, "_cache", {})
    monkeypatch.setattr(app_tokens, "keychain_pem", fake.key)
    monkeypatch.setattr(app_tokens, "jwt", lambda settings, pem, at: str(settings["app_id"]))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: fake)
    monkeypatch.setattr(service, "runner_module", lambda: fixtures.runner)
    monkeypatch.setattr(service, "serving", lambda root: True)
    probes = []

    def build(config, *, required):
        assert required
        probes.append(config["build_user"])

    monkeypatch.setattr(fixtures.runner, "build_preflight", build)

    def disallowed(*args, **kwargs):
        pytest.fail("Doctor reached a mutating service or runner entry point")

    for module, name in ((doctor.smoke_watch.smoke, "run"), (service, "watchdog"), (doctor.pool, "Pool")):
        monkeypatch.setattr(module, name, disallowed)
    return cfg, fake, probes


def invoke(cfg, capsys, *flags):
    code = doctor.main(["--config", cfg["config_path"], *flags])
    captured = capsys.readouterr()
    assert not captured.err
    lines = captured.out.splitlines()
    rows = {line.split(" ", 1)[0]: line.split(" ", 2)[1] for line in lines[:-1]}
    counts = Counter(rows.values())
    assert len(rows) == len(lines) - 1
    assert lines[-1] == f"{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped"
    assert all(". See " in line for line in lines[:-1] if " FAIL " in line)
    return code, rows, captured.out


def add_upgrade(cfg, *, public=False, current=None):
    folder = Path(cfg["state_dir"]).parent / "versions"
    cfg["upgrade"] = {"track": "main", "initial_commit": INITIAL, "smoke_agent": "codex",
                      "versions_dir": str(folder)}
    if public:
        cfg["upgrade"].update(framework_repository=FRAMEWORK, framework_runner=FRAMEWORK_RUNNER)
    if current:
        upgrade.write(folder, {**upgrade.empty(), "current": current})
    save_policy(cfg)


def enable_delivery(cfg, *, smoke_reporting):
    template = core.read(cfg["runner_config"])
    template["integration"] = {"enabled": True, "declared_tier": "standard", "smoke_reporting": smoke_reporting}
    core.save(cfg["runner_config"], template)


def optional_configs(cfg, tmp_path):
    digest = core.read(ROOT / "templates/standup.example.json")
    digest.update(state_dir=str(tmp_path / "digest-state"), lifecycle_config=cfg["config_path"],
                  runner_state_dirs=[cfg["state_dir"]])
    cfg["digest_config"] = str(tmp_path / "digest.json")
    core.save(cfg["digest_config"], digest)
    save_policy(cfg)

    pool_settings = core.read(ROOT / "runner/pool.example.json")
    pool_settings.update(repository_root=cfg["repository_root"], worktree_root=cfg["worktree_root"],
                         state_dir=str(tmp_path / "pool-state"), build_user="fixture-build",
                         verification_scratch_dir=str(tmp_path / "policy-build-scratch"),
                         test_commands=[[sys.executable, "-c", "pass"]], stories=[])
    for slot in pool_settings["slots"]:
        slot.update(agent_home=str(tmp_path / slot["id"]), agent=fixtures.agent_config(sys.executable))
    pool_path = tmp_path / "pool.json"
    core.save(pool_path, pool_settings)
    return pool_path


@pytest.mark.parametrize("delivery,smoke", [(False, False), (True, False), (True, True)])
def test_checks_order_and_actual_scopes(local, tmp_path, capsys, delivery, smoke):
    cfg, fake, probes = local
    pool_path = optional_configs(cfg, tmp_path)
    if delivery:
        enable_delivery(cfg, smoke_reporting=smoke)

    code, rows, output = invoke(cfg, capsys, "--pool-config", str(pool_path))

    order = ["config/lifecycle", "config/runner", "config/primary-runner", "config/digest", "config/pool",
             "app/product/settings", "app/runner/settings", "app/product/default",
             "app/runner/default", "app/runner/fetch"]
    if smoke:
        order.append("app/runner/status_only")
    order += ["app/product/identity", "app/runner/identity", "agent/cli", "build-user", "service", "smoke/last"]
    assert list(rows) == order and code == 0
    assert rows == {name: "SKIP" if name == "smoke/last" else "PASS" for name in order}
    product_id, runner_id = (cfg["app_auth"][role]["app_id"] for role in doctor.ROLES)
    expected = [(product_id, app_tokens.PERMISSIONS["product"]), (runner_id, app_tokens.PERMISSIONS["runner"]),
                (runner_id, app_tokens.INTEGRATION_PERMISSIONS if delivery else {"issues": "write", "contents": "read"})]
    if smoke:
        expected.append((runner_id, {"statuses": "write"}))
    assert fake.mints == expected + [(product_id, {"issues": "write"})]
    assert fake.calls.count(("POST", "/graphql")) == 2
    assert probes == ["fixture-build"] * 2
    assert "no alert threshold set" in output


@pytest.mark.parametrize("public,current", [(False, None), (True, CURRENT)])
def test_smoke_reads_installed_commit_using_correct_client(local, capsys, public, current):
    cfg, fake, _ = local
    add_upgrade(cfg, public=public, current=current)
    code, rows, _ = invoke(cfg, capsys)
    assert code == 0 and rows["smoke/last"] == "PASS"
    assert fake.status_paths == [f"/repos/{FRAMEWORK if public else cfg['repository']}/commits/{current or INITIAL}/statuses"]
    assert ("app/runner/status_only" in rows) is (not public)


@pytest.mark.parametrize("public,status,transport,expected", [
    (False, None, False, 1), (True, "failure", False, 1), (False, "success", True, 75), (True, "success", True, 75),
])
def test_smoke_failure_and_transport_exit(local, capsys, public, status, transport, expected):
    cfg, fake, _ = local
    add_upgrade(cfg, public=public)
    fake.status, fake.status_unavailable = status, transport
    code, rows, output = invoke(cfg, capsys)
    assert code == expected and rows["smoke/last"] == "FAIL"
    assert "synthetic transport detail" not in output


def test_offline_config_merge_and_only_cli_home_created(local, tmp_path, capsys):
    cfg, fake, probes = local
    enable_delivery(cfg, smoke_reporting=True)
    add_upgrade(cfg)
    before = {p.relative_to(tmp_path): p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
    code, rows, _ = invoke(cfg, capsys, "--offline")
    assert code == 0 and not fake.calls and probes == ["fixture-build"] * 2
    assert rows["app/runner/settings"] == rows["app/product/settings"] == "PASS"
    assert rows["app/runner/fetch"] == rows["app/runner/status_only"] == rows["smoke/last"] == "SKIP"
    assert all(status == "SKIP" for name, status in rows.items()
               if name.startswith("app/") and not name.endswith("/settings"))
    after = {p.relative_to(tmp_path): p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
    assert after == {**before, **{Path(name): None for name in ("lifecycle", "lifecycle/doctor",
                        "lifecycle/doctor/runner-state", "lifecycle/doctor/runner-state/agent-cli-home")}}
    loaded = doctor.load_lifecycle(Path(cfg["config_path"]))
    for primary in (False, True):
        result = doctor.load_runner(loaded, primary)
        assert result["integration"] == {"enabled": True, "declared_tier": "standard", "smoke_reporting": True}
        assert result["branch"] == "doctor-check" and result["worktree"] == cfg["repository_root"]
        assert result["lifecycle_config"] == cfg["config_path"]


@pytest.mark.parametrize("field", ["runner_config", "primary_runner_config"])
def test_bad_runner_config_skips_dependents(local, capsys, field):
    cfg, _, probes = local
    path = Path(cfg[field])
    template = core.read(path)
    template["worker_model"] = "<UNFILLED>"
    core.save(path, template)
    code, rows, _ = invoke(cfg, capsys)
    failed = "config/runner" if field == "runner_config" else "config/primary-runner"
    assert code == 1 and rows[failed] == "FAIL"
    assert rows["agent/cli"] == rows["build-user"] == "SKIP" and not probes
    assert rows["app/runner/fetch"] == ("SKIP" if field == "runner_config" else "PASS")


def test_doctor_cli_home_cannot_follow_a_redirected_state_parent(local, tmp_path, capsys):
    cfg, _, probes = local
    root = Path(cfg["state_dir"])
    root.mkdir()
    alternate = tmp_path / "unrelated-state"
    alternate.mkdir()
    (root / "doctor").symlink_to(alternate, target_is_directory=True)
    code, rows, _ = invoke(cfg, capsys, "--offline")
    assert code == 1 and rows["config/runner"] == rows["config/primary-runner"] == "FAIL"
    assert rows["agent/cli"] == "SKIP" and not probes
    assert list(alternate.iterdir()) == []


def test_linux_key_settings_use_protected_file_reader(local, tmp_path, capsys, monkeypatch):
    cfg, _, _ = local
    path = str(tmp_path / "private-fixture.pem")
    cfg["app_auth"]["runner"] = {"app_id": 91827365, "key_file": path}
    save_policy(cfg)
    monkeypatch.setattr(app_tokens.sys, "platform", "linux")
    reads = []
    monkeypatch.setattr(app_tokens, "file_pem", lambda settings: reads.append(settings["key_file"]))
    code, rows, output = invoke(cfg, capsys, "--offline")
    assert code == 0 and rows["app/runner/settings"] == "PASS"
    assert reads == [path] and path not in output


def test_failed_lifecycle_still_checks_independent_pool(local, tmp_path, capsys):
    cfg, fake, _ = local
    pool_path = optional_configs(cfg, tmp_path)
    core.save(Path(cfg["state_dir"]) / "identity.json", {"repository": "example/other"})
    code, rows, _ = invoke(cfg, capsys, "--pool-config", str(pool_path))
    assert code == 1 and not fake.calls
    assert rows == {
        "config/lifecycle": "FAIL", "config/runner": "SKIP", "config/primary-runner": "SKIP",
        "config/pool": "PASS", "agent/cli": "SKIP", "build-user": "SKIP", "service": "SKIP",
        "smoke/last": "SKIP",
    }


def test_failure_output_hides_all_setup_details(local, tmp_path, capsys, monkeypatch):
    cfg, fake, _ = local
    pool_path = optional_configs(cfg, tmp_path)
    Path(cfg["digest_config"]).unlink()
    pool_path.unlink()
    fake.bad_keys.add(cfg["app_auth"]["product"]["app_id"])
    fake.bad_identity.add(cfg["app_auth"]["runner"]["app_id"])
    cfg["app_auth"]["product"]["keychain_service"] = "private-key-location-fixture"
    save_policy(cfg)
    for field in ("runner_config", "primary_runner_config"):
        template = core.read(cfg[field])
        template["agent"]["version_pattern"] = "No match"
        core.save(cfg[field], template)

    home_key = str(Path("/home") / "private-fixture" / "key.pem")

    def unavailable(*args, **kwargs):
        raise OSError(f"fixture-build {home_key}")

    monkeypatch.setattr(fixtures.runner, "build_preflight", unavailable)
    monkeypatch.setattr(service, "serving", lambda root: False)
    code, rows, output = invoke(cfg, capsys, "--pool-config", str(pool_path))
    assert code == 1
    for name in ("config/digest", "config/pool", "app/product/settings", "app/runner/identity",
                 "agent/cli", "build-user", "service"):
        assert rows[name] == "FAIL"
    assert rows["app/product/default"] == rows["app/product/identity"] == "SKIP"
    for private in (str(tmp_path), "91827364", "91827365", "private-key-location-fixture",
                    "synthetic-key-user", home_key, "fixture-build", VERSION):
        assert private not in output
    assert list(private_content.scan_text(output)) == []


@pytest.mark.parametrize("status,service_fails,expected", [(429, False, 75), (503, False, 75),
                                                           (403, False, 1), (503, True, 1)])
def test_token_failures_exit_matrix(local, capsys, monkeypatch, status, service_fails, expected):
    cfg, fake, _ = local
    fake.http[cfg["app_auth"]["runner"]["app_id"]] = status
    monkeypatch.setattr(service, "serving", lambda root: not service_fails)
    code, rows, _ = invoke(cfg, capsys)
    assert code == expected
    assert rows["app/runner/default"] == rows["app/runner/fetch"] == "FAIL"
    assert rows["app/runner/identity"] == "SKIP" and rows["app/product/identity"] == "PASS"


def test_service_checks_heartbeat_only_with_threshold(local, capsys, monkeypatch):
    cfg, _, _ = local
    called = []
    root = Path(cfg["state_dir"])
    root.mkdir(mode=0o700)

    def heartbeat(settings):
        called.append(settings)
        return time.time() - 100

    monkeypatch.setattr(service, "heartbeat", heartbeat)
    code, rows, _ = invoke(cfg, capsys, "--offline")
    assert code == 0 and rows["service"] == "PASS" and not called
    cfg["heartbeat_alert_seconds"] = cfg["poll_seconds"]
    save_policy(cfg)
    code, rows, _ = invoke(cfg, capsys, "--offline")
    assert code == 1 and rows["service"] == "FAIL" and len(called) == 1
    monkeypatch.setattr(service, "heartbeat", lambda settings: time.time())
    code, rows, output = invoke(cfg, capsys, "--offline")
    assert code == 0 and rows["service"] == "PASS" and "heartbeat is fresh" in output


def test_stopped_service_without_threshold_reports_the_polling_fix(local, capsys, monkeypatch):
    cfg, _, _ = local
    monkeypatch.setattr(service, "serving", lambda root: False)
    monkeypatch.setattr(service, "heartbeat", lambda _: pytest.fail("No heartbeat threshold configured"))
    code, rows, output = invoke(cfg, capsys, "--offline")
    assert code == 1 and rows["service"] == "FAIL"
    line = next(line for line in output.splitlines() if line.startswith("service "))
    assert "no alert threshold set" in line
    assert "docs/agentic-delivery-troubleshooting.md#is-the-service-still-polling" in line


def test_real_service_probe_neither_creates_nor_writes_lock(tmp_path):
    root = tmp_path / "without-state"
    assert not service.serving(root) and not root.exists()
    root.mkdir()
    lock_path = root / "serve.lock"
    lock_path.write_bytes(b"synthetic lock")
    with lock_path.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert service.serving(root)
    assert not service.serving(root)
    assert lock_path.read_bytes() == b"synthetic lock"


def test_deadline_unwinds_checks_and_restores_alarm(local, capsys, monkeypatch):
    cfg, _, _ = local
    before = signal.getsignal(signal.SIGALRM)
    alarms = []

    def paused(settings):
        try:
            signal.raise_signal(signal.SIGALRM)
        except Exception:
            pytest.fail("The deadline must escape broad exception handling")

    monkeypatch.setattr(app_tokens, "keychain_pem", paused)
    monkeypatch.setattr(signal, "alarm", alarms.append)
    code, rows, _ = invoke(cfg, capsys)
    assert code == 75 and alarms == [110, 0] and signal.getsignal(signal.SIGALRM) == before
    assert rows == {"config/lifecycle": "PASS", "config/runner": "PASS",
                    "config/primary-runner": "PASS", "deadline": "FAIL"}


def test_manifest_and_isolated_private_cli(tmp_path):
    entries = core.read(ROOT / "release-files.json")["entries"]
    matches = [item for item in entries if item["source"] == "lifecycle/doctor.py"]
    assert len(matches) == 1 and matches[0]["kind"] == "private"
    assert matches[0]["destination"] == "lifecycle/doctor.py"
    for item in entries:
        if item["kind"] == "private":
            destination = tmp_path / item["destination"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes((ROOT / item["source"]).read_bytes())
    args = [sys.executable, "-I", "-B", str(tmp_path / "lifecycle/doctor.py"),
            "--config", str(tmp_path / "missing.json"), "--offline"]
    result = subprocess.run(args, cwd="/", capture_output=True, text=True, timeout=20)
    assert result.returncode == 1 and "config/lifecycle FAIL" in result.stdout and not result.stderr
    result = subprocess.run([*args, "--unknown", str(tmp_path)], cwd="/", capture_output=True, text=True, timeout=20)
    assert result.returncode == 2 and str(tmp_path) not in result.stderr and not result.stdout
