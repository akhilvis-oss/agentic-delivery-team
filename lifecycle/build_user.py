"""Owner-run setup for the separate, unprivileged required-test user."""

import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import errno
import fcntl
import grp
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import subprocess
import sys
import uuid


NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
DENIED_GROUPS = {"admin", "wheel", "sudo", "docker", "staff"}
HOME = "/var/empty"
SHELL = "/usr/bin/false"
VISUDO = "/usr/sbin/visudo"
DSCL = ("/usr/bin/dscl", ".")
SUDOERS_DIR = Path("/etc/sudoers.d")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
USER_FIX = "Unexpected build user. Remove the user or choose another --build-user."
GROUP_FIX = "Build-user group exists without the user. Remove the group or choose another --build-user."
PARENT_FIX = "Scratch parents must be root-owned directories, searchable by others and writable only by root."


class Refused(Exception):
    """A fixed setup diagnostic with no subprocess or filesystem details."""


def optional(lookup, value):
    try:
        return lookup(value)
    except (KeyError, FileNotFoundError):
        return None


class System:
    def __init__(self, root=Path("/"), platform=sys.platform):
        self.root = root.resolve()
        self.mac = platform == "darwin"
        self.supported = self.mac or platform == "linux"

    def path(self, logical):
        return self.root.joinpath(*Path(logical).parts[1:])

    def logical(self, physical):
        return Path("/") / physical.relative_to(self.root)

    user = staticmethod(pwd.getpwnam)
    group = staticmethod(grp.getgrnam)
    groups = staticmethod(os.getgrouplist)
    euid = staticmethod(os.geteuid)
    inspect = staticmethod(Path.lstat)
    identifying_stat = staticmethod(Path.stat)
    fstat = staticmethod(os.fstat)
    owner = staticmethod(os.fchown)

    @staticmethod
    def run(argv):
        result = subprocess.run(argv, cwd="/", env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise Refused("A system command failed. Check the setup before retrying.")
        return result.stdout


def ds_records(system, table, attr):
    lines = system.run((*DSCL, "-list", table, attr)).splitlines()
    return [line.split() for line in lines if line.strip()]


def user_commands(system, name):
    if not system.mac:
        return [("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
                 "--home-dir", HOME, "--shell", SHELL, name)]
    used = {int(row[1]) for table, attr in (("/Users", "UniqueID"), ("/Groups", "PrimaryGroupID"))
            for row in ds_records(system, table, attr)}
    identifier = next((str(number) for number in range(400, 500) if number not in used), None)
    if identifier is None:
        raise Refused("No unused macOS UID and GID in 400–499. Free an ID before retrying.")
    user, group = "/Users/" + name, "/Groups/" + name
    return [(*DSCL, "-create", path, *values) for path, values in (
        (group, ()), (group, ("PrimaryGroupID", identifier)),
        (user, ()), (user, ("Password", "*")), (user, ("UniqueID", identifier)),
        (user, ("PrimaryGroupID", identifier)), (user, ("UserShell", SHELL)),
        (user, ("NFSHomeDirectory", HOME)), (user, ("IsHidden", "1")),
    )]


def mac_member(system, name, group):
    answer = system.run(("/usr/bin/dsmemberutil", "checkmembership", "-U", name, "-G", group)).strip()
    if answer == "user is a member of the group":
        return True
    if answer == "user is not a member of the group":
        return False
    raise Refused("Cannot confirm the build user's privileged group memberships. Check Directory Services.")


def check_user(system, key, name):
    user = optional(system.user, name)
    group = optional(system.group, name)
    if user is None:
        if group is not None:
            raise Refused(GROUP_FIX)
        return None
    if (not 0 < user.pw_uid < (500 if system.mac else 1000) or user.pw_uid == key.pw_uid
            or group is None or group.gr_gid != user.pw_gid or user.pw_gid <= 0
            or user.pw_shell != SHELL or user.pw_dir != HOME):
        raise Refused(USER_FIX)
    banned = {n: g.gr_gid for n in DENIED_GROUPS if (g := optional(system.group, n)) is not None}
    if system.mac:
        # Staff may be implicit. Privileged groups are unsafe even through nesting.
        rows = ds_records(system, "/Groups", "GroupMembership")
        forbidden = (user.pw_gid in banned.values()
                     or any(row[0] in DENIED_GROUPS and name in row[1:] for row in rows)
                     or any(mac_member(system, name, n) for n in sorted(banned.keys() - {"staff"})))
    else:
        forbidden = bool(set(banned.values()).intersection(system.groups(name, user.pw_gid)))
    if forbidden:
        raise Refused(USER_FIX)
    return user


def parent_chain(system, path):
    return [path, *(parent for parent in path.parents
                    if parent == system.root or system.root in parent.parents)]


def resolve_scratch(system, value, key):
    given = Path(value)
    if not given.is_absolute() or not Path(key.pw_dir).is_absolute() or any(c in value for c in "<\0"):
        raise Refused("Scratch path and key-user home must be absolute. Fill in all scratch placeholders.")
    path = system.path(given)
    for index, part in enumerate(parent_chain(system, path)):
        info = optional(system.inspect, part)
        if info and stat.S_ISLNK(info.st_mode) and (index == 0 or info.st_uid != 0):
            raise Refused("Scratch symlinks are forbidden at the leaf and must be root-owned in parents.")
    resolved = path.resolve()
    logical = system.logical(resolved)
    if "<" in str(logical):
        raise Refused("Scratch path resolves to an unfilled placeholder. Choose another --scratch.")
    denied = [Path(p) for p in ("/tmp", "/var/tmp", "/private/tmp", "/home", "/Users", key.pw_dir)]
    if not system.mac and "microsoft" in system.path("/proc/sys/kernel/osrelease").read_text().lower():
        denied.append(Path("/mnt"))
    denied += [system.logical(system.path(p).resolve()) for p in denied]
    # On case-insensitive filesystems, resolved spellings need not match.
    forbidden = {(info.st_dev, info.st_ino) for p in denied
                 if (info := optional(system.identifying_stat, system.path(p))) is not None}
    if (any(p.is_relative_to(parent) for p in (given, logical) for parent in denied)
            or any((info.st_dev, info.st_ino) in forbidden for p in parent_chain(system, resolved)
                   if (info := optional(system.identifying_stat, p)) is not None)):
        raise Refused("Scratch is under a temporary directory, a user home or a WSL mount. Choose another --scratch.")
    return resolved


def check_scratch(system, path, user):
    missing = []
    for parent in reversed(parent_chain(system, path.parent)):
        info = optional(system.inspect, parent)
        if info is None:
            missing.append(parent)
        elif (info.st_uid != 0 or not stat.S_ISDIR(info.st_mode)
              or info.st_mode & 0o022 or not info.st_mode & 0o001):
            raise Refused(PARENT_FIX)
    info = optional(system.inspect, path)
    if info and (not stat.S_ISDIR(info.st_mode) or user is None or info.st_uid != user.pw_uid):
        raise Refused("Unexpected scratch folder. Choose another --scratch or correct its ownership.")
    return info, missing


def check_rule(system, rule, group, content):
    info = optional(system.inspect, rule)
    if info is None:
        return False
    error = f"Unexpected sudoers file {rule.name}. Correct or remove it before retrying."
    if not stat.S_ISREG(info.st_mode):
        raise Refused(error)
    fd = os.open(rule, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = system.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != group
                or stat.S_IMODE(info.st_mode) != 0o440 or handle.read(len(content) + 1) != content):
            raise Refused(error)
    return True


def check_include(system):
    targets = r"/(?:private/)?etc/sudoers\.d" if system.mac else r"/etc/sudoers\.d"
    directive = rf'^[ \t]*[#@]?includedir[ \t]+(?:{targets}/?|"{targets}/?")[ \t]*(?:#.*)?$'
    if not re.search(directive, system.path("/etc/sudoers").read_text(), re.MULTILINE):
        raise Refused("Enable the sudoers.d include directory with visudo before retrying.")
    try:
        system.run((VISUDO, "-c"))
    except (Refused, OSError, subprocess.SubprocessError):
        raise Refused("The existing sudoers configuration fails visudo -c. Fix it before retrying.") from None


@contextmanager
def sudoers_lock(system):
    directory = system.path(SUDOERS_DIR).resolve()
    system.logical(directory)  # Must stay inside the configured system root.
    for parent in parent_chain(system, directory):
        info = system.inspect(parent)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise Refused("The sudoers include directory and its parents must be controlled by root.")
    fd = os.open(directory, DIR_FLAGS)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Plan:
    user: object
    commands: list
    scratch: Path
    scratch_info: object
    parents: list
    rule: Path
    rule_exists: bool
    root_group: int
    content: bytes


def plan_setup(system, key, name, scratch, directory):
    user = check_user(system, key, name)
    commands = [] if user else user_commands(system, name)
    scratch = resolve_scratch(system, scratch, key)
    info, parents = check_scratch(system, scratch, user)
    group = system.group("wheel" if system.mac else "root").gr_gid
    rule = directory / ("agentic-build-" + name)
    content = f"{key.pw_name} ALL=({name}) NOPASSWD: /usr/bin/env\n".encode("ascii")
    exists = check_rule(system, rule, group, content)
    check_include(system)
    return Plan(user, commands, scratch, info, parents, rule, exists, group, content)


def publish_rule(source, target):
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(target)
    if sys.platform == "darwin":
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        result = None
    if result == 0:
        return
    error = ctypes.get_errno() if result is not None else errno.ENOSYS
    if error not in {errno.ENOSYS, errno.ENOTSUP, errno.EINVAL}:
        raise OSError(error, os.strerror(error))
    # Some Linux filesystems or libcs lack exclusive rename. A same-directory
    # hard link also publishes atomically without replacing the destination.
    # The caller removes the dot-named temporary file in either case.
    os.link(source, target, follow_symlinks=False)


def install_rule(system, plan):
    temporary = plan.rule.with_name(f".{plan.rule.name}.{uuid.uuid4().hex}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            system.owner(fd, 0, plan.root_group)
            os.fchmod(fd, 0o440)
            handle.write(plan.content)
            handle.flush()
            os.fsync(fd)
            staged = os.fstat(fd)
        system.run((VISUDO, "-cf", str(temporary)))
        try:
            publish_rule(temporary, plan.rule)
        except FileExistsError:
            raise Refused(f"Sudoers file {plan.rule.name} appeared during setup. Inspect it before retrying.") from None
        try:
            system.run((VISUDO, "-c"))
        except (Refused, OSError, subprocess.SubprocessError):
            current = optional(Path.lstat, plan.rule)
            if current is not None:
                if not os.path.samestat(staged, current):
                    raise Refused("The sudoers rule changed during validation. Inspect it before retrying.") from None
                plan.rule.unlink()
            raise Refused("The new sudoers configuration failed visudo -c. The new rule was removed.") from None
    finally:
        temporary.unlink(missing_ok=True)


def configure_directory(system, path, uid, gid, mode, *, create):
    if create:
        path.mkdir(mode=0o700)
    fd = os.open(path, DIR_FLAGS)
    try:
        if create:
            system.owner(fd, uid, gid)
        elif system.fstat(fd).st_uid != uid:
            raise Refused("Unexpected scratch ownership. Inspect it before retrying.")
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def verify_as_key_user(key, build_user, scratch):
    from runner import task_runner

    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.initgroups(key.pw_name, key.pw_gid)
            os.setgid(key.pw_gid)
            os.setuid(key.pw_uid)
            task_runner.build_preflight({"build_user": build_user, "verification": {"scratch_dir": str(scratch)}},
                                        required=True)
            code = 0
        finally:
            os._exit(code)
    if os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) != 0:
        raise Refused("Build-user preflight failed as the key user. Check the sudoers rule and scratch permissions.")


def print_plan(system, plan, scratch_mode_ok):
    for argv in plan.commands:
        print(shlex.join(argv))
    if not plan.rule_exists:
        target = str(SUDOERS_DIR / plan.rule.name)
        temporary = str(SUDOERS_DIR / ("." + plan.rule.name + ".<random>"))
        print(f"Write {temporary} as root, mode 0440: {plan.content.decode().strip()}")
        print(shlex.join((VISUDO, "-cf", temporary)))
        print(f"Rename {temporary} to {target}")
        print(shlex.join((VISUDO, "-c")))
    for parent in plan.parents:
        print(f"Create root-owned parent {system.logical(parent)}, mode 0755")
    if not scratch_mode_ok:
        print(f"{'Create' if plan.scratch_info is None else 'Set mode on'} {system.logical(plan.scratch)}, mode 0700")
    print("Verify with runner build_preflight as the key user after setup.")


def print_undo(system, name, plan):
    print("To remove this setup later, run these as the owner. The scratch folder is left in place.")
    print(shlex.join(("sudo", "rm", "--", str(SUDOERS_DIR / plan.rule.name))))
    commands = [(*DSCL, "-delete", "/Users/" + name), (*DSCL, "-delete", "/Groups/" + name)] if system.mac else [
        ("/usr/sbin/userdel", name)]
    for argv in commands:
        print(shlex.join(("sudo", *argv)))


def apply_setup(system, key, name, plan, dry_run):
    mode_ok = bool(plan.scratch_info and stat.S_IMODE(plan.scratch_info.st_mode) == 0o700)
    print(f"Key user: {key.pw_name}\nBuild user: {name}", flush=True)
    for correct, label in ((plan.user, "Build user"), (plan.rule_exists, "Sudoers rule"), (mode_ok, "Scratch folder")):
        if correct:
            print(f"{label} already correct")
    if dry_run:
        print_plan(system, plan, mode_ok)
        return
    changed = False
    try:
        user = plan.user
        if plan.commands:
            changed = True
            for argv in plan.commands:
                system.run(argv)
            user = check_user(system, key, name)
            if user is None:
                raise Refused("The new build user is unavailable. Inspect the account before retrying.")
        if not plan.rule_exists:
            changed = True
            install_rule(system, plan)
        if not mode_ok:
            changed = True
            for parent in plan.parents:
                configure_directory(system, parent, 0, plan.root_group, 0o755, create=True)
            configure_directory(system, plan.scratch, user.pw_uid, user.pw_gid, 0o700,
                                create=plan.scratch_info is None)
        verify_as_key_user(key, name, system.logical(plan.scratch))
    finally:
        if changed:
            print_undo(system, name, plan)


def main(argv=None, *, system=None):
    system = System() if system is None else system
    parser = argparse.ArgumentParser(prog="build_user")
    parser.add_argument("--key-user", default=os.environ.get("SUDO_USER", ""))
    parser.add_argument("--build-user", default="_adtbuild" if system.mac else "adtbuild")
    parser.add_argument("--scratch", default="/var/lib/agentic-build")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if system.euid() != 0 or not system.supported:
            raise Refused("Run this command as root on Linux or macOS.")
        if not NAME.fullmatch(args.key_user):
            raise Refused("Supply an existing non-root --key-user with a valid account name.")
        key = optional(system.user, args.key_user)
        if key is None or key.pw_uid == 0 or key.pw_name != args.key_user:
            raise Refused("Supply an existing non-root --key-user with a valid account name.")
        if not NAME.fullmatch(args.build_user) or args.build_user == args.key_user:
            raise Refused("Choose a valid --build-user distinct from the key user.")
        with sudoers_lock(system) as directory:
            plan = plan_setup(system, key, args.build_user, args.scratch, directory)
            home = optional(system.inspect, system.path(key.pw_dir).resolve())
            if home is None or not stat.S_ISDIR(home.st_mode) or stat.S_IMODE(home.st_mode) != 0o700:
                print("Warning: the key user's home should be mode 0700.")
            apply_setup(system, key, args.build_user, plan, args.dry_run)
        scratch = str(system.logical(plan.scratch))
        settings = f"build_user={args.build_user}, verification.scratch_dir={shlex.quote(scratch)}"
        print(f"Runner and Primary: {settings}")
        print(f"Pool: build_user={args.build_user}, verification_scratch_dir={shlex.quote(scratch)}")
        print(f"Smoke runner: {settings}")
        print('As the key user, run: python3 -I -B "$EXPORT/lifecycle/doctor.py" --config "$PRIVATE_CONFIG"')
        return 0
    except Refused as error:
        print(f"Build-user setup refused: {error}", file=sys.stderr)
    except (OSError, ValueError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError):
        print("Build-user setup could not complete. Inspect the local setup before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.exit(main())
