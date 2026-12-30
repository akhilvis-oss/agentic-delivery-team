"""Render, verify and optionally start the lifecycle's user units."""

import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import math
import os
from pathlib import Path
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if sys.platform in {"darwin", "linux"}:
    import fcntl

    from lifecycle import core, doctor, service, setup

EXPORT = Path(__file__).resolve().parents[1]
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
PREFIX = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
VERIFY_FAILED = "Rendered units failed verification. Nothing installed."
START_FAILED = "The service did not start. Units stay installed; see the logs."
STOP_FAILED = "The old service did not stop. Nothing reinstalled."
NO_MANAGER = "No systemd user manager."
TLS = """
import http.client
import ssl
import sys

try:
    context = ssl.create_default_context()
    connection = http.client.HTTPSConnection("api.github.com", timeout=55, context=context)
    try:
        connection.request("GET", "/")
        connection.getresponse()
    finally:
        connection.close()
except ssl.SSLCertVerificationError:
    sys.exit(3)
except Exception:
    sys.exit(1)
"""


class Refused(Exception):
    """Fixed diagnostics for the owner."""


class ProbeUnavailable(Refused):
    """A manager probe could not establish whether a unit is loaded."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid units arguments. Run units.py --help.\n")


def safe_text(value, message):
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise Refused(message) from None
    if re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        raise Refused(message)
    return value


def captured_path(value):
    message = "PATH must contain usable absolute directories and no control or non-UTF-8 characters."
    paths = [safe_text(item, message) for item in value.split(":")]
    selected = dict.fromkeys(item for item in paths if Path(item).is_absolute() and Path(item).is_dir())
    if not selected:
        raise Refused(message)
    return ":".join(selected)


def quote_unit(value):
    return value.replace("\\", "\\\\").replace('"', r'\"').replace("%", "%%")


def working_directory(value):
    return value.replace("%", "%%") + ("/" if value[-1].isspace() or value.endswith("\\") else "")


def unit_prefix(explicit, cfg):
    default = "agentic-delivery-" + re.sub(r"[^a-z0-9]", "-", cfg["repository"].split("/")[1].lower())
    name = default if explicit is None else explicit
    if not PREFIX.fullmatch(name):
        raise Refused("Use --prefix with 1 to 63 lowercase letters, digits or hyphens, beginning with a letter or digit.")
    return name


def tool_environment():
    env = {key: os.environ[key] for key in ("HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR",
                                            "DBUS_SESSION_BUS_ADDRESS") if key in os.environ}
    env["PATH"] = SYSTEM_PATH
    return env


def command(argv, *, env=None, timeout=60):
    try:
        return subprocess.run(argv, cwd="/", env=tool_environment() if env is None else env,
                              timeout=timeout, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode
    except (OSError, subprocess.SubprocessError):
        return None


def probe_tls(python, home):
    code = command([python, "-I", "-c", TLS], env={"HOME": str(home), "PATH": SYSTEM_PATH}, timeout=60)
    if code == 3:
        raise Refused("This Python cannot verify GitHub's certificate. Re-run with the Python the service "
                      "should use; see INSTALL.md#python-certificates. No changes.")
    if code != 0:
        raise Refused("GitHub is unreachable from this Python. No changes.")


@dataclass(frozen=True)
class Manager:
    mac: bool
    prefix: str
    home: Path
    destination: Path

    @property
    def serve(self):
        return f"org.{self.prefix}.plist" if self.mac else f"{self.prefix}.service"

    @property
    def watchdog(self):
        return f"org.{self.prefix}-watchdog.plist" if self.mac else f"{self.prefix}-watchdog.timer"

    @property
    def watchdog_service(self):
        return f"{self.prefix}-watchdog.service"

    def job(self, name):
        return f"gui/{os.getuid()}/{Path(name).stem}"

    def available(self):
        return self.mac or command(["systemctl", "--user", "show-environment"]) == 0

    def loaded(self, name, *, timeout=10):
        if self.mac:
            code = command(["launchctl", "print", self.job(name)], timeout=timeout)
        else:
            if name == self.watchdog_service:
                name = self.watchdog
            code = command(["systemctl", "--user", "is-active", name], timeout=timeout)
        if code is None:
            raise ProbeUnavailable("The user unit manager could not confirm unit status.")
        return code == 0

    def start(self, name):
        try:
            if self.loaded(name):
                return True
        except ProbeUnavailable:
            return False
        print(f"Starting {name}.")
        if self.mac:
            return command(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(self.destination / name)]) == 0
        return command(["systemctl", "--user", "enable", "--now", name]) == 0

    def stop(self, name, installed, *, before_stop=None):
        if (self.mac or installed is None) and not self.loaded(name):
            return
        print(f"Stopping {name}.")
        if before_stop is not None:
            before_stop()
        if self.mac:
            deadline = time.monotonic() + 10
            if command(["launchctl", "bootout", self.job(name)], timeout=10) == 0:
                while (remaining := deadline - time.monotonic()) > 0:
                    try:
                        if not self.loaded(name, timeout=remaining):
                            return
                    except ProbeUnavailable:
                        break
                    time.sleep(min(0.25, remaining))
        else:
            action = ["disable", "--now"] if name == self.watchdog else ["stop"]
            if command(["systemctl", "--user", *action, name]) == 0:
                return
        raise Refused(STOP_FAILED)


def render(manager, kit, config, python, path):
    result = {}
    for name, template in ((manager.serve, "serve"), (manager.watchdog, "watchdog")):
        if manager.mac:
            unit = plistlib.loads((kit / "templates" / f"lifecycle-{template}.plist.example").read_bytes())
            log = config.parent / "logs" / name.removeprefix("org.").removesuffix(".plist")
            unit.update(Label=Path(name).stem, WorkingDirectory=str(kit), EnvironmentVariables={"PATH": path},
                        ProgramArguments=[python, "-m", "lifecycle.service", "--config", str(config), template],
                        StandardOutPath=f"{log}.out.log", StandardErrorPath=f"{log}.err.log")
            result[name] = plistlib.dumps(unit)
        else:
            service_name = name if template == "serve" else manager.watchdog_service
            unit = (kit / "templates" / f"lifecycle-{template}.service.example").read_text(encoding="utf-8")
            values = {
                "__ABSOLUTE_PYTHON__": quote_unit(python).replace("$", "$$"),
                "__PRIVATE_CONFIG__": quote_unit(str(config)).replace("$", "$$"),
                "__KIT_DIRECTORY__": working_directory(str(kit)),
            }
            unit = re.sub(r"__[A-Z_]+__", lambda match: values[match[0]], unit)
            unit = re.sub(r"(?m)^ExecStart=", lambda _: f'Environment="PATH={quote_unit(path)}"\nExecStart=', unit)
            result[service_name] = unit.encode("utf-8")
    if not manager.mac:
        timer = (kit / "templates/lifecycle-watchdog.timer.example").read_bytes()
        result[manager.watchdog] = timer.replace(b"__UNIT_PREFIX__", manager.prefix.encode("ascii"))
    return result


def read_unit(path):
    try:
        with setup.directory(path.parent) as directory:
            return read_unit_at(directory, path.name)
    except FileNotFoundError:
        return None


def read_unit_at(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise Refused("Unit files must be regular files. No changes.")
        return source.read()


def publish(path, content, expected, *, rendered=False):
    if content == expected:
        if rendered:
            with setup.directory(path.parent) as directory:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as source:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or source.read() != expected:
                        raise Refused("A unit changed during setup. Review the unit and re-run.")
                    if stat.S_IMODE(info.st_mode) != 0o600:
                        os.fchmod(fd, 0o600)
        return
    with setup.directory(path.parent) as directory:
        temporary = ".units-" + secrets.token_hex(16)
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            if read_unit_at(directory, path.name) != expected:
                raise Refused("A unit changed during setup. Review the unit and re-run.")
            if expected is None:
                os.link(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            else:
                os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def make_directories(path):
    missing = setup.missing_private_directories(path)
    if not missing:
        return
    old = os.umask(0o077)
    try:
        for parent in missing:
            parent.mkdir(mode=0o700)
            with setup.directory(parent) as fd:
                os.fchmod(fd, 0o700)
    finally:
        os.umask(old)


def private_folder(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != os.geteuid()):
        raise Refused("Use an owner-only units or logs directory with mode 0700. No changes.")


def verify(manager, paths):
    print("Verifying rendered units.")
    if manager.mac:
        return all(command(["plutil", "-lint", str(path)]) == 0 for path in paths)
    env = tool_environment()
    runtime = env.get("XDG_RUNTIME_DIR")
    context = nullcontext(runtime) if runtime else tempfile.TemporaryDirectory(prefix="adt-units-")
    with context as directory:
        env["XDG_RUNTIME_DIR"] = directory
        return command(["systemd-analyze", "--user", "verify", *map(str, paths)], env=env) == 0


def show_plan(manager, available, content, installed, rendered, alerts):
    for name, expected in content.items():
        if installed[name] is None:
            status = "rendered" if rendered[name] == expected else "missing"
        elif installed[name] != expected:
            status = "installed and different"
        else:
            status = "loaded" if available and manager.loaded(name) else "installed"
        print(f"{name} {status}")
    print("Alerts are on." if alerts else "Alerts are off.")
    if not available:
        print(NO_MANAGER)


def running_build(cfg):
    return any(job["status"].startswith("running_") for job in service.jobs(cfg))


def check_install(manager, available, cfg, replace, differs):
    if differs and not replace:
        raise Refused("Installed units differ. Use --replace. Nothing installed.")
    if service.serving(Path(cfg["state_dir"])):
        if not available or not manager.loaded(manager.serve):
            raise Refused("A lifecycle service is already running for this state. Stop it first. No changes.")
        if replace and differs and running_build(cfg):
            raise Refused("A lifecycle build is running. Wait for it to finish. No changes.")


def wait_for_poll(manager, cfg, started):
    root = Path(cfg["state_dir"])
    deadline = time.monotonic() + cfg["poll_seconds"] + 60
    while (remaining := deadline - time.monotonic()) > 0:
        if not manager.loaded(manager.serve, timeout=min(10, remaining)):
            return 1
        serving = service.serving(root)
        last = service.heartbeat(cfg) if serving else None
        if type(last) in (int, float) and math.isfinite(last) and last > started:
            return 0
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    return 75 if service.serving(root) else 1


def offline_doctor(config, path):
    previous = os.environ.get("PATH")
    os.environ["PATH"] = path
    try:
        doctor.main(["--config", str(config), "--offline"])
    finally:
        if previous is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = previous


def handover(manager, alerts):
    serve, watchdog = manager.serve, manager.watchdog
    if manager.mac:
        for name in (watchdog, serve):
            print(f'launchctl bootout "gui/$(id -u)/{Path(name).stem}"')
        print(f'rm -- "$HOME/Library/LaunchAgents/{watchdog}" "$HOME/Library/LaunchAgents/{serve}"')
        print("Logs are in the logs folder beside your private config.")
        for suffix in ("", "-watchdog"):
            print(f"{manager.prefix}{suffix}.out.log and {manager.prefix}{suffix}.err.log")
        print("The watchdog log grows by about a line a minute.")
    else:
        print(f"systemctl --user disable --now {watchdog}")
        print(f"systemctl --user disable --now {serve}")
        unit_dir = '"${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/'
        print("rm -- " + " ".join(unit_dir + name + '"' for name in (watchdog, manager.watchdog_service, serve)))
        print("systemctl --user daemon-reload")
        print(f"journalctl --user -u {serve} -u {manager.watchdog_service}")
        print('Optional: loginctl enable-linger "$(id -un)"')
    print('"$PYTHON" -I -B "$EXPORT/lifecycle/doctor.py" --config "$PRIVATE_CONFIG"')
    print("Builds use the service's PATH, set from this Terminal. Re-run from the same Terminal.")
    if not alerts:
        print("Alerts are off. See docs/v04-lifecycle-digest.md#service-status-and-independent-outage-alerts.")


def install(manager, content, installed, cfg, config, path, replace, alerts):
    destination = manager.destination
    if replace:
        check_install(manager, True, cfg, True, True)
        manager.stop(manager.watchdog, installed[manager.watchdog])

        def check_new_build():
            if service.serving(Path(cfg["state_dir"])) and running_build(cfg):
                message = "A lifecycle build started after the watchdog stopped. The watchdog is stopped. Re-run --replace after the build finishes."
                if installed[manager.watchdog] is not None:
                    start = (f'launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/{manager.watchdog}"'
                             if manager.mac else f"systemctl --user enable --now {manager.watchdog}")
                    message = message[:-1] + ", or start the watchdog now:\n" + start
                raise Refused(message)

        manager.stop(manager.serve, installed[manager.serve], before_stop=check_new_build)
        if manager.mac and installed[manager.watchdog] is not None:
            print(f"Removing {manager.watchdog}.")
            with setup.directory(destination) as directory:
                if read_unit_at(directory, manager.watchdog) != installed[manager.watchdog]:
                    raise Refused("A unit changed during setup. Review the unit and re-run.")
                os.unlink(manager.watchdog, dir_fd=directory)
            installed[manager.watchdog] = None

    make_directories(destination)
    if manager.mac:
        make_directories(config.parent / "logs")
    for name, data in content.items():
        if (not manager.mac or name == manager.serve) and installed[name] != data:
            print(f"Installing {name}.")
            publish(destination / name, data, installed[name])
    try:
        if not manager.mac:
            print("Reloading the systemd user manager.")
            if command(["systemctl", "--user", "daemon-reload"]) != 0:
                raise Refused(START_FAILED)
        started = time.time()
        if not manager.start(manager.serve):
            raise Refused(START_FAILED)
        print("Waiting for the first completed poll.")
        try:
            result = wait_for_poll(manager, cfg, started)
        except ProbeUnavailable:
            result = 1
        if result == 0:
            if manager.mac and installed[manager.watchdog] != content[manager.watchdog]:
                print(f"Installing {manager.watchdog}.")
                publish(destination / manager.watchdog, content[manager.watchdog], installed[manager.watchdog])
            if not manager.start(manager.watchdog):
                raise Refused(START_FAILED)
        offline_doctor(config, path)
        if result == 75:
            print("Service started; its first poll has not finished (a build may be running). Run the online Doctor later.")
            if manager.mac:
                print(f'"$PYTHON" -I -B "$EXPORT/lifecycle/units.py" --config "$PRIVATE_CONFIG"'
                      f' --prefix {manager.prefix} --install')
            else:
                print(f"systemctl --user enable --now {manager.watchdog}")
            return 75
        if result or not doctor.service_health(cfg)[0]:
            raise Refused(START_FAILED)
        return 0
    finally:
        handover(manager, alerts)


@contextmanager
def lock_private_commands(config, *, plan):
    if plan:
        yield
        return
    with setup.directory(config.parent) as directory:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("Another setup or units command is running. No changes.") from None
        yield


def run(args):
    if sys.platform not in {"darwin", "linux"} or os.geteuid() == 0:
        raise Refused("Run units as the unprivileged service user on macOS or Linux. No changes.")
    python = sys.executable
    if not python or not Path(python).is_absolute():
        raise Refused("Run units with an absolute Python path. No changes.")
    config = args.config.expanduser().resolve()
    cfg = core.load_config(config)
    if "upgrade" in cfg:
        raise Refused("Install the upgrade variant manually. No changes.")
    service.validate_local(cfg)
    kit = EXPORT.resolve()
    for key in ("repository_root", "worktree_root"):
        root = Path(cfg[key]).resolve()
        if kit.is_relative_to(root) or (root.exists() and any(parent.samefile(root) for parent in (kit, *kit.parents))):
            raise Refused("Use the fixed export outside the source checkout and managed worktrees. No changes.")
    for value in (python, str(kit), str(config)):
        safe_text(value, "Unit paths must contain no control or non-UTF-8 characters. No changes.")
    path = captured_path(os.environ.get("PATH", ""))
    home = Path.home().resolve()
    mac = sys.platform == "darwin"
    if mac:
        destination = home / "Library/LaunchAgents"
    else:
        xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        if not xdg.is_absolute():
            raise Refused("Use an absolute user unit directory. No changes.")
        destination = xdg.resolve() / "systemd/user"
    safe_text(str(destination), "Unit paths must contain no control or non-UTF-8 characters. No changes.")
    manager = Manager(mac, unit_prefix(args.prefix, cfg), home, destination)
    with lock_private_commands(config, plan=args.plan):
        return prepare(args, manager, cfg, kit, config, python, path)


def prepare(args, manager, cfg, kit, config, python, path):
    content = render(manager, kit, config, python, path)
    root = config.parent / "units"
    rendered = {name: read_unit(root / name) for name in content}
    installed, available = {}, False
    if args.plan or args.install:
        installed = {name: read_unit(manager.destination / name) for name in content}
        available = manager.available()
    alerts = "heartbeat_alert_seconds" in cfg
    if args.plan:
        show_plan(manager, available, content, installed, rendered, alerts)
        return 0
    differs = any(data is not None and data != content[name] for name, data in installed.items())
    if args.install:
        check_install(manager, available, cfg, args.replace, differs)
        if available:
            setup.missing_private_directories(manager.destination)
            if manager.mac:
                private_folder(config.parent / "logs")
                setup.missing_private_directories(config.parent / "logs")
    private_folder(root)
    setup.missing_private_directories(root)
    probe_tls(python, manager.home)
    if args.install:
        check_install(manager, available, cfg, args.replace, differs)
    make_directories(root)
    for name, data in content.items():
        publish(root / name, data, rendered[name], rendered=True)
    if not verify(manager, [root / name for name in content]):
        raise Refused(VERIFY_FAILED)
    if not args.install:
        print("Rendered units verified.")
        return 0
    if not available:
        raise Refused(f"{NO_MANAGER} Rendered units are in place; see INSTALL.md#linux-user-units. Nothing installed.")
    return install(manager, content, installed, cfg, config, path, args.replace and differs, alerts)


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, default=Path("~/.config/agentic-delivery/lifecycle.json"))
    parser.add_argument("--prefix")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--install", action="store_true")
    parser.add_argument("--replace", action="store_true")
    args = parser.parse_args(argv)
    if args.replace and not args.install:
        parser.error("--replace requires --install")
    try:
        return run(args)
    except Refused as error:
        print(error, file=sys.stderr)
    except setup.Refused as error:
        print(error, file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print("Units setup could not complete. Check the private config and installed units.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
