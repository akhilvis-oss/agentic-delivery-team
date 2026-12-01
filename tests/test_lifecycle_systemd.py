"""Contract and native verification for the owner-rendered Linux user units."""

import configparser
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata

import pytest

from lifecycle import service, upgrade
from test_lifecycle import Hub
from test_lifecycle_observability import beat, configured as configure_watchdog
from test_lifecycle_upgrade import (
    NEW,
    OLD,
    configured as configure_upgrade,
    exporter,
    installs,
    transport,
)


ROOT = Path(__file__).resolve().parents[1]
SERVICES = ("serve", "serve-upgrade", "watchdog", "smoke")
TIMERS = ("watchdog", "smoke")
UNIT_NAMES = (*(name + ".service" for name in SERVICES), *(name + ".timer" for name in TIMERS))
PREFIX = "example-lifecycle"
ENV_WRAPPER = ["/usr/bin/env", "--"]


def template(name):
    return ROOT / "templates" / f"lifecycle-{name}.example"


def sections(text):
    result = configparser.ConfigParser(interpolation=None)
    result.read_string(text)
    return result


def unit(name):
    return sections(template(name).read_text())


def escape_path(value, *, command):
    if not Path(value).is_absolute() or any(unicodedata.category(c) == "Cc" for c in value):
        raise ValueError("Unit path must be absolute and free of control characters")
    value = value.replace("%", "%%")
    if command:
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
    if value.endswith("\\") or value[-1].isspace():
        return value + "/"
    return value


def render(name, paths):
    # Test-only reference for the directive-specific substitutions in INSTALL.md.
    def replace(line):
        def token(match):
            key = match[0]
            if key == "__UNIT_PREFIX__":
                return PREFIX
            return escape_path(paths[key], command=line.startswith("ExecStart="))

        return re.sub(r"__[A-Z_]+__", token, line)

    return "\n".join(replace(line) for line in template(name).read_text().splitlines()) + "\n"


def command(value):
    # These units contain only literal arguments and use no environment references.
    return [word.replace("%%", "%").replace("$$", "$") for word in shlex.split(value)]


def plist_for(name):
    return plistlib.loads((ROOT / "templates" / f"lifecycle-{name}.plist.example").read_bytes())


@pytest.mark.parametrize("name", SERVICES)
def test_service_matches_plist_command_and_environment(name):
    parsed = unit(name + ".service")
    config = parsed["Service"]
    plist = plist_for(name)
    args = command(config["ExecStart"])
    if name != "serve-upgrade":
        assert args[:2] == ENV_WRAPPER
        args = args[2:]
    assert args == plist["ProgramArguments"]
    assert config.get("WorkingDirectory") == plist.get("WorkingDirectory")
    assert not any(key.startswith("environment") for key in config)
    assert config["UMask"] == "0077"
    if name in TIMERS:
        assert config["Type"] == "oneshot"
        assert config.get("RemainAfterExit", "no") == "no"
    else:
        assert config["Restart"] == "on-failure"
        assert config["RestartSec"] == f"{plist['ThrottleInterval']}s"
        assert parsed["Unit"]["StartLimitIntervalSec"] == "0"
        assert parsed["Install"]["WantedBy"] == "default.target"
        assert config.get("RestartForceExitStatus") == ("0" if name == "serve-upgrade" else None)


@pytest.mark.parametrize("name", TIMERS)
def test_timer_activates_its_own_nonoverlapping_service(name):
    parsed = unit(name + ".timer")
    timer = parsed["Timer"]
    assert timer["Unit"] == f"__UNIT_PREFIX__-{name}.service"
    assert timer["OnActiveSec"] == "1s"
    assert timer["OnUnitActiveSec"] == str(plist_for(name)["StartInterval"])
    assert timer["AccuracySec"] == "1s"
    assert timer["WakeSystem"] == timer["Persistent"] == "false"
    assert parsed["Install"]["WantedBy"] == "timers.target"


def test_six_new_sources_use_the_private_manifest_kind():
    entries = json.loads((ROOT / "release-files.json").read_text())["entries"]
    names = {template(name).relative_to(ROOT).as_posix() for name in UNIT_NAMES}
    matches = [(entry["source"], entry["destination"], entry["kind"]) for entry in entries
               if entry["source"] in names]
    assert sorted(matches) == sorted((name, name, "private") for name in names)


@pytest.mark.parametrize("bad", ["/invalid\npath", "/invalid\x7fpath", "/invalid\tpath", "relative"])
def test_documented_rendering_refuses_invalid_paths(bad):
    paths = {
        "__KIT_DIRECTORY__": "/valid-fixture",
        "__ABSOLUTE_PYTHON__": "/valid-fixture/python",
        "__PRIVATE_CONFIG__": "/valid-fixture/config",
    }
    for key in paths:
        with pytest.raises(ValueError, match="absolute and free of control"):
            render("serve.service", paths | {key: bad})


@pytest.fixture
def literal_paths(tmp_path):
    root = tmp_path.resolve() / 'paths with spaces % " \\ $literal'
    root.mkdir()
    folder = root / "versions"
    first = root / "first install"
    config = root / "private config"
    folder.mkdir()
    first.mkdir()
    config.touch()
    python = root / "fixed-python"
    python.symlink_to(sys.executable)
    launcher = root / "installed launcher"
    shutil.copyfile(ROOT / "templates/lifecycle-launch.sh", launcher)
    return {
        "__KIT_DIRECTORY__": str(first),
        "__ABSOLUTE_PYTHON__": str(python),
        "__PRIVATE_CONFIG__": str(config),
        "__INSTALLED_LAUNCHER__": str(launcher),
        "__VERSIONS_DIRECTORY__": str(folder),
        "__FIRST_INSTALL__": str(first),
    }


@pytest.mark.parametrize("variant", ("serve", "serve-upgrade"))
def test_native_user_unit_verification(tmp_path, literal_paths, variant):
    analyzer = shutil.which("systemd-analyze")
    if analyzer is None:
        pytest.skip("native systemd-analyze unavailable on this host")
    runtime = tmp_path / "user-runtime"
    runtime.mkdir(mode=0o700)
    files = []
    for name in (variant + ".service", "watchdog.service", "watchdog.timer", "smoke.service", "smoke.timer"):
        dest = tmp_path / (f"{PREFIX}.service" if name == variant + ".service" else f"{PREFIX}-{name}")
        text = render(name, literal_paths)
        dest.write_text(text)
        dest.chmod(0o600)
        if name.endswith(".service"):
            parsed = sections(text)["Service"]
            assert command(parsed["ExecStart"])[-2] == literal_paths["__PRIVATE_CONFIG__"]
            if "WorkingDirectory" in parsed:
                assert parsed["WorkingDirectory"].replace("%%", "%") == literal_paths["__KIT_DIRECTORY__"]
        files.append(dest)
    # The verifier loads units in its own test manager without starting them.
    # Use a scratch runtime directory even on a CI host with no login manager.
    result = subprocess.run(
        [analyzer, "--user", "verify", *map(str, files)],
        env={**os.environ, "XDG_RUNTIME_DIR": str(runtime), "SYSTEMD_LOG_COLOR": "0"},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert not any(f"{path}:" in result.stderr for path in files), result.stderr


@pytest.mark.parametrize("variant", ("serve", "serve-upgrade"))
def test_rendered_launch_preserves_literal_directory_and_environment(literal_paths, variant):
    config = sections(render(variant + ".service", literal_paths))["Service"]
    args = command(config["ExecStart"])
    cwd = config.get("WorkingDirectory")
    if cwd:
        cwd = cwd.replace("%%", "%")
    executable, module_flag = args.index("-m") - 1, args.index("-m")
    assert args[executable] == literal_paths["__ABSOLUTE_PYTHON__"]
    probe = 'import json, os, sys; print(json.dumps([os.getcwd(), os.environ.get("ADT_VERSIONS_DIR"), sys.argv[1]]))'
    env = {"PATH": os.defpath, "ADT_VERSIONS_DIR": "inherited-fixture"}
    result = subprocess.run(args[:module_flag] + ["-c", probe, args[-2]], cwd=cwd, env=env,
                            capture_output=True, text=True, check=True, timeout=10)
    versions = literal_paths["__VERSIONS_DIRECTORY__"] if variant == "serve-upgrade" else "inherited-fixture"
    assert json.loads(result.stdout) == [
        literal_paths["__FIRST_INSTALL__"], versions, literal_paths["__PRIVATE_CONFIG__"],
    ]


def launcher_probe(folder, first, status):
    config = unit("serve-upgrade.service")["Service"]
    values = {
        "__INSTALLED_LAUNCHER__": str(ROOT / "templates/lifecycle-launch.sh"),
        "__VERSIONS_DIRECTORY__": str(folder),
        "__FIRST_INSTALL__": str(first),
        "__ABSOLUTE_PYTHON__": sys.executable,
        "__PRIVATE_CONFIG__": str(first / "config"),
    }
    args = command(sections(render("serve-upgrade.service", values))["Service"]["ExecStart"])
    probe = "import os, sys; print(os.getcwd()); raise SystemExit(int(sys.argv[1]))"
    result = subprocess.run(args[:args.index("-m")] + ["-c", probe, str(status)],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == status
    # Model the unit's restart decision. Native syntax is verified separately.
    force = config.get("RestartForceExitStatus", "").split()
    restarts = str(status) in force or status != 0 and config["Restart"] == "on-failure"
    return result.stdout.strip(), restarts


def test_upgrade_unit_restarts_after_actual_successful_switch(tmp_path, monkeypatch):
    cfg, folder = configure_upgrade(tmp_path, monkeypatch)
    transport(monkeypatch, cfg)
    exporter(monkeypatch)
    status = service.run_loop(cfg, Hub(cfg).client(), "serve")
    assert status == 0
    assert upgrade.read(folder)["pending"] == NEW
    first = tmp_path / "first install"
    first.mkdir()
    folder_before, restart = launcher_probe(folder, first, status)
    assert folder_before == str(folder / NEW / "install")
    assert restart


@pytest.mark.parametrize("status, expired", ((1, False), (70, True)))
def test_upgrade_unit_restarts_failed_start_and_exit_70(tmp_path, status, expired):
    folder, first = installs(tmp_path)
    record = upgrade.empty()
    record.update(current=OLD, pending=NEW, pending_starts="0")
    upgrade.write(folder, record)
    if expired:
        current, restart = launcher_probe(folder, first, status)
        assert current == str(folder / NEW / "install")
        assert restart
        record = upgrade.read(folder)
        record.update(pending_since=str(int(time.time()) - 601))
        upgrade.write(folder, record)
    else:
        for count in range(1, 4):
            current, restart = launcher_probe(folder, first, status)
            assert current == str(folder / NEW / "install")
            assert upgrade.read(folder)["pending_starts"] == str(count)
            assert restart
    current, _ = launcher_probe(folder, first, 0)
    assert current == str(folder / OLD / "install")
    result = upgrade.read(folder)
    assert result["pending"] == "" and result["refused"] == NEW


def test_watchdog_uses_its_wall_clock_grace_after_modelled_suspend(tmp_path):
    cfg, client = configure_watchdog(tmp_path)
    timer = unit("watchdog.timer")["Timer"]
    interval = int(timer["OnUnitActiveSec"])
    assert timer["WakeSystem"] == timer["Persistent"] == "false"
    beat(cfg, 100)
    assert service.watchdog(cfg, client, clock=lambda: 120)["status"] == "healthy"
    resume = 1000
    for at in (resume, resume + interval, resume + 2 * interval):
        assert service.watchdog(cfg, client, clock=lambda: at)["status"] == "waiting_after_wake"
        assert client.posts == 0
    assert service.watchdog(cfg, client, clock=lambda: resume + 3 * interval)["status"] == "alerted"
    assert client.posts == 1
