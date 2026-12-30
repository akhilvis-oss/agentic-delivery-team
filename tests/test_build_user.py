"""Build-user setup tests use a synthetic root and injected OS operations."""

import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from lifecycle import build_user as setup, core
from runner import task_runner


ROOT = Path(__file__).resolve().parents[1]
KEY = "key-fixture"
KEY_HOME = "/srv/key-fixture"
KEY_UID = 1500
BUILD_UID = 402
RULE = "/etc/sudoers.d/agentic-build-"
SCRATCH = "/var/lib/agentic-build"
REAL_VERIFY = setup.verify_as_key_user


@pytest.fixture(autouse=True)
def fixture_umask():
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def user(name, uid, gid=None, shell=setup.SHELL, home=setup.HOME):
    return SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=uid if gid is None else gid,
                           pw_shell=shell, pw_dir=home)


class FixtureSystem(setup.System):
    def __init__(self, root, platform):
        root.mkdir(mode=0o755)
        super().__init__(root, platform)
        self.name = "_adtbuild" if self.mac else "adtbuild"
        self.root_group = 77 if self.mac else 0
        self.accounts = {KEY: user(KEY, KEY_UID, home=KEY_HOME), "root": user("root", 0)}
        self.directory_groups = {"root": 0, "staff": 20, "admin": 80, "wheel": self.root_group,
                                 "sudo": 27, "docker": 101}
        self.membership = {}
        self.effective = {}
        self.owners = {}
        self.calls = []
        self.verifications = []
        self.validate_status = set()
        self.uid = 0
        self.local_ids = {"/Users": [400], "/Groups": [401]}
        self.path(KEY_HOME).mkdir(parents=True, mode=0o700)
        if self.mac:
            self.path("/private/etc/sudoers.d").mkdir(parents=True)
            self.path("/private/var").mkdir()
            self.path("/etc").symlink_to("private/etc")
            self.path("/var").symlink_to("private/var")
        else:
            self.path("/etc/sudoers.d").mkdir(parents=True)
            self.path("/var").mkdir()
            osrelease = self.path("/proc/sys/kernel/osrelease")
            osrelease.parent.mkdir(parents=True)
            osrelease.write_text("6.8.0-synthetic")
        self.master = self.path("/etc/sudoers")
        self.master.write_text("@includedir /etc/sudoers.d\n")

    def user(self, name):
        return self.accounts[name]

    def group(self, name):
        return SimpleNamespace(gr_gid=self.directory_groups[name])

    def groups(self, name, gid):
        # A synthetic macOS nested staff membership must not reject a build account.
        return [gid, *([20] if self.mac and name == self.name else []), *self.membership.get(name, [])]

    def euid(self):
        return self.uid

    def _info(self, info):
        uid, gid = self.owners.get(info.st_ino, (0, self.root_group))
        return SimpleNamespace(st_mode=info.st_mode, st_uid=uid, st_gid=gid)

    def inspect(self, path):
        return self._info(Path(path).lstat())

    def fstat(self, fd):
        return self._info(os.fstat(fd))

    def owner(self, fd, uid, gid):
        self.owners[os.fstat(fd).st_ino] = uid, gid

    def owns(self, path, uid, gid):
        self.owners[path.lstat().st_ino] = uid, gid

    def create_user(self, identity=None):
        self.accounts[self.name] = identity or user(self.name, BUILD_UID)
        self.directory_groups[self.name] = BUILD_UID

    def existing(self):
        self.create_user()
        self.rule.write_bytes(self.content)
        self.rule.chmod(0o440)
        self.directory.mkdir(parents=True, mode=0o700)
        self.owns(self.directory, BUILD_UID, BUILD_UID)

    @property
    def content(self):
        return f"{KEY} ALL=({self.name}) NOPASSWD: /usr/bin/env\n".encode()

    @property
    def rule(self):
        return self.path(RULE + self.name)

    @property
    def directory(self):
        return self.path(SCRATCH)

    def run(self, command):
        self.calls.append(command)
        if command[0] == "/usr/bin/dsmemberutil":
            _, action, user_flag, name, group_flag, group = command
            assert (action, user_flag, group_flag) == ("checkmembership", "-U", "-G")
            assert group != "staff"
            if group in self.effective.get(name, ()):
                return "user is a member of the group\n"
            return "user is not a member of the group\n"
        if command == (setup.VISUDO, "-c"):
            call = self.calls.count(command)
            if call in self.validate_status:
                raise setup.Refused("Synthetic visudo rejection")
            return ""
        if command[:2] == (setup.VISUDO, "-cf"):
            temp = Path(command[-1])
            info = self.inspect(temp)
            assert "." in temp.name and temp != self.rule and not self.rule.exists()
            assert temp.read_bytes() == self.content and stat.S_IMODE(info.st_mode) == 0o440
            assert (info.st_uid, info.st_gid) == (0, self.root_group)
            return ""
        if command[:2] == setup.DSCL:
            if command[2] == "-list":
                table, field = command[3:]
                if field == "GroupMembership":
                    return "\n".join(f"{name} " + " ".join(
                        member for member, gids in self.membership.items() if gid in gids)
                        for name, gid in self.directory_groups.items())
                return "\n".join(f"fixture-{number} {number}" for number in self.local_ids[table])
            assert command[2] == "-create"
            if command[4:] == ("IsHidden", "1"):
                self.create_user()
            return ""
        if command[0] == "/usr/sbin/useradd":
            self.create_user()
            return ""
        pytest.fail(f"Unexpected synthetic command: {command}")

    def verify(self, identity, name, path):
        assert identity.pw_uid == KEY_UID and self.accounts[name].pw_uid == BUILD_UID
        info = self.inspect(self.path(path))
        assert info.st_uid == BUILD_UID and stat.S_IMODE(info.st_mode) == 0o700
        assert self.rule.read_bytes() == self.content
        self.verifications.append(path)

    def snapshot(self):
        return {p.relative_to(self.root): (self.inspect(p).__dict__, os.readlink(p) if p.is_symlink()
                else p.read_bytes() if p.is_file() else None) for p in self.root.rglob("*")}


@pytest.fixture
def linux(tmp_path, monkeypatch):
    system = FixtureSystem(tmp_path / "system", "linux")
    monkeypatch.setenv("SUDO_USER", KEY)
    monkeypatch.setattr(setup, "verify_as_key_user", system.verify)
    return system


@pytest.fixture
def mac(tmp_path, monkeypatch):
    system = FixtureSystem(tmp_path / "system", "darwin")
    monkeypatch.setenv("SUDO_USER", KEY)
    monkeypatch.setattr(setup, "verify_as_key_user", system.verify)
    return system


LINUX_CREATE = ("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
                "--home-dir", "/var/empty", "--shell", "/usr/bin/false", "adtbuild")


def assert_refused(system, capsys, expected, *flags):
    before = system.snapshot()
    accounts = dict(system.accounts)
    for extra in (("--dry-run",), ()):
        assert setup.main([*flags, *extra], system=system) == 1
        assert expected in capsys.readouterr().err
        assert system.snapshot() == before and system.accounts == accounts
        assert all(command[0] != "/usr/sbin/useradd" and "-create" not in command
                   and "-cf" not in command for command in system.calls)


def test_linux_plan_setup_and_rerun(linux, capsys):
    before = linux.snapshot()
    assert setup.main(["--dry-run"], system=linux) == 0
    dry = capsys.readouterr().out
    assert linux.calls == [(setup.VISUDO, "-c")] and linux.snapshot() == before
    assert " ".join(LINUX_CREATE) in dry and "Rename " in dry and "mode 0440" in dry
    assert "Create root-owned parent /var/lib, mode 0755" in dry
    assert "Create /var/lib/agentic-build, mode 0700" in dry

    assert setup.main([], system=linux) == 0
    output = capsys.readouterr().out
    assert linux.calls[2] == LINUX_CREATE and linux.calls[3][:2] == (setup.VISUDO, "-cf")
    assert linux.calls[4] == (setup.VISUDO, "-c")
    assert linux.verifications == [Path(SCRATCH)]
    assert linux.rule.read_bytes() == linux.content
    assert linux.rule.name == "agentic-build-adtbuild"
    assert linux.inspect(linux.rule).__dict__ == {"st_mode": stat.S_IFREG | 0o440, "st_uid": 0, "st_gid": 0}
    assert linux.inspect(linux.directory).__dict__ == {
        "st_mode": stat.S_IFDIR | 0o700, "st_uid": BUILD_UID, "st_gid": BUILD_UID}
    assert linux.inspect(linux.directory.parent).__dict__ == {
        "st_mode": stat.S_IFDIR | 0o755, "st_uid": 0, "st_gid": 0}
    assert list(linux.rule.parent.iterdir()) == [linux.rule]
    assert "verification_scratch_dir=/var/lib/agentic-build" in output
    assert "verification.scratch_dir=/var/lib/agentic-build" in output
    assert "Runner and Primary:" in output and "Smoke runner:" in output and "doctor.py" in output
    assert output.index("sudo rm") < output.index("userdel")
    saved = linux.snapshot()
    assert setup.main([], system=linux) == 0
    assert capsys.readouterr().out.count("already correct") == 3
    assert linux.snapshot() == saved


def test_mac_first_shared_id_and_exact_directory_commands(mac, capsys):
    mac.effective[mac.name] = {"staff"}
    user_path, group_path = "/Users/" + mac.name, "/Groups/" + mac.name
    expected = [(*setup.DSCL, "-create", path, *attributes) for path, attributes in (
        (group_path, ()), (group_path, ("PrimaryGroupID", "402")),
        (user_path, ()), (user_path, ("Password", "*")), (user_path, ("UniqueID", "402")),
        (user_path, ("PrimaryGroupID", "402")), (user_path, ("UserShell", "/usr/bin/false")),
        (user_path, ("NFSHomeDirectory", "/var/empty")), (user_path, ("IsHidden", "1")),
    )]
    mac.master.write_text("#includedir /private/etc/sudoers.d\n")
    before = mac.snapshot()
    assert setup.main(["--dry-run"], system=mac) == 0
    preview = capsys.readouterr().out
    assert mac.snapshot() == before and not mac.verifications
    assert "-create " + group_path in preview and "/private/var/lib/agentic-build" in preview
    mac.calls.clear()
    assert setup.main([], system=mac) == 0
    assert [row for row in mac.calls if "-create" in row] == expected
    assert mac.verifications == [Path("/private/var/lib/agentic-build")]
    assert mac.inspect(mac.rule).st_gid == mac.root_group
    result = capsys.readouterr().out
    assert result.index("sudo rm") < result.index("-delete " + user_path) < result.index("-delete " + group_path)
    saved = mac.snapshot()
    assert setup.main([], system=mac) == 0
    assert capsys.readouterr().out.count("already correct") == 3
    assert mac.snapshot() == saved


@pytest.mark.parametrize("kind,flags", [
    ("nonroot", []), ("missing", ["--key-user", "missing"]),
    ("root", ["--key-user", "root"]), ("same", ["--build-user", KEY]),
    ("injected-arg", ["--key-user", "key\nALL=(root)"]),
    ("injected-env", []), ("bad-build", ["--build-user", "bad build"]),
])
def test_user_argument_refusals(linux, capsys, monkeypatch, kind, flags):
    if kind == "nonroot":
        linux.uid = KEY_UID
    if kind == "injected-env":
        monkeypatch.setenv("SUDO_USER", "key\nALL=(root)")
    assert_refused(linux, capsys, "Build-user setup refused", *flags)


@pytest.mark.parametrize("case", ["uid-high", "uid-root", "uid-alias", "gid-wrong", "gid-missing",
                                  "shell", "home", "admin", "wheel", "sudo", "docker", "staff", "orphan"])
def test_refuses_unexpected_account(linux, capsys, case):
    linux.create_user(user(linux.name, {"uid-high": 1000, "uid-root": 0, "uid-alias": KEY_UID}.get(case, BUILD_UID),
                           gid=55 if case == "gid-wrong" else BUILD_UID,
                           shell="/bin/sh" if case == "shell" else setup.SHELL,
                           home="/srv/other" if case == "home" else setup.HOME))
    if case in setup.DENIED_GROUPS:
        linux.membership[linux.name] = [linux.directory_groups[case]]
    if case == "gid-missing":
        linux.directory_groups.pop(linux.name)
    if case == "orphan":
        linux.accounts.pop(linux.name)
    assert_refused(linux, capsys, "remove the group".capitalize() if case == "orphan" else "Unexpected build user")


@pytest.mark.parametrize("group", ["staff", "admin"])
def test_mac_explicit_group_membership_is_refused(mac, capsys, group):
    mac.create_user()
    mac.membership[mac.name] = [mac.directory_groups[group]]
    assert_refused(mac, capsys, "Unexpected build user")


@pytest.mark.parametrize("group", ["admin", "wheel", "sudo", "docker"])
def test_mac_effective_privileged_membership_is_refused(mac, capsys, group):
    mac.create_user()
    mac.effective[mac.name] = {group, "staff"}
    assert_refused(mac, capsys, "Unexpected build user")


def test_mac_refuses_exhausted_shared_id_range(mac, capsys):
    mac.local_ids = {"/Users": range(400, 450), "/Groups": range(450, 500)}
    assert_refused(mac, capsys, "No unused macOS UID and GID")


@pytest.mark.parametrize("path", ["relative", "/tmp/scratch", "/var/tmp/scratch", "/private/tmp/scratch",
                                  str(Path("/home") / "scratch"), "/Users", KEY_HOME + "/scratch", "/mnt/c/scratch"])
def test_refuses_forbidden_paths(linux, capsys, path):
    if path.startswith("/mnt"):
        linux.path("/proc/sys/kernel/osrelease").write_text("6.6.0-Microsoft-standard-WSL2")
    assert_refused(linux, capsys, "Scratch", "--scratch", path)


@pytest.mark.parametrize("kind", ["leaf", "parent-link", "resolved-temp", "parent-writable",
                                  "parent-unsearchable", "parent-owner", "scratch-owner", "scratch-file"])
def test_refuses_unsafe_scratch(linux, capsys, kind):
    parent = linux.path("/scratch-parent")
    parent.mkdir(mode=0o755)
    leaf = parent / "scratch"
    if kind == "leaf":
        leaf.symlink_to("missing")
    if kind in {"parent-link", "resolved-temp"}:
        parent.rmdir()
        target = linux.path("/tmp" if kind == "resolved-temp" else "/target")
        target.mkdir(mode=0o755)
        parent.symlink_to(target)
        if kind == "parent-link":
            linux.owns(parent, KEY_UID, KEY_UID)
    if kind in {"parent-writable", "parent-unsearchable"}:
        parent.chmod(0o777 if kind == "parent-writable" else 0o750)
    if kind == "parent-owner":
        linux.owns(parent, KEY_UID, KEY_UID)
    if kind in {"scratch-owner", "scratch-file"}:
        linux.create_user()
        if kind == "scratch-owner":
            leaf.mkdir(mode=0o700)
        else:
            leaf.write_text("not a directory")
    assert_refused(linux, capsys, "refused", "--scratch", "/scratch-parent/scratch")


@pytest.mark.parametrize("text", ["# includedir /etc/sudoers.d\n", "@includedir /etc/elsewhere\n", ""])
def test_refuses_missing_include(linux, capsys, text):
    linux.master.write_text(text)
    assert_refused(linux, capsys, "Enable the sudoers.d include")


def test_refuses_preexisting_visudo_failure(linux, capsys):
    linux.validate_status = {1, 2}
    assert_refused(linux, capsys, "existing sudoers configuration fails visudo -c")


@pytest.mark.parametrize("symlinked", [False, True])
def test_refuses_unfilled_scratch_placeholders_before_writes(linux, capsys, symlinked):
    bad = linux.path("/<UNFILLED>")
    bad.mkdir(mode=0o755)
    if symlinked:
        linux.path("/alias").symlink_to(bad)
    argument = "/alias/scratch" if symlinked else "/<UNFILLED>/scratch"
    assert_refused(linux, capsys, "Scratch", "--scratch", argument)


def test_refuses_filesystem_alias_of_forbidden_parent(mac, capsys, monkeypatch):
    denied = mac.path("/Users")
    denied.mkdir(mode=0o755)
    alias = mac.path("/spelling-fixture")
    alias.mkdir(mode=0o755)
    real_stat = Path.stat
    monkeypatch.setattr(mac, "identifying_stat", lambda path: real_stat(denied if path == alias else path))
    assert_refused(mac, capsys, "Scratch is under", "--scratch", "/spelling-fixture/scratch")


@pytest.mark.parametrize("kind", ["owner", "group", "mode", "bytes", "symlink", "directory"])
def test_unexpected_rule_is_named_before_visudo(linux, capsys, kind):
    linux.existing()
    if kind in {"owner", "group"}:
        linux.owns(linux.rule, KEY_UID if kind == "owner" else 0, 1 if kind == "group" else 0)
    if kind == "mode":
        linux.rule.chmod(0o600)
    if kind == "bytes":
        linux.rule.chmod(0o600)
        linux.rule.write_bytes(linux.content + b"\n")
        linux.rule.chmod(0o440)
    if kind in {"symlink", "directory"}:
        linux.rule.unlink()
        if kind == "symlink":
            linux.rule.symlink_to(linux.master)
        else:
            linux.rule.mkdir()
    linux.validate_status = {1}
    assert_refused(linux, capsys, "Unexpected sudoers file agentic-build-adtbuild")
    assert linux.calls == []


def test_only_owned_scratch_mode_is_corrected(linux, capsys):
    linux.existing()
    linux.directory.chmod(0o755)
    linux.path(KEY_HOME).chmod(0o755)
    before = linux.snapshot()
    assert setup.main(["--dry-run"], system=linux) == 0
    assert "Set mode on" in capsys.readouterr().out and linux.snapshot() == before
    assert setup.main([], system=linux) == 0
    assert "Warning: the key user's home should be mode 0700." in capsys.readouterr().out
    assert stat.S_IMODE(linux.directory.stat().st_mode) == 0o700 and len(linux.verifications) == 1
    assert linux.path(KEY_HOME).stat().st_mode & 0o777 == 0o755


def test_final_visudo_failure_removes_only_new_rule(linux, capsys):
    linux.validate_status = {2}
    survivor = linux.rule.with_name(".abandoned.random")
    survivor.write_bytes(b"abandoned")
    assert setup.main([], system=linux) == 1
    captured = capsys.readouterr()
    assert "new rule was removed" in captured.err and "sudo rm" in captured.out
    assert list(linux.rule.parent.iterdir()) == [survivor]
    assert not linux.directory.exists() and not linux.verifications


def test_failed_verification_still_prints_undo(linux, capsys, monkeypatch):
    def failed(*args):
        raise setup.Refused("Verification failed")
    monkeypatch.setattr(setup, "verify_as_key_user", failed)
    assert setup.main([], system=linux) == 1
    captured = capsys.readouterr()
    assert "Verification failed" in captured.err and "sudo rm" in captured.out
    assert linux.rule.is_file() and linux.directory.is_dir()


@pytest.mark.parametrize("fallback", [False, True])
def test_rule_publication_never_replaces_existing_file(tmp_path, monkeypatch, fallback):
    temporary, target = tmp_path / ".staged", tmp_path / "final"
    temporary.write_bytes(b"new rule")
    target.write_bytes(b"existing rule")
    if fallback:
        def unsupported(*args):
            setup.ctypes.set_errno(setup.errno.ENOSYS)
            return -1
        monkeypatch.setattr(setup.ctypes, "CDLL", lambda *args, **kwargs: SimpleNamespace(
            renameat2=unsupported, renamex_np=unsupported))
    with pytest.raises(FileExistsError):
        setup.publish_rule(temporary, target)
    assert target.read_bytes() == b"existing rule" and temporary.read_bytes() == b"new rule"


def test_rollback_preserves_a_rule_changed_during_final_validation(linux, capsys, monkeypatch):
    run = linux.run
    def replace(argv):
        if argv == (setup.VISUDO, "-c") and linux.rule.exists():
            replacement = linux.rule.with_name(".replacement")
            replacement.write_bytes(b"owner-edited rule")
            replacement.replace(linux.rule)
            raise setup.Refused("Synthetic visudo rejection")
        return run(argv)
    monkeypatch.setattr(linux, "run", replace)
    assert setup.main([], system=linux) == 1
    captured = capsys.readouterr()
    assert "rule changed during validation" in captured.err
    assert linux.rule.read_bytes() == b"owner-edited rule" and not linux.directory.exists()


def test_forked_preflight_drops_to_key_user(mac, monkeypatch):
    class ChildExit(BaseException):
        pass

    calls = []
    with monkeypatch.context() as patch:
        patch.setattr(os, "fork", lambda: 0)
        patch.setattr(os, "setgroups", lambda gids: pytest.fail("Use native group initialization on macOS"))
        patch.setattr(os, "initgroups", lambda name, gid: calls.append(("groups", name, gid)))
        patch.setattr(os, "setgid", lambda gid: calls.append(("gid", gid)))
        patch.setattr(os, "setuid", lambda uid: calls.append(("uid", uid)))
        def exit_child(code):
            calls.append(("exit", code))
            raise ChildExit()
        patch.setattr(os, "_exit", exit_child)
        patch.setattr(task_runner, "build_preflight", lambda cfg, required: calls.append(("verify", cfg, required)))
        with pytest.raises(ChildExit):
            REAL_VERIFY(mac.user(KEY), mac.name, Path(SCRATCH))
    assert calls == [("groups", KEY, KEY_UID), ("gid", KEY_UID), ("uid", KEY_UID),
                     ("verify", {"build_user": mac.name, "verification": {"scratch_dir": SCRATCH}}, True),
                     ("exit", 0)]


def test_manifest_and_isolated_command_help():
    entries = [x for x in core.read(ROOT / "release-files.json")["entries"]
               if x["source"] == "lifecycle/build_user.py"]
    assert len(entries) == 1 and entries[0]["kind"] == "private"
    result = subprocess.run([sys.executable, "-I", "-B", str(ROOT / entries[0]["destination"]), "--help"],
                            cwd="/", capture_output=True, text=True, timeout=20)
    assert result.returncode == 0 and "--dry-run" in result.stdout
