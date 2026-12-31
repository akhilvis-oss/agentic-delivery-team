"""Shared test fixtures."""

import sys
from unittest.mock import Mock

import pytest


@pytest.fixture(autouse=True)
def guard_wait(monkeypatch):
    """Let tests finish a status change during the guard's wait without sleeping."""
    from lifecycle import core

    wait = Mock()
    monkeypatch.setattr(core, "_wait_for_status_change", wait)
    return wait


@pytest.fixture(autouse=True)
def clear_github_run_env(monkeypatch):
    """Use GitHub run settings only when a test sets its own."""
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT", raising=False)


@pytest.fixture(autouse=True)
def cancel_upgrade_timer():
    yield
    upgrade = sys.modules.get('lifecycle.upgrade')
    timer = getattr(upgrade, '_pending_timer', None)
    if timer is not None:
        timer.cancel()
        if timer.ident is not None:
            timer.join(timeout=2)
        upgrade._pending_timer = None


@pytest.fixture(autouse=True)
def clear_app_token_cache():
    tokens = sys.modules.get("lifecycle.app_tokens")
    if tokens is not None:
        tokens.clear_cache()
    yield
    tokens = sys.modules.get("lifecycle.app_tokens")
    if tokens is not None:
        tokens.clear_cache()


@pytest.fixture(autouse=True)
def build_boundary(monkeypatch, tmp_path):
    """Synthetic OS identities and env-only execution; never invoke real sudo.

    Config fixtures still opt in explicitly. Production validation, bundle handover,
    process sessions and cleanup execute normally against temporary repositories.
    """
    import os
    from types import SimpleNamespace
    from lifecycle import service
    from runner import task_runner

    modules = [task_runner]
    for module in list(sys.modules.values()):
        candidate = getattr(module, "runner", None)
        if getattr(candidate, "__file__", None) == task_runner.__file__:
            modules.append(candidate)
    originals = {}

    def patch(module):
        if id(module) in originals:
            return module
        originals[id(module)] = module.build_argv
        monkeypatch.setattr(module, "build_identity", lambda user: SimpleNamespace(
            pw_uid=os.getuid(), pw_gid=os.getgid()) if user == "fixture-build" else
            (_ for _ in ()).throw(KeyError(user)))
        monkeypatch.setattr(module, "key_identity", lambda: SimpleNamespace(
            pw_uid=os.getuid() + 100000, pw_dir=str(tmp_path / "synthetic-key-home")))
        monkeypatch.setattr(module, "build_groups", lambda user, identity: os.getgroups())

        def prefix(config, env, argv):
            assert config["build_user"] == "fixture-build", "unexpected privileged identity in test"
            return ["/usr/bin/env", "-i", *[k + "=" + v for k, v in sorted(env.items())], *argv]

        monkeypatch.setattr(module, "build_argv", prefix)
        return module

    for module in modules:
        patch(module)
    factory = service.runner_module
    monkeypatch.setattr(service, "runner_module", lambda: patch(factory()))
    return SimpleNamespace(original_argv=originals, patch=patch)
