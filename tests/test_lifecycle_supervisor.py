"""Offline supervisor tests using disposable repositories and synthetic agents."""

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from lifecycle import core, service, supervisor
from test_lifecycle import ROOT, policy
from test_lifecycle_delivery import open_runner_pr, restart_poll, story
from test_system_retry import retry_story


def save_config(cfg):
    core.save(cfg["config_path"], {k: v for k, v in cfg.items() if k != "config_path"})


def repo_list(tmp_path, *configs, **options):
    path = tmp_path / "repos.json"
    core.save(path, dict(options, repos=[
        {"id": Path(cfg["config_path"]).parent.name, "config": cfg["config_path"]}
        for cfg in configs
    ]))
    return path


@pytest.fixture
def pair(tmp_path):
    configs = []
    for name in ("first", "second"):
        cfg = policy(tmp_path / name)
        cfg.update(repository="example/" + name, token_env=name.upper() + "_RUNNER",
                   product_token_env=name.upper() + "_PRODUCT")
        save_config(cfg)
        configs.append(cfg)
    return configs


def add_digest(cfg, *, lifecycle=None, state=None):
    folder = Path(cfg["config_path"]).parent
    digest = core.read(ROOT / "templates/standup.example.json")
    digest.update(state_dir=str(state or folder / "digest"),
                  lifecycle_config=(lifecycle or cfg)["config_path"],
                  runner_state_dirs=[cfg["state_dir"]])
    digest["model"]["key_env"] = folder.name.upper() + "_KEY"
    cfg["digest_config"] = str(folder / "digest.json")
    core.save(cfg["digest_config"], digest)
    save_config(cfg)


@pytest.mark.parametrize("problem", [
    "repository", "state_dir", "repository_root", "worktree_root", "cross", "symlink",
    "digest", "digest_state", "receipt", "primary_receipt", "missing", "relative", "duplicate_id",
])
def test_refuses_whole_list_before_launch_without_private_details(
        tmp_path, pair, monkeypatch, capsys, problem):
    first, second = pair
    if problem == "repository":
        second["repository"] = first["repository"].upper()
    elif problem in {"state_dir", "repository_root", "worktree_root"}:
        second[problem] = first[problem]
    elif problem == "cross":
        first["repository_root"] = str(Path(second["state_dir"]) / "nested")
    elif problem == "symlink":
        alias = tmp_path / "alias"
        alias.symlink_to(Path(first["state_dir"]).parent)
        second["worktree_root"] = str(alias / "lifecycle" / "nested")
    elif problem == "digest":
        add_digest(second, lifecycle=first)
    elif problem == "digest_state":
        add_digest(second, state=Path(first["worktree_root"]) / "nested")
    elif problem in {"receipt", "primary_receipt"}:
        field = "runner_config" if problem == "receipt" else "primary_runner_config"
        core.save(second[field], {"github_receipts": {"enabled": True, "repository": first["repository"]}})
    save_config(first)
    save_config(second)
    path = repo_list(tmp_path, *pair)
    listing = core.read(path)
    if problem in {"relative", "missing"}:
        listing["repos"][1]["config"] = "relative.json" if problem == "relative" else str(tmp_path / "absent")
    elif problem == "duplicate_id":
        listing["repos"][0]["id"] = "second"
    core.save(path, listing)
    monkeypatch.setattr(supervisor, "serve", lambda *args: pytest.fail("started workers"))
    assert supervisor.main(["--repos", str(path), "serve"]) == 2
    out = capsys.readouterr()
    assert not out.out and "second" in out.err and "/" not in out.err
    assert not any(Path(cfg["state_dir"]).exists() for cfg in pair)


@pytest.mark.parametrize("value", [0, 33, True, 1.5, "2", None])
def test_invalid_limit(tmp_path, pair, value):
    with pytest.raises(supervisor.InvalidList, match="max_builds"):
        supervisor.load(repo_list(tmp_path, *pair, max_builds=value))


def test_worker_launch_filters_tokens_and_preserves_shared_settings(tmp_path, pair, monkeypatch):
    for cfg in pair:
        cfg["product_token_env"] = "SHARED_PRODUCT"
        add_digest(cfg)
    path = repo_list(tmp_path, *pair)
    limit, entries = supervisor.load(path)
    assert limit == 2
    tokens = supervisor.DEFAULT_TOKENS.union(*(e.tokens for e in entries))
    for key in tokens | {"ADT_VERSIONS_DIR", "AGENT_SIGN_IN"}:
        monkeypatch.setenv(key, "synthetic")
    monkeypatch.setattr(supervisor, "subprocess", SimpleNamespace(
        Popen=lambda cmd, **options: (cmd, options), DEVNULL=subprocess.DEVNULL))
    with pipe() as (fd, _):
        for entry in entries:
            cmd, options = supervisor.start(entry, tokens, fd, tmp_path, limit)
            assert cmd[-3:] == ["--config", str(entry.config), "serve"]
            assert str(path) not in cmd
            assert options["start_new_session"] and options["pass_fds"] == (fd,)
            env = options["env"]
            assert "ADT_VERSIONS_DIR" not in env and env["AGENT_SIGN_IN"] == "synthetic"
            assert tokens.intersection(env) == {
                "SHARED_PRODUCT", entry.name.upper() + "_RUNNER", entry.name.upper() + "_KEY"}
            monkeypatch.setenv("_ADT_SUPERVISOR", env["_ADT_SUPERVISOR"])
            cfg = core.load_config(entry.config)
            cfg["config_path"] = str(entry.config)
            os.set_inheritable(fd, True)
            worker = supervisor.Worker.connect(cfg)
            assert "_ADT_SUPERVISOR" not in os.environ and not os.get_inheritable(fd)
            assert not worker.stopped()


@contextmanager
def pipe():
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb"), os.fdopen(writer, "wb") as handle:
        yield reader, handle


def test_recheck_destinations_on_restart_digest_reload_and_job_recovery(tmp_path, pair, monkeypatch):
    from digest import standup

    first, second = pair
    add_digest(first)
    _, entries = supervisor.load(repo_list(tmp_path, *pair))
    with pipe() as (fd, _):
        connection = json.dumps([fd, str(tmp_path / "places"), 2, entries[0].binding])
        monkeypatch.setenv("_ADT_SUPERVISOR", connection)
        worker = supervisor.Worker.connect(first)
        worker.check_config(first, standup.load_config(first["digest_config"]))
        add_digest(first, lifecycle=second)
        with pytest.raises(core.IntegrityError):
            worker.check_config(first, standup.load_config(first["digest_config"]))
        with pytest.raises(core.IntegrityError):
            worker.check_job(first, {"lifecycle_config": second["config_path"]})
        with pytest.raises(core.IntegrityError):
            worker.check_job(first, {"lifecycle_config": first["config_path"],
                                     "github_receipts": {"enabled": True, "repository": second["repository"]}})
        monkeypatch.setenv("_ADT_SUPERVISOR", connection)
        with pytest.raises(core.IntegrityError):
            supervisor.Worker.connect(second)


def test_limit_holds_approval_and_stop_during_build_prevents_second_dispatch(tmp_path, monkeypatch):
    cfg, hub, tool, calls, _ = story(tmp_path, monkeypatch)
    hub.issue(2, body=hub.issues[1]["body"])
    hub.approve(2)
    execute = tool.execute
    with pipe() as (fd, stop):
        worker = cfg["_supervisor"] = supervisor.Worker(fd, tmp_path / "places", 1, "")

        def build(*args):
            stop.close()
            return execute(*args)

        monkeypatch.setattr(tool, "execute", build)
        with pytest.raises(RuntimeError, match="lost"):
            with ExitStack() as stack:
                assert worker.acquire(stack)
                assert service.poll(cfg, hub.client(), clock=lambda: 100) == []
                assert core.state(hub.issues[1]) == "approved" and not calls
                assert not service.jobs(cfg) and ("label", 1, "dispatched") not in hub.calls
                raise RuntimeError("lost")
        service.poll(cfg, hub.client(), clock=lambda: 200)
        assert [role for _, role in calls] == ["worker", "reviewer"]
        assert core.state(hub.issues[2]) == "approved" and len(service.jobs(cfg)) == 1


def test_places_are_per_list_and_cannot_be_reacquired_after_stop(tmp_path):
    with pipe() as (fd, stop), ExitStack() as stack:
        first = supervisor.Worker(fd, tmp_path / "places", 2, "")
        second = supervisor.Worker(fd, tmp_path / "places", 2, "")
        other = supervisor.Worker(fd, tmp_path / "other", 2, "")
        assert first.acquire(stack) and second.acquire(stack)
        assert not first.acquire(stack) and other.acquire(stack)
        stack.close()
        stop.close()
        assert not first.acquire(stack)


@pytest.mark.parametrize("retry", [False, True])
def test_recovered_job_or_due_retry_waits_unchanged(tmp_path, monkeypatch, retry):
    cfg, hub, tool, attempts = retry_story(tmp_path, monkeypatch, failures=int(retry))
    service.poll(cfg, hub.client(), run_jobs=retry, clock=lambda: 100)
    before, = service.jobs(cfg)
    assert before["status"] == ("waiting_system" if retry else "queued")
    status = core.state(hub.issues[1])
    with pipe() as (fd, _):
        worker = cfg["_supervisor"] = supervisor.Worker(fd, tmp_path / "places", 1, "")
        with ExitStack() as stack:
            assert worker.acquire(stack)
            service.poll(cfg, hub.client(), clock=lambda: 200)
            assert service.jobs(cfg) == [before] and core.state(hub.issues[1]) == status
            assert len(attempts) == int(retry)
        service.poll(cfg, hub.client(), clock=lambda: 300)
        assert [phase for _, _, phase in attempts] == ["worker"] * (1 + int(retry)) + ["reviewer"]
        assert len(service.jobs(cfg)) == 1


def test_two_deliveries_are_bound_to_own_repository_and_restart_does_not_replay(
        tmp_path, monkeypatch):
    # Keep each story fixture's transport and runner patches local to its worker.
    stories = {}
    with ExitStack() as stack:
        for name in ("one", "two"):
            patch = stack.enter_context(monkeypatch.context())
            cfg, hub, runner, calls, publications = story(tmp_path / name, patch, enabled=True)
            cfg["repository"] = "example/" + name
            save_config(cfg)
            hub.issue(body=hub.issues[1]["body"])
            hub.approve()
            stories[name] = (cfg, hub, runner.execute, runner.integration_api().client_for,
                             calls, publications)
        path = repo_list(tmp_path, *(s[0] for s in stories.values()))
        limit, entries = supervisor.load(path)
        original_poll = service.poll
        patch = stack.enter_context(monkeypatch.context())
        for entry in entries:
            cfg, hub, execute, delivery, calls, publications = stories[entry.name]
            destinations = []

            def github(policy, role="runner", **kwargs):
                destinations.append(policy["repository"])
                return hub.client(role)

            def client_for(module, policy, *args):
                destinations.append(policy["repository"])
                return delivery(module, policy, *args)

            patch.setattr(core, "GitHub", github)
            patch.setattr(runner.integration_api(), "client_for", client_for)
            for at in (100, 200):
                with pipe() as (fd, stop):
                    patch.setenv("_ADT_SUPERVISOR", json.dumps(
                        [fd, str(tmp_path / "places"), limit, entry.binding]))

                    def build(config, state, job_path, job, role):
                        assert config["lifecycle_config"] == str(entry.config)
                        assert "_ADT_SUPERVISOR" not in os.environ
                        if role == "worker":
                            stop.close()
                        return execute(config, state, job_path, job, role)

                    def poll(config, client, **options):
                        assert config["config_path"] == str(entry.config)
                        try:
                            return original_poll(config, client, clock=lambda: at, **options)
                        finally:
                            stop.close()

                    patch.setattr(runner, "execute", build)
                    patch.setattr(service, "poll", poll)
                    assert service.main(["--config", str(entry.config), "serve"]) == 0
                assert [role for _, role in calls] == ["worker", "reviewer"]
                assert [event for event, _ in publications] == ["push", "pr", "checker"]
                assert set(destinations) == {entry.repository}
                assert hub.prs[9]["base"]["repo"]["full_name"] == entry.repository
                assert hub.calls.count(("label", 1, "dispatched")) == 1


def test_worker_death_releases_place_and_other_workers_can_poll(tmp_path, pair, monkeypatch):
    # Run the real serve loop, replacing all external work with a controlled build.
    probe = """
import sys, time
from pathlib import Path
from contextlib import ExitStack
sys.path.insert(0, sys.argv.pop(1))
from lifecycle import service, core
service.validate_build_users = lambda cfg: None
core.GitHub = lambda *args: object()
def poll(cfg, client, **kwargs):
    folder = Path(cfg["config_path"]).parent
    with ExitStack() as stack:
        worker = cfg["_supervisor"]
        if worker.acquire(stack):
            (folder / "building").touch()
            while not (folder / "finish").exists():
                time.sleep(0.02)
            (folder / "done").touch()
        else:
            (folder / "waiting").touch()
    cfg["poll_seconds"] = 0.05
service.poll = poll
sys.exit(service.main())
"""
    limit, entries = supervisor.load(repo_list(tmp_path, *pair, max_builds=1))
    processes = []

    def launch(cmd, **kwargs):
        assert cmd[1] == "-I" and cmd[-1] == "serve"
        kwargs["env"] = {"_ADT_SUPERVISOR": kwargs["env"]["_ADT_SUPERVISOR"]}
        process = subprocess.Popen([sys.executable, "-I", "-c", probe, str(ROOT), *cmd[-3:]], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(supervisor, "subprocess",
                        SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL))

    def wait_for(path):
        deadline = time.monotonic() + 20
        while not path.exists():
            assert time.monotonic() < deadline and processes[-1].poll() is None
            time.sleep(0.02)

    first, second = (entry.config.parent for entry in entries)
    with pipe() as (fd, stop):
        try:
            a = supervisor.start(entries[0], set(), fd, tmp_path / "places", limit)
            wait_for(first / "building")
            assert os.getsid(a.pid) == a.pid
            b = supervisor.start(entries[1], set(), fd, tmp_path / "places", limit)
            wait_for(second / "waiting")
            assert not (second / "building").exists()
            a.kill()
            a.wait(timeout=10)
            wait_for(second / "building")
            stop.close()
            (second / "finish").touch()
            assert b.wait(timeout=10) == 0 and (second / "done").exists()
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait()


def test_busy_service_then_delivery_while_another_worker_keeps_failing(
        tmp_path, pair, monkeypatch, capsys):
    cfg, hub, _, _, publications = story(tmp_path / "second", monkeypatch, enabled=True)
    path = repo_list(tmp_path, pair[0], cfg)
    starts, waits, handlers = [], [], {}
    now = [0]

    def start(entry, tokens, fd, folder, limit):
        starts.append((entry.name, now[0]))
        if entry.name == "first":
            if now[0] == 0:
                raise OSError("private launch detail")
            return SimpleNamespace(poll=lambda: 1)
        worker = cfg["_supervisor"] = supervisor.Worker(fd, folder, limit, entry.binding)

        def poll():
            if now[0] == 32:  # The first worker has failed twice.
                assert not worker.stopped()
                service.poll(cfg, hub.client(), clock=lambda: 100)

        return SimpleNamespace(poll=poll, wait=lambda: waits.append(entry.name))

    def signal_handler(sig, handler):
        handlers[sig] = handler

    def advance(delay):
        now[0] += 1
        if now[0] == 1:
            held.close()
        if now[0] == 63:
            handlers[15]()

    monkeypatch.setattr(supervisor, "signal", SimpleNamespace(SIGTERM=15, SIGINT=2, signal=signal_handler))
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=advance))
    monkeypatch.setattr(supervisor, "start", start)
    with ExitStack() as held:
        assert held.enter_context(core.lock(Path(cfg["state_dir"]) / "serve.lock"))
        assert supervisor.main(["--repos", str(path), "serve"]) == 0
    assert starts == [("first", 0), ("second", 1), ("first", 30), ("first", 61)]
    assert waits == ["second"]
    assert [event for event, _ in publications] == ["push", "pr", "checker"]
    assert "private launch detail" not in capsys.readouterr().err


def test_check_correction_after_finished_service_takes_a_build_place(tmp_path, monkeypatch):
    cfg, hub, runner, calls = open_runner_pr(tmp_path, monkeypatch)
    assert restart_poll(cfg, hub, 200)["status"] == "queued" and len(calls) == 2
    with pipe() as (fd, _):
        worker = cfg["_supervisor"] = supervisor.Worker(fd, tmp_path / "places", 1, "")
        place = worker.folder / "build-0.lock"
        with core.lock(place) as held:
            assert held
            service.poll(cfg, hub.client(), full_list=True, clock=lambda: 300)
        assert len(calls) == 2
        execute = runner.execute

        def in_place(*args):
            with core.lock(place) as free:
                assert not free
            return execute(*args)

        monkeypatch.setattr(runner, "execute", in_place)
        monkeypatch.setattr(runner.integration_api(), "merge_evidence", lambda *args: "pending")
        service.poll(cfg, hub.client(), full_list=True, clock=lambda: 400)
        assert [role for _, role in calls] == ["worker", "reviewer"] * 2
