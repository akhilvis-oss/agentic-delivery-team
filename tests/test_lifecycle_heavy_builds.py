"""Heavy-story admission with fake services, disposable repos and real file locks."""

from contextlib import ExitStack, contextmanager
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from lifecycle import core, service, supervisor
from test_lifecycle import ROOT, configured_service, policy
from test_lifecycle_continuation import newest_claim
from test_lifecycle_delivery import story
from test_lifecycle_supervisor import pipe, repo_list, save_config
from test_story_queue import add, close, priority, started
from test_system_retry import retry_story


LOAD = "**Load:** heavy"


@pytest.mark.parametrize("text,expected", [
    (LOAD, True),
    (f"## Context\r\n{LOAD}\r\n", True),
    (f"```md\n{LOAD}\n```", True),
    (f"<!--\n{LOAD}\n-->", True),
    ("Ordinary story.", False),
    ("**Load:** Heavy", False),
    ("**Load:**  heavy", False),
    (f"{LOAD} ", False),
    (f" {LOAD}", False),
    (f"- {LOAD}", False),
    (f"{LOAD} today", False),
    (f"<!-- {LOAD} -->", False),
])
def test_load_marker_is_a_literal_line(text, expected):
    assert service.heavy_story(text) is expected


@pytest.mark.parametrize("options,expected", [
    ({}, (2, 1)),
    ({"max_builds": 1}, (1, 1)),
    ({"max_builds": 32, "max_heavy_builds": 32}, (32, 32)),
])
def test_heavy_limit_defaults_and_bounds(tmp_path, options, expected):
    cfg = policy(tmp_path / "repo")
    limit, (entry,) = supervisor.load(repo_list(tmp_path, cfg, **options))
    assert (limit, entry.heavy_limit) == expected


@pytest.mark.parametrize("value", [0, 3, True, 1.5, "private input", None])
def test_invalid_heavy_limit_has_fixed_message(tmp_path, monkeypatch, capsys, value):
    cfg = policy(tmp_path / "repo")
    path = repo_list(tmp_path, cfg, max_builds=2, max_heavy_builds=value)
    monkeypatch.setattr(supervisor, "serve", lambda *args: pytest.fail("started workers"))
    assert supervisor.main(["--repos", str(path), "serve"]) == 2
    assert capsys.readouterr().err == "max_heavy_builds must be an integer from 1 to max_builds\n"


@contextmanager
def heavy_worker(monkeypatch, entry, fd, places, limit):
    probe = """
import sys
from contextlib import ExitStack
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lifecycle import core, supervisor
config_path = Path(sys.argv[2])
cfg = core.load_config(config_path)
cfg["config_path"] = str(config_path)
worker = supervisor.Worker.connect(cfg)
with ExitStack() as stack:
    assert worker.acquire(stack, heavy=True)
    (config_path.parent / "building").touch()
    while not worker.stopped(1):
        pass
"""

    def launch(cmd, **kwargs):
        kwargs["env"] = {"_ADT_SUPERVISOR": kwargs["env"]["_ADT_SUPERVISOR"]}
        return subprocess.Popen([sys.executable, "-I", "-c", probe, str(ROOT), cmd[-2]], **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(supervisor, "subprocess", SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL))
        process = supervisor.start(entry, set(), fd, places, limit)
        try:
            deadline = time.monotonic() + 20
            while not (entry.config.parent / "building").exists():
                assert time.monotonic() < deadline and process.poll() is None
                time.sleep(0.02)
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def test_waiting_heavy_leaves_room_for_ordinary_story_in_same_poll(tmp_path, monkeypatch):
    first = policy(tmp_path / "first")
    first["repository"] = "example/first"
    save_config(first)
    cfg, hub, _, calls, _ = story(tmp_path / "second", monkeypatch)
    add(hub, 2, f"Demanding story.\n{LOAD}")
    priority(hub, 2, "owner")
    places = tmp_path / "places"
    limit, (entry, second) = supervisor.load(repo_list(tmp_path, first, cfg, max_builds=2, max_heavy_builds=1))
    with pipe() as (fd, _), pipe() as (child_fd, stop):
        cfg["_supervisor"] = supervisor.Worker(fd, places, limit, second.binding, second.heavy_limit)
        with heavy_worker(monkeypatch, entry, child_fd, places, limit) as process:
            service.poll(cfg, hub.client(), clock=lambda: 100)
            assert process.poll() is None
            assert started(cfg) == [1]
            assert [role for _, role in calls] == ["worker", "reviewer"]
            assert core.state(hub.issues[2]) == "approved"
            assert ("label", 2, "dispatched") not in hub.calls
            stop.close()
            assert process.wait(timeout=10) == 0
        close(hub, 1)
        service.poll(cfg, hub.client(), clock=lambda: 200)
        assert sorted(started(cfg)) == [1, 2]
        assert [role for _, role in calls] == ["worker", "reviewer"] * 2


@pytest.mark.parametrize("supervised", [True, False])
def test_high_priority_heavy_starts_before_earlier_ordinary_story(tmp_path, monkeypatch, supervised):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    add(hub, 2, f"Demanding story.\n{LOAD}")
    priority(hub, 2, "owner")
    with pipe() as (fd, _):
        if supervised:
            cfg["_supervisor"] = supervisor.Worker(fd, tmp_path / "places", 2, "")
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    assert started(cfg) == [2]
    assert core.state(hub.issues[1]) == "approved"


def test_killed_heavy_worker_releases_both_places(tmp_path, monkeypatch):
    cfg = policy(tmp_path / "repo")
    limit, (entry,) = supervisor.load(repo_list(tmp_path, cfg, max_builds=1))
    places = tmp_path / "places"
    with pipe() as (fd, _), ExitStack() as stack:
        worker = supervisor.Worker(fd, places, limit, entry.binding)
        with heavy_worker(monkeypatch, entry, fd, places, limit) as process:
            assert not worker.acquire(stack)
            assert not worker.acquire(stack, heavy=True)
            process.kill()
            process.wait(timeout=10)
        assert worker.acquire(stack, heavy=True)


def test_worker_process_uses_configured_heavy_limit(tmp_path, monkeypatch):
    cfg = policy(tmp_path / "repo")
    limit, (entry,) = supervisor.load(repo_list(tmp_path, cfg, max_builds=3, max_heavy_builds=2))
    places = tmp_path / "places"
    with pipe() as (fd, _), ExitStack() as held:
        worker = supervisor.Worker(fd, places, limit, entry.binding, entry.heavy_limit)
        assert worker.acquire(held, heavy=True)
        with heavy_worker(monkeypatch, entry, fd, places, limit):
            assert not worker.acquire(held, heavy=True)
            assert worker.acquire(held)


def test_heavy_place_is_released_immediately_if_no_build_place_is_free(tmp_path):
    with pipe() as (fd, _), ExitStack() as rejected, ExitStack() as acquired:
        worker = supervisor.Worker(fd, tmp_path / "places", 1, "")
        with ExitStack() as ordinary:
            assert worker.acquire(ordinary)
            assert not worker.acquire(rejected, heavy=True)
        assert worker.acquire(acquired, heavy=True)


@pytest.mark.parametrize("approved_heavy", [True, False], ids=["removed", "added"])
def test_load_edit_after_approval_does_not_change_admission(tmp_path, monkeypatch, approved_heavy):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    ordinary, heavy = "Synthetic story.", f"Synthetic story.\n{LOAD}"
    approved, edited = (heavy, ordinary) if approved_heavy else (ordinary, heavy)
    hub.issues[1]["body"] = approved
    hub.event(1, "approved", "owner")
    hub.approve()
    with pipe() as (fd, _):
        worker = cfg["_supervisor"] = supervisor.Worker(fd, tmp_path / "places", 2, "")
        with ExitStack() as held:
            assert worker.acquire(held) and worker.acquire(held)
            service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
        assert newest_claim(cfg)["task"] == approved
        hub.issues[1]["body"] = edited
        with ExitStack() as held:
            assert worker.acquire(held, heavy=True)
            service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200)
    claim = newest_claim(cfg)
    assert claim["task"] == approved
    # Without the heavy capacity check the existing scope guard suspends the claim.
    assert claim["stage"] == ("claimed" if approved_heavy else "suspended")
    assert not started(cfg)


@pytest.mark.parametrize("limit", [1, 2])
def test_waiting_heavy_story_reuses_places_when_scope_edit_requires_stop_recovery(
        tmp_path, monkeypatch, limit):
    cfg, hub, _, attempts = retry_story(tmp_path, monkeypatch, partial=True)
    hub.issues[1]["body"] += f"\n{LOAD}"
    hub.event(1, "approved", "owner")
    hub.approve()
    with pipe() as (fd, _):
        worker = cfg["_supervisor"] = supervisor.Worker(fd, tmp_path / "places", limit, "", limit)
        service.poll(cfg, hub.client(), clock=lambda: 100)
        assert newest_claim(cfg)["stage"] == "enqueued"
        assert service.jobs(cfg)[0]["status"] == "waiting_system"

        acquire, sync_job = worker.acquire, core.sync_job
        requests, deferred = [], []

        def edit_on_admission(stack, *, heavy=False):
            requests.append(heavy)
            admitted = acquire(stack, heavy=heavy)
            if admitted and len(requests) == 1:
                hub.issues[1]["body"] += "\nChanged approved scope"
            return admitted

        def defer_stop_once(config_path, job):
            if job.get("stop_ready") and not deferred:
                deferred.append(job["id"])
                raise core.Unavailable("Synthetic stop publication failure")
            return sync_job(config_path, job)

        monkeypatch.setattr(worker, "acquire", edit_on_admission)
        monkeypatch.setattr(core, "sync_job", defer_stop_once)
        service.poll(cfg, hub.client(), clock=lambda: 200)

    job, = service.jobs(cfg)
    assert deferred == [job["id"]]
    assert newest_claim(cfg)["stage"] == "finished"
    assert job["status"] == "needs_owner" and job["continuation"]
    assert not job.get("stop_saving")
    assert requests == [True]
    assert [role for _, _, role in attempts] == ["worker"]


def test_finished_heavy_story_needs_heavy_place_to_deliver(tmp_path, monkeypatch):
    cfg, hub, runner, calls, publications = story(tmp_path, monkeypatch, enabled=True)
    hub.issues[1]["body"] += f"\n{LOAD}"
    hub.event(1, "approved", "owner")
    hub.approve()
    places = tmp_path / "places"
    locks = [places / name for name in ("build-0.lock", "heavy-build-0.lock")]
    check_locks = """
import fcntl
import sys
for path in sys.argv[1:]:
    with open(path, 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue
        raise AssertionError('Build place was available during required tests')
print('1 passed')
"""
    settings = core.read(cfg["runner_config"])
    settings["verification"]["commands"] = [[sys.executable, "-c", check_locks, *map(str, locks)]]
    core.save(cfg["runner_config"], settings)
    execute = runner.execute

    def execute_with_places(*args):
        for path in locks:
            with core.lock(path) as available:
                assert not available
        return execute(*args)

    with pipe() as (fd, _):
        worker = cfg["_supervisor"] = supervisor.Worker(fd, places, 2, "")
        with monkeypatch.context() as patch:
            patch.setattr(runner.integration_api(), "advance", lambda *args, **kwargs: None)
            patch.setattr(runner, "execute", execute_with_places)
            service.poll(cfg, hub.client(), clock=lambda: 100)
        assert newest_claim(cfg)["stage"] == "finished"
        assert [role for _, role in calls] == ["worker", "reviewer"]
        job, = service.jobs(cfg)
        assert [run["status"] for run in job["verification_runs"]] == ["passed"]
        with ExitStack() as held:
            assert worker.acquire(held, heavy=True)
            service.poll(cfg, hub.client(), clock=lambda: 200)
            assert not publications
        service.poll(cfg, hub.client(), clock=lambda: 300)
    assert [role for _, role in calls] == ["worker", "reviewer"]
    assert [event for event, _ in publications] == ["push", "pr", "checker"]
