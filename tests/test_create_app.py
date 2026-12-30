"""Exercise App setup with synthetic GitHub responses and private destinations."""

import base64
from concurrent.futures import ThreadPoolExecutor
import errno
from html import unescape
from io import BytesIO
import json
from pathlib import Path
import re
import socket
import stat
from types import SimpleNamespace
from urllib import error, parse, request

import pytest

from lifecycle import app_tokens, core, create_app as app
from test_app_permission_docs import INSTALL, LABELS, SCOPES, permissions_rows, table
from test_lifecycle_split_install import install_private_fields


ROOT = Path(__file__).resolve().parents[1]
PEM = "-----BEGIN PRIVATE " + "KEY-----\n" + "fixture\n" * 22
OAUTH_VALUE = "synthetic-oauth-value"
WEBHOOK_VALUE = "synthetic-webhook-value"


@pytest.fixture
def split(tmp_path):
    policy = core.read(ROOT / "templates/task-lifecycle.example.json")
    for field in install_private_fields():
        policy.pop(field, None)
    policy = json.loads(json.dumps(policy).replace("<OWNER>", "example")
                        .replace("<REPOSITORY>", "project").replace("<OWNER_LOGIN>", "fixture-owner"))
    settings = core.read(ROOT / "templates/app-auth.example.json")
    for name in ("policy_file", "runner_config", "primary_runner_config", "state_dir",
                 "repository_root", "worktree_root"):
        settings[name] = str(tmp_path / name)
    paths = {name: Path(settings[name]) for name in ("policy_file", "runner_config")}
    core.save(paths["policy_file"], policy)
    core.save(paths["runner_config"], {})
    private = tmp_path / "private.json"
    core.save(private, settings)
    return private, settings, paths


def github_response(role="runner", **changes):
    scope = app_tokens.permissions(role, fetch_enabled=(role == "runner"))
    return {
        "id": 17 if role == "runner" else 19, "slug": "fixture-" + role,
        "owner": {"login": "EXAMPLE"}, "permissions": {**scope, "metadata": "read", "deployments": "none"},
        "pem": PEM, "client_" + "secret": OAUTH_VALUE, "webhook_" + "secret": WEBHOOK_VALUE,
        **changes,
    }


@pytest.mark.parametrize(("role", "integration", "upgrade", "modes"), [
    ("product", {}, None, ("Default",)),
    ("product", {"enabled": True, "smoke_reporting": True}, {}, ("Default",)),
    ("runner", {}, None, ("Default", "fetch_enabled")),
    ("runner", {"enabled": True}, None, ("Default", "fetch_enabled", "integration_enabled")),
    ("runner", {"enabled": True, "smoke_reporting": True}, None,
     ("Default", "fetch_enabled", "integration_enabled", "status_only")),
    ("runner", {"enabled": False, "smoke_reporting": True}, None, ("Default", "fetch_enabled")),
    ("runner", {}, {}, ("Default", "fetch_enabled", "status_only")),
    ("runner", {}, {"framework_repository": "example/other"}, ("Default", "fetch_enabled")),
])
def test_manifest_matches_install_table(split, role, integration, upgrade, modes):
    private, settings, paths = split
    if upgrade is not None:
        core.save(private, {**settings, "upgrade": upgrade})
    core.save(paths["runner_config"], {"integration": integration})
    repo, perms = app.configuration(private, role)
    rows = permissions_rows(table(INSTALL))
    expected = {}
    for name, labels in zip(SCOPES, zip(*(rows[role, mode] for mode in modes))):
        if LABELS["write"] in labels:
            expected[name] = "write"
        elif LABELS["read"] in labels:
            expected[name] = "read"
    url = "https://github.com/example/project"
    redirect = "http://127.0.0.1:1234/fixture"
    assert app.manifest(repo, "fixture-app", perms, redirect) == {
        "name": "fixture-app", "url": url, "redirect_url": redirect,
        "public": False, "request_oauth_on_install": False, "default_events": [],
        "default_permissions": expected, "hook_attributes": {"url": url, "active": False},
    }


@pytest.mark.parametrize(("case", "reason"), [
    ("app_auth", "already has App authentication"),
    ("repository", "valid policy"),
    ("policy_file", "valid policy"),
    ("runner_config", "valid policy"),
    ("private", "valid policy"),
    ("platform", "requires macOS or Linux"),
    ("role", "Invalid arguments"),
    ("name", "simple App name"),
    ("long_name", "at most 34"),
    ("account", "simple Keychain"),
])
def test_preflight_refuses_before_github(split, monkeypatch, capsys, case, reason):
    private, settings, paths = split
    args = ["--config", str(private), "--role", "runner"]
    monkeypatch.setattr(app.sys, "platform", "darwin")
    monkeypatch.setattr(app.request, "build_opener", lambda *a: pytest.fail("unexpected GitHub access"))
    if case == "app_auth":
        settings["app_auth"]["runner"] = {"app_id": 1, "keychain_service": "item", "keychain_account": "item"}
        core.save(private, settings)
    elif case == "repository":
        core.save(paths["policy_file"], {"repository": "<OWNER>/<REPOSITORY>"})
    elif case in paths:
        paths[case].unlink()
    elif case == "private":
        private.write_text("{", encoding="utf-8")
    elif case == "platform":
        monkeypatch.setattr(app.sys, "platform", "win32")
    elif case == "role":
        args[-1] = "other"
    elif case == "name":
        args += ["--name", "in valid"]
    elif case == "long_name":
        args += ["--name", "a" * 35]
    else:
        args += ["--keychain-account=-outside"]
    if case == "role":
        with pytest.raises(SystemExit, match="1"):
            app.main(args)
    else:
        assert app.main(args) == 1
    assert reason in capsys.readouterr().err


def test_default_name_leaves_room_for_role_and_random_suffix():
    name = app.app_name("example/" + "x" * 80, "product")
    assert len(name) == 34
    assert re.fullmatch(r"x+-product-[a-z0-9]{6}", name)


class FakeGithub:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def open(self, req, timeout):
        assert req.get_header("Authorization") is None
        assert req.full_url.startswith("https://api.github.com/")
        assert timeout == 30
        self.calls.append((req.get_method(), req.full_url))
        result = next(self.replies)
        if isinstance(result, BaseException):
            raise result
        return BytesIO(json.dumps(result).encode())


@pytest.mark.parametrize(("kind", "path"), [
    ("User", "/settings/apps/new"), ("Organization", "/organizations/example/settings/apps/new"),
])
def test_correct_form_target(kind, path):
    opener = FakeGithub([{"type": kind}])
    assert app.form_action(opener, "example", "fixture") == f"https://github.com{path}?state=fixture"
    assert opener.calls == [("GET", "https://api.github.com/users/example")]


def test_unknown_owner_stops_before_app_creation(monkeypatch):
    monkeypatch.setattr(app, "Loopback", lambda *a: pytest.fail("opened listener"))
    with pytest.raises(app.Refused, match="account type"):
        app.receive_code(SimpleNamespace(paste=False), FakeGithub([{"type": "Bot"}]),
                         "example", "example/project", "fixture", {})


def page_state(page):
    action = unescape(re.search(r'action="([^"]+)"', page)[1])
    return parse.parse_qs(parse.urlsplit(action).query)["state"][0]


def test_listener_checks_host_path_state_and_is_single_use(monkeypatch, capsys):
    args = SimpleNamespace(paste=False)
    opener = FakeGithub([{"type": "User"}])
    http = request.build_opener(request.ProxyHandler({}))
    # Hosted macOS workers share CPUs with other test processes. The separate
    # deadline test covers expiry, so allow this client time to get scheduled.
    monkeypatch.setattr(app, "BROWSER_WAIT", 60)
    request_timeout = 15
    events = {}

    def browser(redirect):
        events["redirect"] = redirect
        events["response"] = thread.submit(requests, redirect)

    def requests(redirect):
        with http.open(redirect, timeout=request_timeout) as page:
            html = page.read().decode()
            assert 'name="manifest"' in html and 'id="create"' in html
            assert "Continue to GitHub" in html and ".submit()" in html
            assert page.headers["Referrer-Policy"] == "no-referrer"
        state = page_state(html)
        valid = f"{redirect}?code=fixture-code&state={state}"
        route = parse.urlsplit(redirect).path
        attempts = [
            request.Request(valid, headers={"Host": "wrong.invalid"}),
            request.Request(valid.replace("?", "-different?", 1)),
            request.Request(valid + "wrong"),
            request.Request(valid + "&code=another"),
            request.Request(valid.replace(route, "/" + route, 1)),
        ]
        for attempt in attempts:
            with pytest.raises(error.HTTPError) as denied:
                http.open(attempt, timeout=request_timeout)
            with denied.value as response:
                assert response.code == 400
                assert b"fixture-code" not in response.read()
        with http.open(valid, timeout=request_timeout) as page:
            body = page.read()
            assert b"history.replaceState" in body and b"fixture-code" not in body
            assert page.headers["Referrer-Policy"] == "no-referrer"
        return valid

    monkeypatch.setattr(app.webbrowser, "open", browser)
    with ThreadPoolExecutor(1) as thread:
        try:
            code = app.receive_code(args, opener, "example", "example/project", "fixture", {})
        finally:
            # A browser-side assertion or socket failure should surface in CI.
            if "response" in events:
                valid = events["response"].result(timeout=request_timeout)
    assert code == "fixture-code"
    with pytest.raises(error.URLError):
        http.open(valid, timeout=1)
    captured = capsys.readouterr()
    assert events["redirect"] in captured.out and "fixture-code" not in captured.out
    assert not captured.err


def test_callback_deadline_recovers_with_no_reply(monkeypatch):
    monkeypatch.setattr(app, "BROWSER_WAIT", 0.05)
    monkeypatch.setattr(app.webbrowser, "open", lambda _: False)
    with pytest.raises(app.Refused, match="Timed out.*Credentials.*New key"):
        app.receive_code(SimpleNamespace(paste=False), FakeGithub([{"type": "Organization"}]),
                         "example", "example/project", "fixture", {})


@pytest.mark.parametrize("valid_state", [True, False])
def test_paste_private_file_and_closed_port(tmp_path, monkeypatch, valid_state):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app.webbrowser, "open", lambda _: pytest.fail("opened browser"))
    opener = FakeGithub([{"type": "User"}])

    def paste(_):
        path, = tmp_path.glob("create-app-*.html")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        html = path.read_text()
        value = unescape(re.search(r'name="manifest" value="([^"]+)"', html)[1])
        redirect = json.loads(value)["redirect_url"]
        address = parse.urlsplit(redirect)
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection((address.hostname, address.port), timeout=1)
        state = page_state(html) if valid_state else "wrong"
        return f"{redirect}?state={state}&code=pasted"

    monkeypatch.setattr(app, "getpass", paste)
    args = SimpleNamespace(paste=True)
    if valid_state:
        assert app.receive_code(args, opener, "example", "example/project", "fixture", {}) == "pasted"
    else:
        with pytest.raises(app.Refused, match="did not match"):
            app.receive_code(args, opener, "example", "example/project", "fixture", {})
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("status", [404, 422, 503])
def test_http_error_has_manual_recovery_and_no_retry(monkeypatch, status):
    failure = error.HTTPError("https://api.github.com/", status, OAUTH_VALUE, {}, BytesIO(WEBHOOK_VALUE.encode()))
    opener = FakeGithub([failure])
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("offered HTTP retry"))
    with pytest.raises(app.Refused, match="Credentials → Key pairs → New key") as captured:
        app.exchange(opener, "fixture-code")
    assert ("cannot be reused" in str(captured.value)) == (status in (404, 422))
    assert len(opener.calls) == 1
    assert OAUTH_VALUE not in str(captured.value) and WEBHOOK_VALUE not in str(captured.value)


@pytest.mark.parametrize("second_succeeds", [True, False])
def test_transport_retries_only_same_exchange_once(monkeypatch, second_succeeds):
    opener = FakeGithub([error.URLError("offline"), {"ok": True} if second_succeeds else TimeoutError()])
    prompts = []
    monkeypatch.setattr("builtins.input", lambda message: prompts.append(message) or "y")
    if second_succeeds:
        assert app.exchange(opener, "fixture-code") == {"ok": True}
    else:
        with pytest.raises(app.Refused, match="exchange connection failed"):
            app.exchange(opener, "fixture-code")
    assert opener.calls == [("POST", "https://api.github.com/app-manifests/fixture-code/conversions")] * 2
    assert len(prompts) == 1


@pytest.fixture
def mac_keychain(monkeypatch):
    monkeypatch.setattr(app.sys, "platform", "darwin")
    items = {}

    def run(args, **kwargs):
        assert args[0] == "/usr/bin/security" and kwargs["timeout"] == 30
        if args[1] == "find-generic-password":
            assert kwargs["capture_output"]
            item = (args[3], args[5])
            if args[-1] == "-w":
                assert kwargs["check"] and len(args) == 7
                return SimpleNamespace(stdout=items[item] + b"\n")
            assert len(args) == 6
            status = items["preflight"] if "preflight" in items else (0 if item in items else 44)
            return SimpleNamespace(returncode=status, stderr=b"", stdout=b"")
        assert args == ["/usr/bin/security", "-q", "-i"]
        command, opt_s, service, opt_a, account, opt_w, encoded = kwargs["input"].split()
        assert (command, opt_s, opt_a, opt_w) == (b"add-generic-password", b"-s", b"-a", b"-w")
        assert base64.b64decode(encoded) == PEM.encode()
        item = (service.decode(), account.decode())
        assert item not in items
        items[item] = encoded
        return SimpleNamespace(returncode=0, stderr=b"", stdout=b"")

    monkeypatch.setattr(app_tokens.subprocess, "run", run)
    return items


def test_both_handover_records_populate_fresh_templates(split, mac_keychain, monkeypatch, capsys):
    private, settings, paths = split
    original = private.read_bytes(), paths["policy_file"].read_bytes()
    monkeypatch.setattr(app, "receive_code", lambda *args: "fixture-code")
    policy = original[1].decode()
    for role in ("product", "runner"):
        opener = FakeGithub([github_response(role)])
        monkeypatch.setattr(app.request, "build_opener", lambda *_: opener)
        assert app.main(["--config", str(private), "--role", role, "--name", f"fixture-{role}"]) == 0
        captured = capsys.readouterr()
        assert not captured.err
        output = captured.out
        for value in (PEM, base64.b64encode(PEM.encode()).decode(), OAUTH_VALUE, WEBHOOK_VALUE, "fixture-code"):
            assert value not in output
        private_line = next(line for line in output.splitlines() if line.startswith(f"Private app_auth.{role}: "))
        settings["app_auth"][role] = json.loads(private_line.split(": ", 1)[1])
        assert (f"fixture-{role}", f"fixture-{role}") in mac_keychain
        actor = next(line for line in output.splitlines() if line.startswith(f"Public actors.{role}: "))
        login = actor.split(": ", 1)[1]
        policy = policy.replace(f"<{role.upper()}_BOT_LOGIN>", login)
        assert f"https://github.com/apps/fixture-{role}/installations/new" in output
        assert "Only select repositories" in output and "lifecycle/doctor.py" in output
    assert (private.read_bytes(), paths["policy_file"].read_bytes()) == original
    core.save(private, settings)
    paths["policy_file"].write_text(policy)
    loaded = core.load_config(private)
    assert loaded["actors"]["runner"] == "fixture-runner[bot]"
    assert loaded["identity_roles"]["fixture-product[bot]"] == ["product"]
    assert loaded["app_auth"] == settings["app_auth"]


@pytest.mark.parametrize(("status", "message"), [(0, "already exists"), (1, "Keychain is unlocked")])
def test_keychain_preflight_refuses_existing_item_and_other_errors(mac_keychain, status, message):
    mac_keychain["preflight"] = status
    with pytest.raises(app.Refused, match=message):
        app.check_destination({"keychain_service": "fixture", "keychain_account": "fixture"})


@pytest.mark.parametrize("changes", [
    {"owner": {"login": "other"}}, {"permissions": {"issues": "write"}},
    {"permissions": {"issues": "write", "contents": "read", "metadata": "write"}},
    {"id": True}, {"id": 0}, {"slug": "bad/slug"}, {"pem": "too-short"},
])
def test_bad_conversion_cannot_store_credentials(split, mac_keychain, monkeypatch, capsys, changes):
    private, _, _ = split
    monkeypatch.setattr(app, "receive_code", lambda *args: "fixture-code")
    monkeypatch.setattr(app.request, "build_opener", lambda *_: FakeGithub([github_response(**changes)]))
    assert app.main(["--config", str(private), "--role", "runner"]) == 1
    assert mac_keychain == {}
    output = capsys.readouterr()
    assert not output.out and "unexpected App credentials" in output.err
    for value in (PEM, OAUTH_VALUE, WEBHOOK_VALUE, "fixture-code"):
        assert value not in output.err


@pytest.fixture
def linux_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(app.sys, "platform", "linux")
    monkeypatch.setattr(app_tokens, "_key_directory", lambda fd: None)
    monkeypatch.setattr(app_tokens, "_key_mount", lambda fd: None)

    def no_acl(fd, name):
        assert isinstance(fd, int) and name == "system.posix_acl_access"
        raise OSError(errno.ENODATA, "synthetic")

    monkeypatch.setattr(app_tokens.os, "getxattr", no_acl, raising=False)
    return tmp_path.resolve()


def test_linux_creates_only_leaf_folder_and_reads_key(linux_keys):
    key = linux_keys / "new-folder" / "fixture.pem"
    location = {"key_file": str(key)}
    app.check_destination(location)
    assert not key.parent.exists()
    app.store_key(location, PEM.encode())
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700
    assert app_tokens.file_pem(location) == PEM.encode()
    with pytest.raises(app.Refused, match="already exists"):
        app.check_destination(location)


@pytest.mark.parametrize("case", ["nested", "symlink", "existing", "folder", "mount"])
def test_linux_preflight_refuses_unsafe_path(linux_keys, monkeypatch, case):
    if case == "nested":
        key = linux_keys / "missing" / "another" / "fixture.pem"
    elif case == "symlink":
        link = linux_keys / "link"
        link.symlink_to(linux_keys, target_is_directory=True)
        key = link / "fixture.pem"
    elif case == "existing":
        key = linux_keys / "fixture.pem"
        key.symlink_to(linux_keys / "missing")
    else:
        def fail(_):
            raise app_tokens.AuthenticationError("synthetic")
        monkeypatch.setattr(app_tokens, "_key_directory" if case == "folder" else "_key_mount", fail)
        key = linux_keys / "fixture.pem"
    with pytest.raises(app.Refused, match="protected Linux parent folder|key file already exists"):
        app.check_destination({"key_file": str(key)})


@pytest.mark.parametrize("stage", ["sync", "readback"])
def test_linux_incomplete_key_is_removed(linux_keys, monkeypatch, stage):
    key = linux_keys / "fixture.pem"

    def fail(_):
        raise OSError(PEM)
    if stage == "sync":
        monkeypatch.setattr(app.os, "fsync", fail)
    else:
        monkeypatch.setattr(app_tokens, "file_pem", lambda _: b"other")
    with pytest.raises(app.Refused, match="Key storage could not be verified") as captured:
        app.store_key({"key_file": str(key)}, PEM.encode())
    assert PEM not in str(captured.value)
    assert not key.exists()


def test_release_mapping_is_private_only():
    entries = core.read(ROOT / "release-files.json")["entries"]
    matches = [item for item in entries if item["source"] == "lifecycle/create_app.py"]
    item, = matches
    assert item["kind"] == "private" and item["destination"] == item["source"]


@pytest.mark.parametrize(('code', 'headers', 'expected'), [
    (429, {}, 'RATE_LIMITED'), (403, {'X-RateLimit-Remaining': '0'}, 'RATE_LIMITED'),
    (403, {'Retry-After': '1'}, 'RATE_LIMITED'), (403, {}, 'OWNER_TYPE'),
    (403, None, 'OWNER_TYPE'),
])
def test_owner_http_causes(code, headers, expected):
    from urllib.error import HTTPError

    class NoRead(BytesIO):
        def read(self, *args):
            pytest.fail('read error body')

    body = NoRead(b'private')
    failure = HTTPError('https://api.github.com', code, 'private', headers, body)
    with pytest.raises(app.Refused) as caught:
        app.form_action(FakeGithub([failure]), 'example', 'fixture')
    assert str(caught.value) == getattr(app, expected)
    assert body.closed


@pytest.mark.parametrize('kind', ['certificate', 'url', 'timeout', 'disconnect', 'bad'])
def test_owner_other_causes(kind):
    import ssl
    from http.client import RemoteDisconnected
    from urllib.error import URLError

    failure, expected = {
        'certificate': (URLError(ssl.SSLCertVerificationError()), app.CERTIFICATE),
        'url': (URLError('private'), app.UNREACHABLE),
        'timeout': (TimeoutError(), app.UNREACHABLE),
        'disconnect': (RemoteDisconnected(), app.UNREACHABLE),
        'bad': ({'type': 'Bot'}, app.OWNER_TYPE),
    }[kind]
    opener = FakeGithub([failure])
    with pytest.raises(app.Refused) as caught:
        app.form_action(opener, 'example', 'fixture')
    assert str(caught.value) == expected
    assert len(opener.calls) == 1
    assert app.RECOVERY not in str(caught.value)


def test_refusals_only_use_fixed_text():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(app))
    allowed = {'RECOVERY', 'DESTINATION', 'KEYCHAIN', 'OWNER_TYPE', 'RATE_LIMITED',
               'CERTIFICATE', 'UNREACHABLE'}

    def fixed(node, function):
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str)
        if isinstance(node, ast.Name):
            return node.id in allowed or (function == 'exchange' and node.id == 'reason')
        if isinstance(node, ast.IfExp):
            return fixed(node.body, function) and fixed(node.orelse, function)
        if isinstance(node, ast.JoinedStr):
            return all(fixed(part, function) for part in node.values)
        if isinstance(node, ast.FormattedValue):
            return fixed(node.value, function) and node.format_spec is None
        return False

    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'Refused':
                assert len(node.args) == 1 and fixed(node.args[0], function.name)
            if function.name == 'exchange' and isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == 'reason' for t in node.targets):
                    assert isinstance(node.value, ast.IfExp)
                    assert all(isinstance(v, ast.Constant) and isinstance(v.value, str)
                               for v in (node.value.body, node.value.orelse))
