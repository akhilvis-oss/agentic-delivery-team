"""Keep the install walkthrough aligned with the App token code."""

import base64
import inspect
from itertools import product
from pathlib import Path
import re
import subprocess
import sys

import pytest

from lifecycle import app_tokens


ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "INSTALL.md"
PLAYBOOK = ROOT / "starter-kit/docs/troubleshooting.md"
DIGEST = ROOT / "docs/v04-lifecycle-digest.md"
MODES = ("comments_only", "integration_enabled", "fetch_enabled", "status_only")
COLUMNS = ("App", "Token", "When", "Metadata", "Issues", "Contents", "Pull requests",
           "Checks", "Actions", "Commit statuses")
SCOPES = ("issues", "contents", "pull_requests", "checks", "actions", "statuses")
LABELS = {"write": "Read and write", "read": "Read-only", None: "No access"}
STALE = re.compile(
    r"\b(?:macOS first|uses? macOS|non-macOS templates|"
    r"This authentication mode requires macOS|No Python runtime dependency or key file is added|"
    r"other platforms need an equivalent key store)\b", re.I,
)


def table(path):
    text = path.read_bytes()
    found = re.findall(rb"(?ms)^<!-- app-permissions:start -->\n(.*?)^<!-- app-permissions:end -->$", text)
    assert len(found) == 1 and b" App permissions\n" in text
    return found[0]


def permissions_rows(block):
    heading, separator, *values = [
        tuple(cell.strip() for cell in row.strip("|").split("|"))
        for row in block.decode().splitlines()
    ]
    assert heading == COLUMNS and separator == ("---",) * len(COLUMNS)
    rows = {}
    for row in values:
        app, mode, when, metadata, *scopes = row
        key = (app.lower(), mode.strip("`"))
        assert key not in rows
        assert when and metadata == "Read-only" and len(scopes) == len(SCOPES)
        rows[key] = tuple(scopes)
    return rows


class ReachedAuthentication(Exception):
    """End the token path before key, signing or network operations."""


def prove_modes(block, monkeypatch):
    sig = inspect.signature(app_tokens.permissions)
    assert tuple(sig.parameters) == ("role", *MODES), "Document each new permissions keyword"
    rows = permissions_rows(block)
    verified_rows = set()
    mint = app_tokens.mint
    cfg = {
        "repository": "example/project",
        "actors": {"product": "example-product[bot]", "runner": "example-runner[bot]"},
        "app_auth": {role: {"app_id": 1} for role in ("product", "runner")},
    }

    def reached(*args, **kwargs):
        raise ReachedAuthentication()

    def accepted(function, role, options):
        try:
            function(cfg, role, **options)
        except ReachedAuthentication:
            return True
        except app_tokens.AuthenticationError:
            return False
        pytest.fail("Permission probe reached a real authentication path")

    with monkeypatch.context() as patch:
        patch.setattr(app_tokens, "_cache", {})
        patch.setattr(app_tokens, "mint", reached)
        for role in ("product", "runner"):
            for values in product((False, True), repeat=len(MODES)):
                options = dict(zip(MODES, values))
                patch.setattr(app_tokens, "validate", reached)
                valid = accepted(mint, role, options)
                patch.setattr(app_tokens, "validate", lambda *_: None)
                assert valid == accepted(app_tokens.get, role, options)
                if not valid:
                    continue
                granted = app_tokens.permissions(role, **options)
                assert set(granted) <= set(SCOPES)
                expected = tuple(LABELS[granted.get(scope)] for scope in SCOPES)
                enabled = [mode for mode, value in options.items() if value]
                if len(enabled) <= 1:
                    key = (role, enabled[0] if enabled else "Default")
                    assert rows[key] == expected, key
                    verified_rows.add(key)
                else:
                    assert any(app == role and row == expected for (app, _), row in rows.items())
    assert set(rows) == verified_rows


def test_permissions_table_matches_every_valid_app_mode(monkeypatch):
    prove_modes(table(INSTALL), monkeypatch)


def test_permissions_docs_reject_new_keyword(monkeypatch):
    def changed(role, *, comments_only=False, integration_enabled=False,
                fetch_enabled=False, status_only=False, another_mode=False):
        return {}

    monkeypatch.setattr(app_tokens, "permissions", changed)
    with pytest.raises(AssertionError, match="Document each new permissions keyword"):
        prove_modes(table(INSTALL), monkeypatch)


def test_permissions_docs_reject_widened_row(monkeypatch):
    block = table(INSTALL)
    before = b"| Runner | Default | Issue and label operations | Read-only | Read and write | No access |"
    assert block.count(before) == 1
    after = before.replace(b"| No access |", b"| Read and write |")
    with pytest.raises(AssertionError, match="Runner|runner"):
        prove_modes(block.replace(before, after), monkeypatch)


def test_permissions_copies_identical_and_digest_defers():
    assert table(INSTALL) == table(PLAYBOOK)
    digest = DIGEST.read_text()
    assert "../INSTALL.md#app-permissions" in digest
    assert not re.search(
        r"\b(?:Metadata|Issues|Contents|Pull requests|Checks|Actions|Commit statuses) "
        r"(?:read(?:-only| and write)?|write)\b", digest, re.I,
    )


def test_permission_troubleshooting_routes_to_table():
    text = PLAYBOOK.read_text()
    assert "permission named in the error" not in text
    assert "[App permissions table](#app-permissions)" in text
    assert re.search(r"^### macOS-only: Keychain\b", text, re.M)
    assert re.search(r"^### macOS-only: Terminal\b", text, re.M)


def test_platform_docs_drop_stale_claims():
    for path in (INSTALL, ROOT / "README.md", DIGEST, PLAYBOOK):
        assert not STALE.search(" ".join(path.read_text().split())), path.name
    assert not STALE.search("The Keychain source requires macOS.")
    assert "with full lifecycle support on both platforms" in (ROOT / "README.md").read_text()


@pytest.mark.parametrize("case", ["pass", "mismatch", "oversized"])
def test_documented_keychain_command_uses_stdin_and_checks_read_back(
    case, tmp_path, monkeypatch, capsys,
):
    install = INSTALL.read_text()
    snippet = re.search(r"(?ms)^#### Store the keys on macOS\n.*?<<'PY'\n(.*?)^PY$", install)
    assert snippet is not None
    pem = b"PRIVATE " + b"KEY-----\n" + b"x" * (3200 if case == "oversized" else 1700)
    download = tmp_path / "download.pem"
    download.write_bytes(pem)
    monkeypatch.setattr(sys, "argv", ["-", str(download), "example-key", "example-user"])
    calls = []

    def write(argv, *, input, check, stdout, stderr, timeout):
        assert argv == ["/usr/bin/security", "-q", "-i"]
        assert check and stdout == stderr == subprocess.DEVNULL and timeout == 30
        assert input.split()[-2:] == [b"-w", base64.b64encode(pem)]
        assert input.count(b"\n") == 1
        calls.append("write")

    def read_back(settings):
        assert settings == {"keychain_service": "example-key", "keychain_account": "example-user"}
        calls.append("read")
        return pem if case == "pass" else b"mismatch"

    monkeypatch.setattr(subprocess, "run", write)
    monkeypatch.setattr(app_tokens, "keychain_pem", read_back)
    code = compile(snippet[1], "INSTALL.md", "exec")
    if case == "pass":
        exec(code, {})
        assert calls == ["write", "read"]
        assert capsys.readouterr().out == "Keychain round trip: PASS\n"
    else:
        reason = "too long" if case == "oversized" else "did not match"
        with pytest.raises(SystemExit, match=reason):
            exec(code, {})
        assert calls == ([] if case == "oversized" else ["write", "read"])
        assert capsys.readouterr().out == ""
