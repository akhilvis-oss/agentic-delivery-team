"""Exercise the owner units command without touching launchd or systemd."""

import http.client
import os
from pathlib import Path
import plistlib
import shutil
import ssl
import stat
import subprocess
from types import SimpleNamespace

import pytest

from lifecycle import setup, units
from scripts import release_files


FIXTURES = Path(__file__).resolve().parents[1] / "templates"


@pytest.fixture(params=["darwin", "linux"])
def machine(tmp_path, monkeypatch, request):
    mac = request.param == "darwin"
    root = tmp_path.resolve()
    home, kit = root / "home", root / 'export & < é \" % $ \\'
    home.mkdir(mode=0o700)
    shutil.copytree(FIXTURES, kit / "templates")
    private = home / ".config" / "private"
    private.mkdir(mode=0o700, parents=True)
    config = private / 'fixture " $ & < %.json'
    config.write_text("fixture bytes\n")
    config.chmod(0o600)
    destination = home / ("Library/LaunchAgents" if mac else ".config/systemd/user")
    manager = units.Manager(mac, "fixture", home, destination)
    first = root / 'cli & < é " $ % \\'
    second = root / "extra CLI"
    first.mkdir()
    second.mkdir()
    captured = f"{first}:{second}"
    raw_path = f":relative:{first}:{root / 'absent'}:{second}:{first}"
    exe = root / 'python & < é " % $ \\'
    exe.symlink_to("/usr/bin/true")
    state = SimpleNamespace(
        root=root, home=home, kit=kit, private=private, config=config, destination=destination,
        manager=manager, captured=captured, raw_path=raw_path, exe=str(exe), mac=mac,
        cfg={"repository": "example/Fixture_Repo", "repository_root": str(root / "checkout"),
             "worktree_root": str(root / "worktrees"), "state_dir": str(private / "state"), "poll_seconds": 10},
        events=[], active=set(), known=True, serving=False, jobs=[], now=0, doctor=True,
        tls=0, verifier=0, start_code=0, reload_code=0, stuck=False, poll="fresh", started=0,
        doctor_paths=[], runtime_dirs=[],
    )
    monkeypatch.setattr(units, "EXPORT", kit)
    monkeypatch.setattr(units.sys, "platform", request.param)
    monkeypatch.setattr(units.sys, "executable", state.exe)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", raw_path)
    for key in ("XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", "fixture-certificate-file")
    monkeypatch.setenv("SSL_CERT_DIR", "fixture-certificate-directory")
    monkeypatch.setattr(units.core, "load_config", lambda path: state.cfg if path == config else pytest.fail("config"))
    monkeypatch.setattr(units.service, "validate_local", lambda cfg: None)

    # Mask ambient sticky temp ancestors only. All directories in the fixture
    # itself use real modes and real writes.
    original_lstat = Path.lstat
    ambient = set(root.parents)

    def lstat(path):
        info = original_lstat(path)
        if path in ambient and info.st_mode & 0o022:
            return os.stat_result((info.st_mode & ~0o022, *info[1:]))
        return info

    monkeypatch.setattr(Path, "lstat", lstat)

    def sleep(seconds):
        state.now += seconds

    monkeypatch.setattr(units, "time", SimpleNamespace(
        time=lambda: 1000 + state.now, monotonic=lambda: state.now, sleep=sleep,
    ))
    monkeypatch.setattr(units.service, "serving", lambda root: state.serving)
    monkeypatch.setattr(units.service, "jobs", lambda cfg: state.jobs)

    def heartbeat(cfg):
        state.events.append(("heartbeat", state.now))
        if state.poll == "exit":
            state.active.discard(manager.serve)
            state.serving = False
        return 1000 + state.now if state.poll == "fresh" and state.now > state.started else 999

    monkeypatch.setattr(units.service, "heartbeat", heartbeat)

    def doctor(argv):
        state.events.append(("doctor",))
        assert argv == ["--config", str(config), "--offline"]
        state.doctor_paths.append(os.environ["PATH"])
        print("doctor fixture rows")
        return 71

    monkeypatch.setattr(units.doctor, "main", doctor)
    monkeypatch.setattr(units.doctor, "service_health", lambda cfg: (state.doctor, ""))

    def do(argv, **kwargs):
        command = tuple(argv)
        state.events.append(command)
        assert kwargs["cwd"] == "/"
        assert kwargs["stderr"] == kwargs["stdout"] == subprocess.DEVNULL
        if argv[0] == state.exe:
            assert argv[1:3] == ["-I", "-c"] and kwargs["timeout"] == 60
            assert kwargs["env"] == {"HOME": str(home), "PATH": units.SYSTEM_PATH}
            return subprocess.CompletedProcess(argv, state.tls, stdout="TLS private diagnostic")
        if argv[0] in {"plutil", "systemd-analyze"}:
            if argv[0] == "systemd-analyze":
                runtime = Path(kwargs["env"]["XDG_RUNTIME_DIR"])
                assert runtime.is_dir()
                state.runtime_dirs.append(runtime)
            return subprocess.CompletedProcess(argv, state.verifier, stderr="Verifier private diagnostic")
        if argv[:3] == ["systemctl", "--user", "show-environment"]:
            return subprocess.CompletedProcess(argv, 0 if state.known else 1)
        if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
            return subprocess.CompletedProcess(argv, state.reload_code)
        action = argv[1] if mac else argv[2]
        if action in {"print", "bootout"}:
            name = argv[-1].split("/")[-1] + ".plist"
        else:
            name = Path(argv[-1]).name
        if action in {"print", "is-active"}:
            code = 0 if name in state.active else 1
        elif action in {"enable", "bootstrap"}:
            assert (destination / name).is_file()
            code = state.start_code
            if not code:
                state.active.add(name)
                if name == manager.serve:
                    state.serving = True
                    state.started = state.now
        elif action in {"bootout", "disable", "stop"}:
            code = 0
            if not state.stuck:
                state.active.discard(name)
                if name == manager.serve:
                    state.serving = False
        else:
            pytest.fail(command)
        return subprocess.CompletedProcess(argv, code, stderr="Manager private diagnostic")

    monkeypatch.setattr(subprocess, "run", do)
    state.run = lambda *args: units.main(["--config", str(config), "--prefix", "fixture", *args])
    state.desired = lambda: units.render(manager, kit, config, state.exe, captured)
    return state


def seed(machine, *, different=False, active=False):
    machine.destination.mkdir(parents=True)
    for name, data in machine.desired().items():
        path = machine.destination / name
        path.write_bytes(b"prior unit" if different else data)
        path.chmod(0o600)
    if active:
        machine.active.update((machine.manager.serve, machine.manager.watchdog))
        machine.serving = True


def snapshot(machine):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in machine.home.rglob("*") if p.is_file()}


def actions(machine):
    return tuple(event[1 if event[0] == "launchctl" else 2] for event in machine.events
                 if event[:2] in {("launchctl", "bootstrap"), ("launchctl", "bootout")}
                 or event[:2] == ("systemctl", "--user")
                 and event[2] in {"enable", "disable", "stop", "daemon-reload"})


def test_prefix_names_are_deterministic():
    assert units.unit_prefix(None, {"repository": "owner/Sample_é.X"}) == "agentic-delivery-sample---x"
    assert units.unit_prefix("b" * 63, {"repository": "owner/repo"}) == "b" * 63
    for name in ("b" * 64, "-bad", "UPPER", "bad/name", ""):
        with pytest.raises(units.Refused, match="--prefix"):
            units.unit_prefix(name, {"repository": "owner/repo"})
    with pytest.raises(units.Refused, match="--prefix"):
        units.unit_prefix(None, {"repository": "owner/" + "x" * 64})
    mac = units.Manager(True, "fixture", Path("/"), Path("/"))
    linux = units.Manager(False, "fixture", Path("/"), Path("/"))
    assert (mac.serve, mac.watchdog) == ("org.fixture.plist", "org.fixture-watchdog.plist")
    assert (linux.serve, linux.watchdog_service, linux.watchdog) == (
        "fixture.service", "fixture-watchdog.service", "fixture-watchdog.timer")


def test_render_keeps_python_symlink_escaping_and_is_idempotent(machine, capsys):
    assert machine.run() == 0
    root = machine.private / "units"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    for name, expected in machine.desired().items():
        f = root / name
        assert f.read_bytes() == expected
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    data = (root / machine.manager.serve).read_bytes()
    if machine.mac:
        unit = plistlib.loads(data)
        assert unit["ProgramArguments"] == [
            machine.exe, "-m", "lifecycle.service", "--config", str(machine.config), "serve"]
        assert unit["WorkingDirectory"] == str(machine.kit)
        assert unit["Label"] == "org.fixture"
        assert unit["EnvironmentVariables"] == {"PATH": machine.captured}
        assert unit["StandardOutPath"] == str(machine.private / "logs/fixture.out.log")
    else:
        text = data.decode()
        assert f"WorkingDirectory={str(machine.kit).replace('%', '%%')}/\n" in text
        assert r'python & < é \" %% $$ \\' in text
        assert r'fixture \" $$ & < %%.json' in text
        assert r'cli & < é \" $ %% \\' in text
        assert 'Environment="PATH=' in text and '"\nExecStart=' in text
        assert "Unit=fixture-watchdog.service" in (root / machine.manager.watchdog).read_text()
        assert all(not path.exists() for path in machine.runtime_dirs)
    before = snapshot(machine)
    assert machine.run() == 0
    assert snapshot(machine) == before
    assert machine.config.read_bytes() == b"fixture bytes\n"
    assert not machine.destination.exists()
    assert not (machine.private / "logs").exists()
    assert all(event[0] not in {"launchctl", "systemctl"} for event in machine.events)
    output = capsys.readouterr()
    assert str(machine.config) not in output.out
    assert "private diagnostic" not in (output.out + output.err)


def test_plan_matches_all_states_without_writes_or_probe(machine, capsys):
    name = machine.manager.serve
    root = machine.private / "units"
    data = machine.desired()[name]
    root.mkdir(mode=0o700)
    machine.destination.mkdir(parents=True)
    rendered, installed = root / name, machine.destination / name
    for status in ("missing", "rendered", "installed and different", "installed", "loaded"):
        if status == "missing":
            rendered.write_bytes(b"different")
        elif status == "rendered":
            rendered.write_bytes(data)
        elif status == "installed and different":
            installed.write_bytes(b"older unit")
        elif status == "installed":
            installed.write_bytes(data)
        else:
            machine.active.add(name)
        before = snapshot(machine)
        assert machine.run("--plan") == 0
        output = capsys.readouterr().out
        assert f"{name} {status}\n" in output and "Alerts are off." in output
        assert snapshot(machine) == before
    assert all(ev[:2] == ("launchctl", "print") or
               ev[:3] in {("systemctl", "--user", "show-environment"), ("systemctl", "--user", "is-active")}
               for ev in machine.events)


@pytest.mark.parametrize(("extra", "error"), [
    (["--plan", "--install"], 2), (["--replace"], 2), (["--plan", "--replace"], 2),
])
def test_usage_combinations_are_fixed(machine, extra, error, capsys):
    with pytest.raises(SystemExit) as caught:
        machine.run(*extra)
    assert caught.value.code == error
    assert capsys.readouterr().err == "Invalid units arguments. Run units.py --help.\n"
    assert not machine.events


@pytest.mark.parametrize(("kind", "message"), [
    ("upgrade", "upgrade variant"), ("checkout", "outside the source checkout"),
    ("worktree", "outside the source checkout"), ("root", "unprivileged"), ("platform", "macOS or Linux"),
    ("python", "absolute Python"), ("path_bytes", "PATH must contain"), ("path_control", "PATH must contain"),
    ("empty_path", "PATH must contain"), ("python_control", "Unit paths must"),
])
def test_common_refusals_precede_all_writes(machine, monkeypatch, capsys, kind, message):
    if kind == "upgrade":
        machine.cfg["upgrade"] = {}
    elif kind in {"checkout", "worktree"}:
        machine.cfg[{"checkout": "repository_root", "worktree": "worktree_root"}[kind]] = str(machine.kit.parent)
    elif kind == "root":
        monkeypatch.setattr(os, "geteuid", lambda: 0)
    elif kind == "platform":
        monkeypatch.setattr(units.sys, "platform", "win32")
    elif kind == "python":
        monkeypatch.setattr(units.sys, "executable", "relative")
    elif kind == "python_control":
        monkeypatch.setattr(units.sys, "executable", "/fixture/new\nline")
    else:
        monkeypatch.setenv("PATH", {"path_bytes": "/bin:x\udcff", "path_control": "a\nb:/bin",
                                     "empty_path": ":"}[kind])
    before = snapshot(machine)
    for args in (("--plan",), (), ("--install",)):
        assert machine.run(*args) == 1
        assert message in capsys.readouterr().err
    assert snapshot(machine) == before and not machine.events


@pytest.mark.parametrize(("code", "message"), [(3, "cannot verify GitHub's certificate"), (1, "unreachable")])
def test_tls_refuses_before_writes(machine, capsys, code, message):
    machine.tls = code
    before = snapshot(machine)
    assert machine.run("--install") == 1
    out = capsys.readouterr()
    assert message in out.err and "No changes." in out.err
    assert "private diagnostic" not in (out.err + out.out)
    assert snapshot(machine) == before


@pytest.mark.parametrize(("problem", "exit_code"), [(403, 0), (503, 0), ("certificate", 3), ("network", 1)])
def test_tls_child_protocol(monkeypatch, problem, exit_code):
    calls = []

    def context():
        return "default tls"

    def connect(host, *, context, timeout):
        calls.append((host, context, timeout))

        def getresponse():
            if problem == "certificate":
                raise ssl.SSLCertVerificationError()
            if problem == "network":
                raise TimeoutError()
            return SimpleNamespace(status=problem)

        return SimpleNamespace(
            request=lambda *args: calls.append(args), getresponse=getresponse, close=lambda: calls.append("closed"))

    monkeypatch.setattr(ssl, "create_default_context", context)
    monkeypatch.setattr(http.client, "HTTPSConnection", connect)
    if exit_code:
        with pytest.raises(SystemExit) as caught:
            exec(units.TLS, {})
        assert caught.value.code == exit_code
    else:
        exec(units.TLS, {})
    assert calls == [("api.github.com", "default tls", 55), ("GET", "/"), "closed"]


def test_installs_and_starts_in_heartbeat_order(machine, capsys):
    assert machine.run("--install") == 0
    expected = ("bootstrap", "bootstrap") if machine.mac else ("daemon-reload", "enable", "enable")
    assert actions(machine) == expected
    first_heartbeat = machine.events.index(("heartbeat", 1))
    last_start = max(index for index, ev in enumerate(machine.events) if "bootstrap" in ev or "enable" in ev)
    assert first_heartbeat < last_start
    assert machine.doctor_paths == [machine.captured]
    assert os.environ["PATH"] == machine.raw_path
    assert machine.config.read_bytes() == b"fixture bytes\n"
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in machine.destination.iterdir())
    assert stat.S_IMODE(machine.destination.stat().st_mode) == 0o700
    text = capsys.readouterr().out
    assert "doctor.py" in text and "Alerts are off." in text and "service's PATH" in text
    assert str(machine.home) not in text and "private diagnostic" not in text
    if machine.mac:
        assert "launchctl bootout" in text and "about a line a minute" in text
        assert stat.S_IMODE((machine.private / "logs").stat().st_mode) == 0o700
    else:
        assert "journalctl --user" in text and 'loginctl enable-linger "$(id -un)"' in text


def test_replace_stops_watchdog_before_serve_and_reloads(machine):
    seed(machine, different=True, active=True)
    assert machine.run("--install", "--replace") == 0
    assert actions(machine) == (("bootout", "bootout", "bootstrap", "bootstrap") if machine.mac
                                else ("disable", "stop", "daemon-reload", "enable", "enable"))
    stop_events = [ev[-1] for ev in machine.events if "bootout" in ev or "disable" in ev or "stop" in ev]
    assert "watchdog" in stop_events[0] and "watchdog" not in stop_events[1]


def test_identical_running_units_kept_and_not_restarted(machine):
    seed(machine, active=True)
    before = snapshot(machine)
    assert machine.run("--install", "--replace") == 0
    assert actions(machine) == (() if machine.mac else ("daemon-reload",))
    assert all(snapshot(machine)[key] == val for key, val in before.items())


@pytest.mark.parametrize(("condition", "message"), [
    ("different", "Installed units differ"),
    ("other_service", "already running for this state"),
    ("build", "A lifecycle build is running"),
])
def test_install_refusals_before_rendering(machine, capsys, condition, message):
    if condition == "different":
        seed(machine, different=True)
    elif condition == "other_service":
        machine.serving = True
    else:
        seed(machine, different=True, active=True)
        machine.jobs = [{"status": "running_worker"}]
    before = snapshot(machine)
    args = ("--replace",) if condition == "build" else ()
    assert machine.run("--install", *args) == 1
    assert message in capsys.readouterr().err
    assert snapshot(machine) == before and not (machine.private / "units").exists()
    assert machine.exe not in [item[0] for item in machine.events]


def test_stale_running_job_is_allowed_when_stopped(machine):
    seed(machine, different=True)
    machine.jobs = [{"status": "running_worker"}]
    assert machine.run("--install", "--replace") == 0


@pytest.mark.parametrize("prior", [False, True])
def test_threshold_timeout_defers_watchdog(machine, capsys, prior):
    if prior:
        seed(machine, different=True, active=True)
    machine.cfg["heartbeat_alert_seconds"] = 600
    machine.poll = "stale"
    args = ("--replace",) if prior else ()
    assert machine.run("--install", *args) == 75
    assert machine.manager.watchdog not in machine.active
    assert (machine.destination / machine.manager.watchdog).exists() != machine.mac
    output = capsys.readouterr()
    assert "first poll has not finished" in output.out and "Alerts are off." not in output.out
    assert ("--install" if machine.mac else "systemctl --user enable --now fixture-watchdog.timer") in output.out


def test_old_mac_job_still_loaded_refuses(machine, capsys):
    if not machine.mac:
        pytest.skip("launchctl loaded-state timeout")
    seed(machine, different=True, active=True)
    machine.stuck = True
    before = snapshot(machine)
    assert machine.run("--install", "--replace") == 1
    assert "The old service did not stop. Nothing reinstalled." in capsys.readouterr().err
    assert machine.now == 10
    assert all(snapshot(machine)[key] == val for key, val in before.items())
    assert actions(machine) == ("bootout",)


def test_missing_user_manager_renders_only_after_checks(machine, capsys):
    if machine.mac:
        pytest.skip("systemd user manager")
    machine.known = False
    before = snapshot(machine)
    assert machine.run("--plan") == 0
    assert "No systemd user manager." in capsys.readouterr().out
    assert snapshot(machine) == before
    assert machine.run("--install") == 1
    assert "Rendered units are in place" in capsys.readouterr().err
    assert (machine.private / "units" / machine.manager.serve).is_file()
    assert not machine.destination.exists() and not actions(machine)


def test_verifier_failure_leaves_only_rendered_files(machine, capsys):
    machine.verifier = 1
    assert machine.run("--install") == 1
    assert (machine.private / "units" / machine.manager.serve).exists()
    assert not machine.destination.exists()
    assert not (machine.private / "logs").exists()
    assert capsys.readouterr().err == units.VERIFY_FAILED + "\n"


@pytest.mark.parametrize("failure", ["start", "exit", "health"])
def test_start_failures_report_status_and_handover(machine, capsys, failure):
    if failure == "start":
        machine.start_code = 1
    elif failure == "exit":
        machine.poll = "exit"
    else:
        machine.doctor = False
    assert machine.run("--install") == 1
    out = capsys.readouterr()
    assert units.START_FAILED in out.err and "doctor.py" in out.out
    assert "private diagnostic" not in (out.out + out.err)
    if failure == "exit":
        assert machine.now <= 1
    assert machine.config.read_bytes() == b"fixture bytes\n"


def test_new_command_is_in_fixed_private_export_and_setup_hands_it_over(monkeypatch, capsys):
    manifest = release_files.load_manifest()
    assert [entry["kind"] for entry in manifest["entries"] if entry["source"] == "lifecycle/units.py"] == ["private"]
    monkeypatch.setattr(setup.doctor, "main", lambda _: 0)
    setup.handover(Path("fixture"))
    text = capsys.readouterr().out
    assert 'set PYTHON to the absolute Python' in text
    for mode in ("--plan", "--install"):
        assert f'"$PYTHON" -I -B "$EXPORT/lifecycle/units.py" --config "$PRIVATE_CONFIG" {mode}' in text


def test_failed_daemon_reload_leaves_units_installed(machine, capsys):
    if machine.mac:
        pytest.skip("systemd reload")
    machine.reload_code = 1
    assert machine.run("--install") == 1
    output = capsys.readouterr()
    assert output.err == units.START_FAILED + "\n"
    assert "systemctl --user disable --now fixture-watchdog.timer" in output.out
    assert "systemctl --user disable --now fixture.service" in output.out
    assert "rm -- " in output.out
    assert all((machine.destination / name).is_file() for name in machine.desired())
    assert actions(machine) == ("daemon-reload",)


def test_tls_child_start_failure_is_unreachable(machine, monkeypatch, capsys):
    original = subprocess.run

    def cannot_start(argv, **options):
        if argv[0] == machine.exe:
            raise OSError("fixture diagnostic")
        return original(argv, **options)

    monkeypatch.setattr(subprocess, "run", cannot_start)
    assert machine.run("--install") == 1
    assert "GitHub is unreachable" in capsys.readouterr().err
    assert not (machine.private / "units").exists()


def test_linux_units_pass_real_verifier_where_available(tmp_path, monkeypatch):
    if shutil.which("systemd-analyze", path=units.SYSTEM_PATH) is None:
        pytest.skip("systemd-analyze unavailable")
    home = tmp_path / "home"
    home.mkdir()
    kit = tmp_path / 'kit & " $ % \\'
    shutil.copytree(FIXTURES, kit / "templates")
    manager = units.Manager(False, "fixture", home, home / ".config/systemd/user")
    config = home / 'config $ % ".json'
    for name, data in units.render(manager, kit, config, "/usr/bin/true", f"{kit}:/usr/bin").items():
        (home / name).write_bytes(data)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert units.verify(manager, sorted(home.iterdir()))


@pytest.mark.parametrize("replacement", [False, True])
def test_timed_out_launchctl_probe_refuses_to_bootstrap_or_replace(machine, monkeypatch, capsys, replacement):
    if not machine.mac:
        pytest.skip("launchctl status failure")
    if replacement:
        seed(machine, different=True, active=True)
    before = snapshot(machine)
    original = subprocess.run

    def timeout_probe(argv, **kwargs):
        stop_attempted = any("bootout" in event for event in machine.events)
        if argv[:2] == ["launchctl", "print"] and (not replacement or stop_attempted):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", timeout_probe)
    args = ("--replace",) if replacement else ()
    assert machine.run("--install", *args) == 1
    assert actions(machine) == (("bootout",) if replacement else ())
    if replacement:
        assert all(snapshot(machine)[key] == val for key, val in before.items())
        assert units.STOP_FAILED in capsys.readouterr().err


@pytest.mark.parametrize("watchdog_installed", [True, False])
def test_replace_rechecks_active_build_after_watchdog_stops(machine, monkeypatch, capsys, watchdog_installed):
    seed(machine, different=True, active=True)
    if not watchdog_installed:
        (machine.destination / machine.manager.watchdog).unlink()
    before = snapshot(machine)
    original = subprocess.run

    def start_job_after_stop(argv, **kwargs):
        result = original(argv, **kwargs)
        if ("bootout" in argv or "disable" in argv) and "watchdog" in argv[-1]:
            machine.jobs = [{"status": "running_worker"}]
        return result

    monkeypatch.setattr(subprocess, "run", start_job_after_stop)
    assert machine.run("--install", "--replace") == 1
    assert machine.serving and machine.manager.serve in machine.active
    assert actions(machine) == (("bootout",) if machine.mac else ("disable",))
    assert all(snapshot(machine)[key] == val for key, val in before.items())
    message = "A lifecycle build started after the watchdog stopped. The watchdog is stopped. Re-run --replace after the build finishes"
    if watchdog_installed:
        command = ('launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/org.fixture-watchdog.plist"'
                   if machine.mac else 'systemctl --user enable --now fixture-watchdog.timer')
        message += ", or start the watchdog now:\n" + command
    else:
        message += "."
    assert capsys.readouterr().err == message + "\n"


def test_render_normalizes_matching_units_to_0600_without_changing_bytes_or_mtime(machine):
    assert machine.run() == 0
    path = machine.private / "units" / machine.manager.serve
    path.chmod(0o644)
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert machine.run() == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_identical_replace_is_ordinary_install_even_with_running_build(machine):
    seed(machine, active=True)
    machine.jobs = [{"status": "running_worker"}]
    before = snapshot(machine)
    assert machine.run("--install", "--replace") == 0
    assert actions(machine) == (() if machine.mac else ("daemon-reload",))
    assert all(snapshot(machine)[key] == val for key, val in before.items())


def test_replace_rechecks_build_after_final_serve_status_probe(machine, monkeypatch, capsys):
    if not machine.mac:
        pytest.skip("launchctl status ordering")
    seed(machine, different=True, active=True)
    prior = snapshot(machine)
    original = subprocess.run

    def start_job_during_serve_probe(argv, **kwargs):
        result = original(argv, **kwargs)
        if (argv == ["launchctl", "print", machine.manager.job(machine.manager.serve)]
                and any("bootout" in event and "watchdog" in event[-1] for event in machine.events)):
            machine.jobs = [{"status": "running_worker"}]
        return result

    monkeypatch.setattr(subprocess, "run", start_job_during_serve_probe)
    assert machine.run("--install", "--replace") == 1
    assert "A lifecycle build started" in capsys.readouterr().err
    assert machine.serving and actions(machine) == ("bootout",)
    assert all(snapshot(machine)[key] == value for key, value in prior.items())


def test_setup_refusal_is_shown(machine, monkeypatch, capsys):
    def refuse(_):
        raise setup.Refused("The private folder is group- or world-writable.")

    monkeypatch.setattr(units, "run", refuse)
    assert machine.run("--install") == 1
    assert capsys.readouterr().err == "The private folder is group- or world-writable.\n"
