"""Read-only diagnostics for an installed lifecycle's private setup."""

import argparse
from collections import Counter
import math
from pathlib import Path
import re
import signal
import ssl
import sys
import time
import urllib.error

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from digest import standup
from lifecycle import app_tokens, core, service, smoke_watch, upgrade
from runner import pool


ROLES = ("product", "runner")
INSTALL = "INSTALL.md#3-turn-on-the-owners-selected-features"
APP_SETUP = "INSTALL.md#github-apps-and-service"
APP_PERMISSIONS = "INSTALL.md#app-permissions"
BUILD_USER = "INSTALL.md#separate-build-user-runner-pool-lifecycle-and-smoke-only"
POLLING = "docs/agentic-delivery-troubleshooting.md#is-the-service-still-polling"
DOCTOR = "INSTALL.md#check-the-private-setup"


class Deadline(BaseException):
    """Escape the transport and subprocess wrappers' exception handlers."""


class UsageParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid Doctor arguments. Run doctor --help.\n")


class Report:
    def __init__(self):
        self.rows = {}

    def passed(self, name):
        return name in self.rows and self.rows[name][0] == "PASS"

    def skip(self, name, reason):
        self.rows[name] = ("SKIP", reason, False)

    def fail(self, name, reason, fix, transient=False):
        self.rows[name] = ("FAIL", f"{reason}. See {fix}.", transient)

    def check(self, name, action, *, success, failure, fix, transient=None):
        try:
            value = action()
        except Exception as error:
            self.fail(name, failure, fix, bool(transient and transient(error)))
            return None
        self.rows[name] = ("PASS", success, False)
        return value

    def finish(self):
        counts = Counter()
        failures = []
        for name, (status, reason, transient) in self.rows.items():
            print(f"{name} {status} {reason}")
            counts[status] += 1
            if status == "FAIL":
                failures.append(transient)
        print(f"{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped")
        return (75 if all(failures) else 1) if failures else 0


def load_lifecycle(path):
    cfg = core.load_config(path)
    cfg["config_path"] = str(path.resolve())
    core.validate_state(cfg)
    service.validate_local(cfg)
    auth = cfg.get("app_auth", {})
    if not isinstance(auth, dict) or set(auth) - set(ROLES):
        raise ValueError("Invalid App authentication roles")
    return cfg


def load_runner(cfg, primary):
    data = service.delivery_template(cfg, {"primary": primary})
    state_root = Path(cfg["state_dir"]).resolve()
    state = state_root / "doctor" / "runner-state"
    if state.resolve() != state:
        raise ValueError("Doctor runner state points outside its designated location")
    data.update(
        worktree=cfg["repository_root"],
        branch="doctor-check",
        state_dir=str(state),
        lifecycle_config=cfg["config_path"],
    )
    field = "primary_runner_config" if primary else "runner_config"
    return service.runner_module().load_config(cfg[field], data=data)


def check_configs(report, path, pool_path):
    cfg = report.check("config/lifecycle", lambda: load_lifecycle(path),
                       success="Lifecycle config and state binding valid",
                       failure="Lifecycle config or state binding invalid", fix=APP_SETUP)
    runners = []
    for primary, name in ((False, "config/runner"), (True, "config/primary-runner")):
        if cfg is None:
            report.skip(name, "Lifecycle config unavailable")
        else:
            runner = report.check(name, lambda: load_runner(cfg, primary),
                                  success="Runner config valid", failure="Runner config invalid", fix=INSTALL)
            runners.append(runner)
    if cfg is not None and "digest_config" in cfg:
        report.check("config/digest", lambda: standup.load_config(cfg["digest_config"]),
                     success="Digest config valid", failure="Digest config invalid", fix=INSTALL)
    if pool_path is not None:
        report.check("config/pool", lambda: pool.load_config(pool_path),
                     success="Pool config valid", failure="Pool config invalid", fix=INSTALL)
    return cfg, runners


def read_key(cfg, role):
    settings = cfg["app_auth"][role]
    app_tokens.validate(settings, role)
    if "key_file" in settings:
        app_tokens.file_pem(settings)
    else:
        app_tokens.keychain_pem(settings)


def mint_transient(error):
    # Match the upgrade check's classification; the original error stays private.
    if isinstance(error, app_tokens.AuthenticationError):
        message = str(error)
        return bool("transport" in message or "TLS" in message
                    or re.search(r"HTTP (?:5[0-9]{2}|429)\b", message))
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 429 or 500 <= error.code < 600
    return isinstance(error, (TimeoutError, urllib.error.URLError, ssl.SSLError))


def check_apps(report, cfg, runner, offline):
    roles = [role for role in ROLES if role in cfg.get("app_auth", {})]
    for role in roles:
        report.check(f"app/{role}/settings", lambda: read_key(cfg, role),
                     success="App settings and key readable", failure="App settings or key unavailable", fix=APP_SETUP)

    delivery = service.runner_module().integration_api().options(runner) if runner is not None else None
    own_smoke = "upgrade" in cfg and "framework_repository" not in cfg["upgrade"]
    for role in roles:
        modes = [("default", {})]
        if role == "runner":
            modes.append(("fetch", {"fetch_enabled": True, "integration_enabled": delivery is not None}))
            if own_smoke or (delivery and delivery.get("smoke_reporting")):
                modes.append(("status_only", {"status_only": True}))
        for mode, options in modes:
            name = f"app/{role}/{mode}"
            if offline:
                report.skip(name, "Offline mode")
            elif not report.passed(f"app/{role}/settings"):
                report.skip(name, "App settings unavailable")
            elif mode == "fetch" and runner is None:
                report.skip(name, "Runner config unavailable")
            else:
                report.check(name, lambda: app_tokens.get(cfg, role, **options),
                             success="Installation scope verified", failure="Installation token unavailable",
                             fix=APP_PERMISSIONS, transient=mint_transient)

    for role in roles:
        name = f"app/{role}/identity"
        if offline:
            report.skip(name, "Offline mode")
        elif not report.passed(f"app/{role}/default"):
            report.skip(name, "Default installation token unavailable")
        else:
            report.check(name, lambda: core.app_client(cfg, role, comments_only=True).ensure_actor(),
                         success="Automation identity verified", failure="Automation identity verification failed",
                         fix=APP_SETUP)


def check_agents(runners):
    runner = service.runner_module()
    failed = False
    for config in runners:
        try:
            runner.verification_commands(config)
            runner.check_cli(config)
        except Exception:
            failed = True
    if failed:
        raise ValueError("Agent CLI or verification command check failed")


def service_health(cfg):
    if not service.serving(Path(cfg["state_dir"])):
        return False, "Service is stopped"
    if "heartbeat_alert_seconds" not in cfg:
        return True, "Service is serving"
    last = service.heartbeat(cfg)
    if (type(last) not in (int, float) or not math.isfinite(last)
            or time.time() - last > cfg["heartbeat_alert_seconds"]):
        return False, "Service heartbeat is missing or stale"
    return True, "Service is serving and heartbeat is fresh"


def check_local(report, cfg, runners):
    if not runners or any(runner is None for runner in runners):
        report.skip("agent/cli", "Runner config unavailable")
        report.skip("build-user", "Runner config unavailable")
    else:
        report.check("agent/cli", lambda: check_agents(runners),
                     success="Agent version and verification executables confirmed",
                     failure="Agent version or verification executable unavailable", fix=INSTALL)
        report.check("build-user", lambda: service.validate_build_users(cfg),
                     success="Both build-user probes passed", failure="Build-user preflight failed",
                     fix=BUILD_USER)
    if cfg is None:
        report.skip("service", "Lifecycle config unavailable")
        return
    try:
        healthy, reason = service_health(cfg)
    except Exception:
        healthy, reason = False, "Service lock or heartbeat unavailable"
    if "heartbeat_alert_seconds" not in cfg:
        reason += ", no alert threshold set"
    if healthy:
        report.rows["service"] = ("PASS", reason, False)
    else:
        report.fail("service", reason, POLLING)


def smoke_transient(error):
    return (isinstance(error, core.Unavailable)
            and str(error) in {"GitHub transport unavailable", "Public GitHub read unavailable"})


def read_smoke(cfg):
    settings = cfg["upgrade"]
    record = upgrade.read(Path(settings["versions_dir"]).resolve())
    commit = record["current"] or settings["initial_commit"]
    if "framework_repository" in settings:
        client = core.PublicGitHub(settings["framework_repository"])
    else:
        client = core.app_client(cfg, status_only=True)
    status = smoke_watch.smoke_status(client, commit, settings["smoke_agent"],
                                      settings.get("framework_runner", cfg["actors"]["runner"]))
    if not status or status.get("state") != "success":
        raise ValueError("Smoke status missing or unsuccessful")


def check_smoke(report, cfg, offline):
    name = "smoke/last"
    if cfg is None:
        report.skip(name, "Lifecycle config unavailable")
    elif "upgrade" not in cfg:
        report.skip(name, "No upgrade settings")
    elif offline:
        report.skip(name, "Offline mode")
    elif "framework_repository" not in cfg["upgrade"] and not report.passed("app/runner/status_only"):
        report.skip(name, "Runner status token unavailable")
    else:
        report.check(name, lambda: read_smoke(cfg),
                     success="Installed commit has a passing smoke status",
                     failure="Passing smoke status unavailable for the installed commit",
                     fix=APP_PERMISSIONS, transient=smoke_transient)


def main(argv=None):
    parser = UsageParser(prog="doctor", description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--pool-config", type=Path)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args(argv)
    report = Report()

    def timed_out(signum, frame):
        raise Deadline()

    previous = signal.signal(signal.SIGALRM, timed_out)
    timed_out_early = False
    try:
        signal.alarm(110)
        cfg, runners = check_configs(report, args.config, args.pool_config)
        if cfg is not None:
            check_apps(report, cfg, runners[0], args.offline)
        check_local(report, cfg, runners)
        check_smoke(report, cfg, args.offline)
    except Deadline:
        report.fail("deadline", "Doctor reached its 110-second deadline", DOCTOR, transient=True)
        timed_out_early = True
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    code = report.finish()
    return 75 if timed_out_early else code


if __name__ == "__main__":
    sys.exit(main())
