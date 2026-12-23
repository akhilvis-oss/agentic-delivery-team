"""Create one GitHub App and store its key from an owner-run private export."""

import argparse
import base64
from contextlib import contextmanager
from getpass import GetPassWarning, getpass
from html import escape
from http import client, server
import json
import os
from pathlib import Path
import re
import secrets
import signal
import ssl
import string
import subprocess
import sys
from urllib import error, parse, request
import warnings
import webbrowser

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if sys.platform in {"darwin", "linux"}:
    import pwd

    from lifecycle import app_tokens, core


BROWSER_WAIT = 15 * 60
NAME = r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,199}"
CODE = r"[A-Za-z0-9_-]{1,256}"
RECOVERY = (
    "If the App exists, open Credentials → Key pairs → New key and follow the manual "
    "setup in INSTALL.md, or delete the App and start again."
)
DESTINATION = "Choose a new key file with a protected Linux parent folder."
KEYCHAIN = "Choose a new Keychain item and check that your Keychain is unlocked."

OWNER_TYPE = "Could not verify the GitHub repository owner's account type."
RATE_LIMITED = "GitHub's rate limit was reached. Wait for the reset (up to an hour) or use another network, then re-run."
CERTIFICATE = "This Python cannot verify GitHub's certificate. Re-run with a Python that can; see INSTALL.md#python-certificates."
UNREACHABLE = "Could not reach api.github.com from this Python. Check the network, VPN or proxy, then re-run."


class Refused(Exception):
    """An error with a fixed message safe to display."""


class CallbackTimeout(BaseException):
    """Interrupt even a partial HTTP request or a paste that is still waiting."""


class UsageParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, "Invalid arguments. Run create_app.py --help.\n")


def configuration(path, role):
    try:
        private = core.read(path)
        policy_path = Path(private["policy_file"])
        if not policy_path.is_absolute():
            raise ValueError
        policy = core.read(policy_path)
        runner = core.read(private["runner_config"])
        repository = policy["repository"]
        if (not re.fullmatch(r"[\w.-]+/[\w.-]+", repository)
                or any(part in {".", ".."} for part in repository.split("/"))):
            raise ValueError
        integration = runner.get("integration", {})
        enabled = integration.get("enabled", False)
        smoke_reporting = integration.get("smoke_reporting", False)
        auth = private.get("app_auth", {})
        if (type(enabled) is not bool or type(smoke_reporting) is not bool
                or not isinstance(auth, dict)
                or ("upgrade" in private and not isinstance(private["upgrade"], dict))):
            raise ValueError
    except (OSError, TypeError, KeyError, ValueError, AttributeError, RecursionError):
        raise Refused("Read a private config with a valid policy, repository and runner config.") from None

    try:
        app_tokens.validate(auth.get(role), role)
    except app_tokens.AuthenticationError:
        pass
    else:
        raise Refused("This role already has App authentication settings.")

    scopes = [app_tokens.permissions(role)]
    if role == "runner":
        scopes.append(app_tokens.permissions(role, fetch_enabled=True))
        if enabled:
            scopes.append(app_tokens.permissions(role, integration_enabled=True))
        own_smoke = "upgrade" in private and "framework_repository" not in private["upgrade"]
        if (enabled and smoke_reporting) or own_smoke:
            scopes.append(app_tokens.permissions(role, status_only=True))
    permissions = {}
    for scope in scopes:
        for name, level in scope.items():
            if permissions.get(name) != "write":
                permissions[name] = level
    return repository, permissions


def app_name(repository, role):
    suffix = f"-{role}-" + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(6))
    return repository.split("/")[1][:34 - len(suffix)] + suffix


def locations(args, repository):
    name = args.name if args.name is not None else app_name(repository, args.role)
    if not re.fullmatch(NAME, name) or len(name) > 34:
        raise Refused("Choose a simple App name of at most 34 characters.")
    if sys.platform == "darwin":
        if args.key_file is not None:
            raise Refused("Use Keychain options on macOS.")
        service = args.keychain_service if args.keychain_service is not None else name
        account = args.keychain_account if args.keychain_account is not None else name
        if not all(re.fullmatch(NAME, value) for value in (service, account)):
            raise Refused("Choose simple Keychain service and account names.")
        return name, {"keychain_service": service, "keychain_account": account}
    if args.keychain_service is not None or args.keychain_account is not None:
        raise Refused("Use --key-file on Linux.")
    key = {"key_file": args.key_file}
    try:
        app_tokens.validate({"app_id": 1, **key}, args.role)
    except app_tokens.AuthenticationError:
        raise Refused(DESTINATION) from None
    return name, key


@contextmanager
def key_parent(path, *, create):
    *folders, leaf = path.split("/")[1:]
    if any(part in {"", ".", ".."} for part in (*folders, leaf)):
        raise Refused(DESTINATION)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        app_tokens._key_directory(fd)
        for index, folder in enumerate(folders):
            try:
                child = os.open(folder, flags, dir_fd=fd)
            except FileNotFoundError:
                if index != len(folders) - 1:
                    raise
                app_tokens._key_mount(fd)
                if not create:
                    yield None, leaf
                    return
                os.mkdir(folder, 0o700, dir_fd=fd)
                child = os.open(folder, flags, dir_fd=fd)
                try:
                    os.fchmod(child, 0o700)
                except OSError:
                    os.close(child)
                    raise
            os.close(fd)
            fd = child
            app_tokens._key_directory(fd)
        app_tokens._key_mount(fd)
        yield fd, leaf
    finally:
        os.close(fd)


def security(args, **kwargs):
    return subprocess.run(
        ["/usr/bin/security", *args], capture_output=True, timeout=30,
        env={"PATH": "/usr/bin:/bin", "HOME": pwd.getpwuid(os.getuid()).pw_dir},
        **kwargs,
    )


def check_destination(location):
    if "key_file" in location:
        try:
            with key_parent(location["key_file"], create=False) as (parent, leaf):
                if parent is None:
                    return
                try:
                    os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    return
        except (OSError, UnicodeError, app_tokens.AuthenticationError):
            raise Refused(DESTINATION) from None
        raise Refused("The key file already exists.")
    try:
        found = security(["find-generic-password", "-s", location["keychain_service"],
                          "-a", location["keychain_account"]])
    except (OSError, KeyError, subprocess.SubprocessError):
        raise Refused(KEYCHAIN) from None
    if found.returncode == 0:
        raise Refused("The Keychain item already exists.")
    if found.returncode != 44:
        raise Refused(KEYCHAIN)


def github(opener, method, route):
    call = request.Request(
        "https://api.github.com" + route, method=method,
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
    )
    with opener.open(call, timeout=30) as response:
        body = response.read(1048577)
    if len(body) > 1048576:
        raise ValueError
    return json.loads(body)


def form_action(opener, owner, state):
    encoded = parse.quote(owner, safe="")
    try:
        kind = github(opener, "GET", f"/users/{encoded}").get("type")
    except error.HTTPError as failure:
        failure.close()
        if failure.code == 429 or (failure.code == 403 and failure.headers is not None and (
            failure.headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in failure.headers
        )):
            raise Refused(RATE_LIMITED) from None
        raise Refused(OWNER_TYPE) from None
    except error.URLError as failure:
        raise Refused(CERTIFICATE if isinstance(failure.reason, ssl.SSLCertVerificationError)
                      else UNREACHABLE) from None
    except OSError:
        raise Refused(UNREACHABLE) from None
    except (client.HTTPException, ValueError, AttributeError, RecursionError):
        raise Refused(OWNER_TYPE) from None
    if kind == "User":
        path = "/settings/apps/new"
    elif kind == "Organization":
        path = f"/organizations/{encoded}/settings/apps/new"
    else:
        raise Refused(OWNER_TYPE)
    return f"https://github.com{path}?state={state}"


def manifest(repository, name, permissions, redirect):
    url = "https://github.com/" + parse.quote(repository)
    return {
        "name": name, "url": url, "redirect_url": redirect,
        "public": False, "request_oauth_on_install": False,
        "hook_attributes": {"url": url, "active": False},
        "default_events": [], "default_permissions": permissions,
    }


def form(action, data):
    return (
        '<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
        '<title>Create GitHub App</title>'
        f'<form id="create" method="post" action="{escape(action, quote=True)}">'
        f'<input type="hidden" name="manifest" value="{escape(json.dumps(data), quote=True)}">'
        '<button type="submit">Continue to GitHub</button></form>'
        '<script>document.getElementById("create").submit()</script>'
    )


def callback(url, redirect, state):
    try:
        if len(url) > 4096 or not url.startswith(redirect + "?"):
            return None
        received = parse.urlsplit(url)
        if received.fragment:
            return None
        fields = parse.parse_qs(received.query, strict_parsing=True, max_num_fields=2)
        if set(fields) != {"code", "state"}:
            return None
        code, = fields["code"]
        supplied, = fields["state"]
        if re.fullmatch(CODE, code) and secrets.compare_digest(supplied.encode(), state.encode()):
            return code
    except (ValueError, UnicodeError):
        pass
    return None


class Loopback(server.HTTPServer):
    def handle_error(self, request, client_address):
        # Errors may include request data. Keep the listener quiet.
        pass


class Page(server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.reply(code, "Request refused.")

    def reply(self, status, html):
        page = html.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(page)
        self.wfile.flush()

    def do_GET(self):
        hosts = self.headers.get_all("Host")
        local = self.server
        if (hosts != [local.host] or local.code is not None
                or self.requestline.split()[1] != self.path):
            self.send_error(400)
            return
        if self.path == local.route:
            self.reply(200, local.form)
            return
        code = callback("http://" + local.host + self.path, local.redirect, local.state)
        if code is None:
            self.send_error(400)
            return
        self.reply(200, '<!doctype html><meta charset="utf-8">'
                        '<script>history.replaceState(null,"",location.pathname)</script>'
                        'GitHub replied. Return to the terminal.')
        local.code = code


def callback_deadline(signum, frame):
    raise CallbackTimeout


def receive_code(args, opener, owner, repository, name, permissions):
    route = "/" + secrets.token_urlsafe(24)
    state = secrets.token_urlsafe(32)
    action = form_action(opener, owner, state)
    old_handler = signal.signal(signal.SIGALRM, callback_deadline)
    signal.setitimer(signal.ITIMER_REAL, BROWSER_WAIT)
    try:
        with Loopback(("127.0.0.1", 0), Page) as local:
            local.host = f"127.0.0.1:{local.server_port}"
            local.redirect = f"http://{local.host}{route}"
            local.route, local.state, local.code = route, state, None
            local.form = form(action, manifest(repository, name, permissions, local.redirect))
            if not args.paste:
                print(f"Open {local.redirect}", flush=True)
                try:
                    webbrowser.open(local.redirect)
                except (OSError, webbrowser.Error):
                    pass
                while local.code is None:
                    local.handle_request()
                return local.code
        # The socket is closed before presenting the paste form.
        return paste_code(local.form, local.redirect, state)
    except CallbackTimeout:
        raise Refused(f"Timed out waiting for GitHub. {RECOVERY}") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)


def paste_code(html, redirect, state):
    path = Path("create-app-" + secrets.token_hex(12) + ".html")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as output:
        try:
            os.fchmod(output.fileno(), 0o600)
            output.write(html)
            output.flush()
            print(f"Open {path} in a browser and create the App.", flush=True)
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                try:
                    url = getpass("Paste the localhost address that failed to load (hidden): ").strip()
                except GetPassWarning:
                    raise Refused(f"A private terminal is required for the callback. {RECOVERY}") from None
            code = callback(url, redirect, state)
            if code is None:
                raise Refused(f"The pasted GitHub callback did not match. {RECOVERY}")
            return code
        finally:
            path.unlink()


def exchange(opener, code):
    route = f"/app-manifests/{code}/conversions"
    for attempt in range(2):
        try:
            return github(opener, "POST", route)
        except error.HTTPError as failure:
            failure.close()
            reason = ("The GitHub code cannot be reused." if failure.code in (404, 422)
                      else "GitHub refused the exchange.")
            raise Refused(f"{reason} {RECOVERY}") from None
        except (OSError, client.HTTPException):
            if attempt == 0 and input("Connection failed. Retry the same exchange once? [y/N] ").lower() == "y":
                continue
            raise Refused(f"GitHub exchange connection failed. {RECOVERY}") from None
        except (ValueError, RecursionError):
            raise Refused(f"GitHub returned an invalid exchange reply. {RECOVERY}") from None


def credentials(response, owner, permissions):
    try:
        if not isinstance(response["permissions"], dict):
            raise ValueError
        granted = response["permissions"].copy()
        if granted.get("metadata") == "read":
            del granted["metadata"]
        granted = {name: access for name, access in granted.items() if access != "none"}
        app_id, slug = response["id"], response["slug"]
        pem = response["pem"].encode("utf-8")
        if (response["owner"]["login"].casefold() != owner.casefold() or granted != permissions
                or type(app_id) is not int or app_id < 1 or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug)
                or not 128 <= len(pem) <= 16384 or b"PRIVATE " + b"KEY-----" not in pem):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Refused(f"GitHub returned unexpected App credentials. {RECOVERY}") from None
    return app_id, slug, pem


def store_file(location, pem):
    with key_parent(location["key_file"], create=True) as (parent, leaf):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(leaf, flags, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as output:
            created = os.fstat(fd)
            try:
                os.fchmod(fd, 0o600)
                output.write(pem)
                output.flush()
                os.fsync(fd)
                if app_tokens.file_pem(location) != pem:
                    raise Refused("Key file read-back did not match.")
            except BaseException:
                try:
                    current = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                    if os.path.samestat(created, current):
                        os.unlink(leaf, dir_fd=parent)
                except FileNotFoundError:
                    pass
                raise


def store_key(location, pem):
    try:
        if "key_file" in location:
            store_file(location, pem)
        else:
            command = (f'add-generic-password -s {location["keychain_service"]} '
                       f'-a {location["keychain_account"]} -w ').encode() + base64.b64encode(pem) + b"\n"
            if len(command) >= 4096:
                raise Refused("The key is too large for the Keychain command.")
            result = security(["-q", "-i"], input=command)
            if result.returncode or result.stderr or app_tokens.keychain_pem(location) != pem:
                raise Refused("Keychain write or read-back failed.")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, app_tokens.AuthenticationError, Refused):
        raise Refused(f"Key storage could not be verified. {RECOVERY}") from None


def handover(role, location, app_id, slug, repository):
    settings = json.dumps({"app_id": app_id, **location})
    login = f"{slug}[bot]"
    print("Keep these terminal hand-over details private. Paste only the actor mapping into public policy.")
    print(f"Private app_auth.{role}: {settings}")
    print(f"Public actors.{role}: {login}")
    print(f"Public identity_roles: replace <{role.upper()}_BOT_LOGIN> with {login}")
    print(f"Install https://github.com/apps/{slug}/installations/new")
    print(f"Choose Only select repositories and pick {repository}.")
    print("After both Apps are created, installed and configured, run the Doctor:")
    print('python3 -I -B "$EXPORT/lifecycle/doctor.py" --config "$PRIVATE_CONFIG"')


def create(args, *, show_handover=False):
    """Create one App and return its ID, slug, and private key reference."""
    if sys.platform not in {"darwin", "linux"}:
        raise Refused("App setup requires macOS or Linux.")
    repository, permissions = configuration(args.config, args.role)
    name, location = locations(args, repository)
    check_destination(location)
    owner = repository.split("/")[0]
    opener = request.build_opener(app_tokens.NoRedirect)
    code = receive_code(args, opener, owner, repository, name, permissions)
    app_id, slug, pem = credentials(exchange(opener, code), owner, permissions)
    store_key(location, pem)
    if show_handover:
        handover(args.role, location, app_id, slug, repository)
    return app_id, slug, location


def main(argv=None):
    parser = UsageParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--role", choices=("product", "runner"), required=True)
    parser.add_argument("--name")
    parser.add_argument("--key-file")
    parser.add_argument("--keychain-service")
    parser.add_argument("--keychain-account")
    parser.add_argument("--paste", action="store_true")
    args = parser.parse_args(argv)
    try:
        create(args, show_handover=True)
    except Refused as failure:
        print(f"App setup refused. {failure}", file=sys.stderr)
        return 1
    except (OSError, EOFError, KeyboardInterrupt, ValueError):
        print(f"App setup interrupted. {RECOVERY}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
