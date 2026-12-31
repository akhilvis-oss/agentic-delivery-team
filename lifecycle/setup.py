"""Set up private lifecycle configuration from an owner-run fixed export."""

import argparse
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from difflib import unified_diff
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if sys.platform in {"darwin", "linux"}:
    import fcntl
    import pwd

    from lifecycle import app_tokens, core, create_app, doctor, service
    from runner import task_runner

EXPORT = Path(__file__).resolve().parents[1]
POLICY = ".github/task-lifecycle.json"
ROLES = ("product", "runner")
LOCAL_FIELDS = {
    "policy_file", "state_dir", "repository_root", "worktree_root", "runner_config",
    "primary_runner_config", "token_env", "product_token_env", "app_auth", "upgrade",
    "system_retry_minutes", "max_parallel_stories",
}
PLACEHOLDER = re.compile(r"<[A-Z0-9_]+>")
ORIGIN = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com(?::22)?/)"
                    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?", re.I)
FALLBACK = "See the manual fallback in INSTALL.md under GitHub Apps and service."


class Refused(Exception):
    """A fixed diagnostic or one that uses only built-in field names."""


class UsageParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, "Invalid setup arguments. Run setup.py --help. No changes.\n")


def encoded(data):
    return (json.dumps(data, indent=2) + "\n").encode("utf-8")


def status(value):
    if value is None or value == "":
        return "missing"
    return "placeholder" if PLACEHOLDER.search(json.dumps(value)) else "set"


def present(value):
    return status(value) == "set"


@contextmanager
def directory(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except NotADirectoryError:
        raise Refused("A configuration directory changed during setup. Review it and re-run.") from None
    try:
        yield fd
    finally:
        os.close(fd)


def directory_id(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


@dataclass
class Snapshot:
    path: Path
    raw: bytes | None
    data: dict
    mode: int
    parent_id: tuple | None

    @classmethod
    def read(cls, path, *, optional=False, private=False):
        parent_id = None
        try:
            with directory(path.parent) as parent:
                parent_id = directory_id(parent)
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as source:
                    info = os.fstat(source.fileno())
                    mode = stat.S_IMODE(info.st_mode)
                    if (not stat.S_ISREG(info.st_mode)
                            or (private and (mode != 0o600 or info.st_uid != os.geteuid()))):
                        raise Refused("Configuration files must be regular files and private files must be owner-only (0600).")
                    raw = source.read()
        except FileNotFoundError:
            if optional:
                return cls(path, None, {}, 0o600, parent_id)
            raise
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise Refused("Configuration files must contain JSON objects.")
        return cls(path, raw, data, mode, parent_id)

    def verify(self):
        found = self.read(self.path, optional=self.raw is None)
        if (found.parent_id, found.raw, found.mode) != (self.parent_id, self.raw, self.mode):
            raise Refused("A file or its directory changed during setup. Review it and re-run.")

    def write(self, data, written):
        if self.raw is not None and same(data, self.data):
            return
        payload = encoded(data)
        with directory(self.path.parent) as parent:
            parent_id = directory_id(parent)
            if self.parent_id is not None and parent_id != self.parent_id:
                raise Refused("A configuration directory changed during setup. Review it and re-run.")
            temporary = ".setup-" + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as output:
                    os.fchmod(output.fileno(), self.mode)
                    output.write(payload)
                    output.flush()
                    os.fsync(output.fileno())
                if self.raw is None:
                    with directory(self.path.parent) as current:
                        if directory_id(current) != parent_id:
                            raise Refused("A configuration directory changed during setup. Review it and re-run.")
                    os.link(temporary, self.path.name, src_dir_fd=parent, dst_dir_fd=parent)
                else:
                    self.verify()
                    os.replace(temporary, self.path.name, src_dir_fd=parent, dst_dir_fd=parent)
                written.append(self.path.name)
                self.raw, self.data, self.parent_id = payload, deepcopy(data), parent_id
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass


@dataclass(frozen=True)
class Files:
    checkout: Path
    root: Path

    @property
    def policy(self):
        return self.checkout / POLICY

    def load(self):
        if self.policy.parent.resolve() != self.policy.parent:
            raise Refused("The policy folder must be inside the checkout without a symlink.")
        return (Snapshot.read(self.policy), *(
            Snapshot.read(self.root / name, optional=True, private=True)
            for name in ("lifecycle.json", "runner.json", "primary-runner.json", "profile.json")
        ))


def missing_private_directories(path):
    missing = []
    for ancestor in (path, *path.parents):
        try:
            mode = ancestor.lstat().st_mode
        except FileNotFoundError:
            missing.append(ancestor)
            continue
        if not stat.S_ISDIR(mode):
            raise Refused("The private directory and its ancestors must be directories.")
        if mode & 0o022:
            raise Refused("An existing private directory or ancestor is group- or world-writable.")
    return missing[::-1]


@contextmanager
def private_root(path, *, lock):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield False
        return
    try:
        info = os.fstat(fd)
        if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
            raise Refused("The private directory must be owned by the service user and mode 0700.")
        if lock:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("Another setup is running in this private directory.") from None
        yield True
    finally:
        os.close(fd)


def same(left, right):
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def defaults(current, template):
    """Supply missing settings while preserving existing keys and custom defaults."""
    result = deepcopy(current)
    for key, value in template.items():
        if key not in result:
            result[key] = deepcopy(value)
        elif isinstance(value, dict) and isinstance(result[key], dict):
            result[key] = defaults(result[key], value)
    return result


def at(values, keys):
    for key in keys:
        if not isinstance(values, (dict, list)) or (isinstance(values, list)
                and (not isinstance(key, int) or key >= len(values))):
            return None
        values = values.get(key) if isinstance(values, dict) else values[key]
    return values


def fill(data, keys, answer, replace):
    current = data
    for key in keys[:-1]:
        current = current[key]
    key = keys[-1]
    initial = current.get(key) if isinstance(current, dict) else current[key]
    if present(initial) and not same(initial, answer):
        if not replace:
            label = ".".join(map(str, keys))
            raise Refused(f"{label} is already set and differs from the answer (values hidden). Use --replace to change it.")
    current[key] = answer


def template_values():
    return (core.read(EXPORT / "templates/app-auth.example.json"),
            core.read(EXPORT / "runner/config.example.json"),
            core.read(EXPORT / "runner/profile.example.json"),
            core.read(EXPORT / "templates/task-lifecycle.example.json"))


def source(field, filename):
    if field.startswith("app_auth.") or field in {"actors.runner", "actors.product", "identity_roles"}:
        return "App" if field != "identity_roles" else "default"
    if field in {"repository", "repository_root", "actors.owner", "github_receipts.repository",
                 "agent.command.0", "agent.version_command.0", "agent.version_pattern"}:
        return "detected"
    if field in {"build_user", "verification.scratch_dir"}:
        return "build user"
    if (field.startswith(("worker_model", "reviewer_model", "commit_identity.", "verification.commands"))
            or filename == "profile.json"):
        return "owner"
    return "default"


def plan(snapshots, templates):
    private, runner, profile, policy = templates
    policy = {key: value for key, value in policy.items() if key not in LOCAL_FIELDS}

    def rows(template, prefix=()):
        for key, value in template.items():
            path = (*prefix, key)
            if isinstance(value, dict) and value and prefix not in {("app_auth",)} and key not in {
                "identity_roles", "transitions", "stale_seconds", "extra_scopes",
            }:
                yield from rows(value, path)
            elif path in {("agent", "command"), ("agent", "version_command")}:
                yield (*path, 0)
                yield path
            else:
                yield path

    print("File\tField\tSource\tStatus")
    for name, snapshot, template in zip(
        (POLICY, "lifecycle.json", "runner.json", "primary-runner.json", "profile.json"),
        snapshots, (policy, private, runner, runner, profile), strict=True,
    ):
        for path in rows(template):
            field = ".".join(map(str, path))
            print(f"{name}\t{field}\t{source(field, name)}\t{status(at(snapshot.data, path))}")


def command(argv, checkout, *, optional=False):
    result = subprocess.run(argv, cwd=checkout, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=20)
    if optional and result.returncode == 1:
        return ""
    result.check_returncode()
    return result.stdout.strip()


def git(checkout, *args, optional=False):
    return command(["git", *args], checkout, optional=optional)


def feature_branch(files, policy, *, expected=None):
    if Path(git(files.checkout, "rev-parse", "--show-toplevel")).resolve() != files.checkout:
        raise Refused("Choose the root directory of the checkout.")
    branch = git(files.checkout, "symbolic-ref", "--quiet", "--short", "HEAD", optional=True)
    default = git(files.checkout, "symbolic-ref", "--quiet", "--short",
                  "refs/remotes/origin/HEAD", optional=True)
    try:
        default = core.base_branch(
            {} if default else policy, repository={"default_branch": default.removeprefix("origin/")})
    except (core.DefaultBranchUnavailable, ValueError):
        raise Refused("Cannot verify the feature branch. Refresh origin/HEAD and retry.") from None
    if not branch or branch == default:
        raise Refused("Use a feature branch with an attached HEAD.")
    if expected is not None and branch != expected:
        raise Refused("The feature branch changed during setup. Review it and re-run.")
    return branch


def confirm(label, value, yes, *, alternate=None):
    if yes or input(f"{label} = {value}. Confirm [Y/n] ").strip().lower() in {"", "y", "yes"}:
        return value
    if alternate:
        return ask(alternate, None, yes)
    raise Refused("A detected value was declined.")


def ask(label, existing, yes, *, parse=lambda value: value, invalid=None):
    available = present(existing)
    if yes:
        if not available:
            raise Refused(f"An owner choice is missing for {label}. Re-run interactively.")
        return existing
    prompt = f"{label} (Enter to keep current): " if available else f"{label}: "
    for attempt in range(2):
        answer = input(prompt).strip()
        if not answer and available:
            return existing
        if not answer:
            raise Refused(f"An owner choice is missing for {label}.")
        try:
            selected = parse(answer)
        except ValueError:
            if invalid is None:
                raise
            if attempt:
                raise Refused(invalid) from None
            print(invalid, file=sys.stderr)
            continue
        if not present(selected):
            raise Refused(f"Fill the template placeholder for {label}.")
        return selected


def detect_repository(files, yes):
    remote = git(files.checkout, "remote", "get-url", "origin")
    match = ORIGIN.fullmatch(remote)
    if not match or any(part in {".", ".."} for part in match[1].split("/")):
        raise Refused("Set origin to the GitHub repository's SSH or HTTPS URL.")
    repository = confirm("GitHub repository", match[1], yes)
    owner = command(["gh", "api", "user", "--hostname", "github.com", "--jq", ".login"], files.checkout)
    if not core.LOGIN.fullmatch(owner) or owner.endswith("[bot]"):
        raise Refused("Sign in to gh as the owner.")
    return repository, confirm("GitHub owner login", owner, yes)


def detect_build(runner, yes):
    user = runner.get("build_user")
    scratch = at(runner, ("verification", "scratch_dir"))
    user = user if present(user) else ("_adtbuild" if sys.platform == "darwin" else "adtbuild")
    scratch = scratch if present(scratch) else "/var/lib/agentic-build"
    try:
        account = pwd.getpwnam(user)
        info = Path(scratch).lstat()
        if (not Path(scratch).is_absolute() or not stat.S_ISDIR(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != account.pw_uid
                or account.pw_uid in {0, os.getuid()}):
            raise ValueError
    except (KeyError, OSError, TypeError, ValueError):
        print('As the owner, run: sudo python3 -I -B "$EXPORT/lifecycle/build_user.py"')
        raise Refused("The build user or its scratch directory is unavailable.") from None
    return confirm("Build user", user, yes), confirm("Build scratch directory", scratch, yes)


def app_is_set(auth, role):
    try:
        app_tokens.validate(auth.get(role), role)
    except app_tokens.AuthenticationError:
        return False
    return True


def policy_field(policy, key, answer, placeholder, role=None):
    fields = policy if role is None else policy["actors"]
    current = fields.get(key)
    if current not in (None, placeholder, answer):
        raise Refused("An existing public policy value differs (values hidden). Resolve it before setup.")
    fields[key] = answer
    if role is not None:
        identities = policy["identity_roles"]
        if placeholder in identities:
            if answer in identities:
                raise Refused("Public policy identity mapping would collide.")
            policy["identity_roles"] = {
                answer if old == placeholder else old: assigned for old, assigned in identities.items()
            }
        elif role not in identities.get(answer, []):
            raise Refused("Public policy identity mapping is missing or inconsistent.")


def public_view(policy):
    """Show only fields setup is allowed to change, masking any private field."""
    def public(value, pattern):
        if isinstance(value, str) and (pattern.fullmatch(value) or PLACEHOLDER.search(value)
                                       and all(PLACEHOLDER.fullmatch(p) for p in value.split("/"))):
            return value
        return "<masked>"

    result = {}
    for key, value in policy.items():
        if key in LOCAL_FIELDS:
            result[key] = "<private value removed>"
        elif key == "repository":
            result[key] = public(value, re.compile(r"[\w.-]+/[\w.-]+"))
        elif key == "actors":
            result[key] = {role: public(value[role], core.LOGIN) for role in ("owner", *ROLES, "workflow")
                           if role in value}
        elif key == "identity_roles":
            result[key] = {
                public(login, core.LOGIN): [role for role in ("owner", *ROLES, "workflow") if role in roles]
                for login, roles in value.items() if isinstance(roles, list)
            }
    return result


def write_policy(snapshot, policy, written):
    if not same(snapshot.data, policy):
        before, after = (encoded(public_view(data)).decode().splitlines(keepends=True)
                         for data in (snapshot.data, policy))
        changes = unified_diff(before, after, fromfile=POLICY, tofile=POLICY, n=2)
        print("Local policy diff (private values masked)")
        print("".join(changes), end="")
    snapshot.write(policy, written)


def private_lifecycle(files, raw, template, replace):
    data = defaults(raw, {key: value for key, value in template.items() if key != "app_auth"})
    auth = data.setdefault("app_auth", {})
    if not isinstance(auth, dict) or set(auth) - set(ROLES):
        raise Refused("Private lifecycle configuration contains unsupported App roles.")
    for role in ROLES:
        auth.setdefault(role, deepcopy(template["app_auth"][role]))
    fields = {"policy_file": files.policy, "repository_root": files.checkout,
              "runner_config": files.root / "runner.json",
              "primary_runner_config": files.root / "primary-runner.json",
              "state_dir": files.root / "state", "worktree_root": files.root / "worktrees"}
    for key, value in fields.items():
        fill(data, (key,), str(value), replace)
    if set(data) - LOCAL_FIELDS - {"digest_config"}:
        raise Refused("Private lifecycle configuration contains unsupported settings.")
    return data


def make_policy(raw, repository, owner, auth, yes):
    data = {key: deepcopy(value) for key, value in raw.items() if key not in LOCAL_FIELDS}
    policy_field(data, "repository", repository, "<OWNER>/<REPOSITORY>")
    policy_field(data, "owner", owner, "<OWNER_LOGIN>", role="owner")
    for role in ROLES:
        if not app_is_set(auth, role):
            continue
        placeholder = f"<{role.upper()}_BOT_LOGIN>"
        actor = data["actors"].get(role)
        if actor in (None, placeholder):
            actor = ask(f"{role} App login", None, yes)
        if not isinstance(actor, str) or not core.LOGIN.fullmatch(actor) or not actor.endswith("[bot]"):
            raise Refused("Supply the existing App's valid bot login.")
        policy_field(data, role, actor, placeholder, role=role)
    return data


def app_args(files, repository, pending, paste):
    for role in pending:
        owner, repo = repository.split("/")
        location = ({"key_file": str(files.root / "keys" / f"{role}.pem"),
                     "keychain_service": None, "keychain_account": None}
                    if sys.platform == "linux" else
                    {"key_file": None, "keychain_service": f"agentic-delivery.{owner}.{repo}.{role}",
                     "keychain_account": pwd.getpwuid(os.getuid()).pw_name})
        name = create_app.app_name(repository, role)
        if not name[0].isalnum() or not name[0].isascii():
            name = "a" + name[1:]
        yield SimpleNamespace(config=files.root / "lifecycle.json", role=role,
                              name=name, paste=paste, **location)


def check_apps(args_list, repository):
    for args in args_list:
        try:
            _, location = create_app.locations(args, repository)
            create_app.check_destination(location)
        except create_app.Refused:
            raise Refused(f"An App key destination is unavailable. {FALLBACK}") from None


def template_placeholders(value):
    if isinstance(value, dict):
        return {token for entry in value.values() for token in template_placeholders(entry)}
    if isinstance(value, list):
        return {token for entry in value for token in template_placeholders(entry)}
    return {value} if isinstance(value, str) and PLACEHOLDER.fullmatch(value) else set()


def check_profile(snapshot, template):
    placeholders = template_placeholders(template)
    if any(token in json.dumps(snapshot.data) for token in placeholders):
        raise Refused("Edit the three profile prompts and remove the template placeholders before re-running.")
    task_runner.load_profile(snapshot.path)


def runner_settings(files, base, runners, template, repository, yes, replace):
    user, scratch = detect_build(base, yes)
    # Owner answers live in the main file and are shared with the continuation.
    fields = {
        ("worker_model",): "Worker model", ("reviewer_model",): "Reviewer model",
        ("commit_identity", "name"): "Commit name", ("commit_identity", "email"): "Commit email",
        ("verification", "commands"): "One test command as shell-quoted arguments",
    }
    answers = {keys: ask(label, at(base, keys), yes, parse=(
        (lambda value: [shlex.split(value)]) if keys == ("verification", "commands") else str
    ), invalid=("Quote the test command as shell arguments, for example: python -m pytest -q."
                if keys == ("verification", "commands") else None)) for keys, label in fields.items()}
    existing = at(base, ("agent", "command", 0))
    if not present(existing):
        found = shutil.which("codex")
        if found:
            executable = confirm("Agent executable", str(Path(found).absolute()), yes,
                                 alternate="Absolute agent executable")
        else:
            executable = ask("Absolute agent executable", None, yes)
    else:
        executable = ask("Absolute agent executable", existing, yes)
    if not Path(executable).is_absolute():
        raise Refused("Supply an absolute agent executable.")
    if any(not isinstance(answers[key], str) or "<" in answers[key]
           for key in (("worker_model",), ("reviewer_model",))):
        raise Refused("Supply populated worker and reviewer models.")
    answers.update({
        ("build_user",): user, ("verification", "scratch_dir"): scratch,
        ("worktree",): str(files.root / "worktrees"), ("branch",): "lifecycle-job",
        ("state_dir",): str(files.root / "runner-state"), ("profile",): str(files.root / "profile.json"),
        ("agent_home",): str(files.root / "agent-home"), ("github_receipts", "repository"): repository,
        ("agent", "command", 0): executable, ("agent", "version_command", 0): executable,
    })
    prepared = []
    for snapshot in runners:
        data = defaults(snapshot.data, template)
        if data["integration"].get("enabled") is not False:
            raise Refused("Setup requires delivery to be disabled.")
        for keys, answer in answers.items():
            fill(data, keys, answer, replace)
        prepared.append(data)
    versions = {}
    with tempfile.TemporaryDirectory(prefix="adt-setup-") as temporary:
        for data in prepared:
            probe = {**data, "worktree": str(files.checkout), "state_dir": temporary,
                     "agent": {**data["agent"], "version_pattern": r"(?s).+"}}
            key = json.dumps(probe["agent"], sort_keys=True)
            if key not in versions:
                versions[key] = re.escape(task_runner.check_cli(probe))
            fill(data, ("agent", "version_pattern"), versions[key], replace)
            task_runner.build_user_options(data, required=True)
            task_runner.verification_options(data)
            task_runner.commit_identity(data)
    return prepared


def publish_apps(args_list, snapshots, data, policy, check_branch, written):
    public, config, *_ = snapshots
    for args in args_list:
        role = args.role
        check_branch()
        for snapshot in snapshots:
            snapshot.verify()
        try:
            app_id, slug, location = create_app.create(args)
        except create_app.Refused as failure:
            raise Refused(f"App setup refused. {failure} {FALLBACK}") from None
        except (OSError, EOFError, KeyboardInterrupt, ValueError):
            raise Refused(f"App setup interrupted. {create_app.RECOVERY} {FALLBACK}") from None
        try:
            check_branch()
            public.verify()
            updated_policy = deepcopy(policy)
            policy_field(updated_policy, role, f"{slug}[bot]", f"<{role.upper()}_BOT_LOGIN>", role=role)
            data["app_auth"][role] = {"app_id": app_id, **location}
            config.write(data, written)
            print(f"Public actors.{role} = {slug}[bot]")
            print(f"Install https://github.com/apps/{slug}/installations/new")
            print("Choose Only select repositories and pick the intended repository.")
            check_branch()
            write_policy(public, updated_policy, written)
            policy = updated_policy
        except (Exception, KeyboardInterrupt):
            create_app.handover(role, location, app_id, slug, policy["repository"])
            raise


def handover(config):
    print('Set PRIVATE_CONFIG to the private lifecycle.json.')
    print('python3 -I "$EXPORT/lifecycle/core.py" --config "$PRIVATE_CONFIG" setup-labels')
    print('cd "$EXPORT" && python3 -E -s -m lifecycle.preflight --config "$PRIVATE_CONFIG" --issue "$TEST_ISSUE"')
    print("After installing the Apps, set PYTHON to the absolute Python the service should use.")
    print('"$PYTHON" -I -B "$EXPORT/lifecycle/units.py" --config "$PRIVATE_CONFIG" --plan')
    print('"$PYTHON" -I -B "$EXPORT/lifecycle/units.py" --config "$PRIVATE_CONFIG" --install')
    print("Open a PR for the policy. Automation waits for it on the default branch.")
    print('After installing the Apps, run: python3 -I -B "$EXPORT/lifecycle/doctor.py" --config "$PRIVATE_CONFIG"')
    print("Keep this setup and Doctor output private. The service check can fail until you install the units.")
    result = doctor.main(["--config", str(config), "--offline"])
    print(f"Offline Doctor exit code {result}")


def run(args, written, created=None):
    if created is None:
        created = []
    if sys.platform not in {"darwin", "linux"} or os.geteuid() == 0:
        raise Refused("Run setup as the unprivileged service user on macOS or Linux.")
    files = Files(args.checkout.resolve(), args.private_dir.expanduser().resolve())
    if (files.root.is_relative_to(files.checkout)
            or any(parent.exists() and files.checkout.samefile(parent)
                   for parent in (files.root, *files.root.parents))):
        raise Refused("Choose a private directory outside the checkout.")
    if not args.plan:
        missing_private_directories(files.root)
    templates = template_values()
    with private_root(files.root, lock=not args.plan) as exists:
        public, config, runner, primary, profile = snapshots = files.load()
        if args.plan:
            plan(snapshots, templates)
            return
        lifecycle_template, runner_template, profile_template, _ = templates
        branch = feature_branch(files, public.data)

        def check_branch():
            feature_branch(files, public.data, expected=branch)

        confirm("Platform", sys.platform, args.yes)
        repository, owner = detect_repository(files, args.yes)
        data = private_lifecycle(files, config.data, lifecycle_template, args.replace)
        auth = data["app_auth"]
        pending = [role for role in ROLES if not app_is_set(auth, role)]
        prior_state = config.data.get("state_dir")
        state_dirs = {data["state_dir"]}
        if isinstance(prior_state, str) and Path(prior_state).is_absolute() and present(prior_state):
            state_dirs.add(prior_state)
        if pending and any(os.path.lexists(Path(path) / "identity.json") for path in state_dirs):
            raise Refused("Lifecycle state is already bound while an App is still missing.")
        policy = make_policy(public.data, repository, owner, auth, args.yes)
        merged = {**policy, **data}
        for state_dir in state_dirs:
            try:
                core.validate_state({**merged, "state_dir": state_dir})
            except (core.IntegrityError, OSError, ValueError):
                raise Refused("Lifecycle state belongs to another repository or actor configuration.") from None
        service.validate_local(merged)
        apps = []
        if profile.raw is not None:
            check_profile(profile, profile_template)
            if pending and args.yes:
                raise Refused("Missing Apps require the owner to run setup interactively.")
            apps = list(app_args(files, repository, pending, args.paste))
            if exists:
                check_apps(apps, repository)
        main_data, primary_data = runner_settings(
            files, runner.data, (runner, primary), runner_template, repository, args.yes, args.replace,
        )
        check_branch()
        for snapshot in snapshots:
            snapshot.verify()
        missing = missing_private_directories(files.root)
        if missing:
            original_mask = os.umask(0o077)
            try:
                for path in missing:
                    path.mkdir(mode=0o700)
                    created.append(path)
                    # Linux may inherit setgid from the parent.
                    with directory(path) as fd:
                        os.fchmod(fd, 0o700)
            finally:
                os.umask(original_mask)
        write_policy(public, policy, written)
        runner.write(main_data, written)
        primary.write(primary_data, written)
        config.write(data, written)
        if profile.raw is None:
            profile.write(profile_template, written)
            print("Edit the three profile prompts and remove the template placeholders, then re-run.")
            print("Open a PR for the policy. Automation waits for it on the default branch.")
            return
        print("Keep setup output private.")
        publish_apps(apps, snapshots, data, policy, check_branch, written)
        handover(config.path)


def main(argv=None):
    parser = UsageParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=Path, default=Path("."))
    parser.add_argument("--private-dir", type=Path, default=Path("~/.config/agentic-delivery"))
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--paste", action="store_true")
    args = parser.parse_args(argv)
    written = []
    created = []
    try:
        run(args, written, created)
    except (Exception, KeyboardInterrupt) as error:
        reason = str(error) if isinstance(error, Refused) else "Setup could not complete. Check the local prerequisites."
        print(reason, file=sys.stderr)
        changes = "Wrote " + ", ".join(dict.fromkeys(written)) + "." if written else "No changes."
        if created:
            changes = "Created private folders. " + changes if written else "Created private folders; no files written."
        print(changes, file=sys.stderr)
        return 1
    if written:
        print("Wrote " + ", ".join(dict.fromkeys(written)) + ".")
    return 0


if __name__ == "__main__":
    sys.exit(main())
