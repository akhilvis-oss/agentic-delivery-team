"""Cross-repository priority with synthetic GitHub, real locks and a fake clock."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifecycle import core, service, supervisor
from test_lifecycle import Crash, configured_service
from test_lifecycle_delivery import story
from test_lifecycle_heavy_builds import LOAD, heavy_worker
from test_lifecycle_poll_budget import SinceClient
from test_lifecycle_supervisor import pipe, repo_list, save_config
from test_one_continuation import reapprove
from test_runner import deliver, result
from test_story_queue import add, claims, priority, started
from test_system_retry import retry_story


@pytest.fixture
def repositories(tmp_path, monkeypatch):
    with pipe() as (fd, _):
        def setup(*, builds=1, second=configured_service):
            configs = []
            for name, interval, make in (("first", 600, configured_service), ("second", 10, second)):
                if make is None:
                    continue
                cfg, hub, *details = make(tmp_path / name, monkeypatch)
                cfg.update(repository=f"example/{name}", poll_seconds=interval)
                reapprove(hub)
                save_config(cfg)
                configs.append((cfg, hub, details))
            hubs = {cfg["repository"]: hub for cfg, hub, _ in configs}
            monkeypatch.setattr(core, "GitHub", lambda cfg, role="runner", **kw:
                                hubs[cfg["repository"]].client(role))
            listing = repo_list(tmp_path, *(cfg for cfg, _, _ in configs), max_builds=builds)
            limit, entries = supervisor.load(listing)
            repos = []
            for (cfg, hub, details), entry in zip(configs, entries, strict=True):
                worker = supervisor.Worker(fd, tmp_path / "places", limit, entry.binding,
                                           entry.heavy_limit, entry.critical_ttls)
                cfg["_supervisor"] = worker
                repos.append(SimpleNamespace(cfg=cfg, hub=hub, client=SinceClient(hub), details=details,
                                             worker=worker, entry=entry,
                                             marker=worker.critical_marker(entry.binding)))
            return repos

        yield setup


def poll(repo, at, *, run_jobs=False):
    return service.poll(repo.cfg, repo.client, clock=lambda: at, run_jobs=run_jobs)


def test_critical_gets_next_place_with_mixed_poll_intervals(repositories, monkeypatch):
    first, second = repositories()
    priority(first.hub, 1, "product")
    second.hub.issues[1]["updated_at"] = "1969-12-31T00:00:00Z"
    with pipe() as (fd, stop):
        with heavy_worker(monkeypatch, second.entry, fd, second.worker.folder, 1) as process:
            assert poll(first, 100) == poll(second, 100) == []
            assert core.read(first.marker) == 1900
            assert S_IMODE(first.marker.stat().st_mode) == 0o600
            assert not second.marker.exists()
            stop.close()
            assert process.wait(timeout=10) == 0

    second.client.issue_reads.clear()
    second.client.event_reads.clear()
    for at in (110, 500, 690):
        assert poll(second, at) == []
    assert not second.client.issue_reads and not second.client.event_reads
    assert poll(first, 700)
    assert started(first.cfg) == [1] and not first.marker.exists()
    assert poll(second, 710)


@pytest.mark.parametrize("ending", ["stopped", "unavailable", "withdrawn"])
def test_wait_ends_on_withdrawal_or_expires_after_last_poll(repositories, ending):
    first, second = repositories()
    priority(first.hub, 1, "owner")
    with ExitStack() as held:
        assert second.worker.acquire(held)
        assert poll(first, 100) == []
        assert poll(first, 700) == []
    assert core.read(first.marker) == 2500  # Renew from the slow worker's second poll.
    assert poll(second, 710) == []
    if ending == "withdrawn":
        first.hub.event(1, "draft", "owner")
        assert poll(first, 1300) == []
        assert not first.marker.exists()
        assert poll(second, 1300)
    else:
        if ending == "unavailable":
            first.hub.fail_read = True
            with pytest.raises(core.Unavailable):
                poll(first, 1300)
        assert poll(second, 2490) == []
        assert poll(second, 2500)
    assert started(second.cfg) == [1]


@pytest.mark.parametrize("data", [b"\xff", b"{}", b"Infinity", b"1000000000", b"100 " * 80])
def test_invalid_marker_is_ignored(repositories, data):
    first, second = repositories()
    core.private(first.marker.parent)
    first.marker.write_bytes(data)
    assert poll(second, 100)


@pytest.mark.parametrize("actor", ["runner", "owner"])
def test_untrusted_priority_or_unmet_dependency_leaves_no_marker(repositories, actor):
    first, second = repositories()
    if actor == "owner":
        first.hub.issue(2, "draft")
        first.hub.issues[1]["body"] += "\n\n## Dependencies\nDepends on #2."
        reapprove(first.hub)
    priority(first.hub, 1, actor)
    with ExitStack() as held:
        assert second.worker.acquire(held)
        assert poll(first, 100) == []
    assert not first.marker.exists()
    assert poll(second, 100)


def test_saved_tool_wait_leaves_no_critical_marker(repositories, monkeypatch):
    first, second = repositories()
    priority(first.hub, 1, "owner")
    tool_wait = Mock(return_value="agent")
    with monkeypatch.context() as patch:
        patch.setattr(service, "tool_wait", tool_wait)
        assert poll(first, 100) == []
        assert service.queue_waiting(first.cfg) == {1: {"tool": "agent"}}
        with ExitStack() as held:
            assert second.worker.acquire(held)
            assert poll(first, 700) == []
        tool_wait.assert_called_once()
    assert service.queue_waiting(first.cfg) == {1: {"tool": "agent"}}
    assert not first.marker.exists()
    assert poll(second, 700)


def test_parallel_tool_wait_survives_polls_without_a_place(repositories, monkeypatch):
    first, second = repositories()
    first.cfg["max_parallel_stories"] = 2
    priority(first.hub, 1, "owner")
    with monkeypatch.context() as patch:
        patch.setattr(service, "tool_wait", Mock(return_value="agent"))
        assert poll(first, 100) == []
        with ExitStack() as held:
            assert second.worker.acquire(held)
            assert poll(first, 700) == poll(first, 1300) == []
    assert service.queue_waiting(first.cfg) == {1: {"tool": "agent"}}
    assert not first.marker.exists()


def test_two_critical_repositories_can_each_admit_while_the_other_waits(repositories):
    first, second = repositories()
    priority(first.hub, 1, "owner")
    priority(second.hub, 1, "product")
    with ExitStack() as held:
        assert first.worker.acquire(held)
        assert poll(first, 100) == poll(second, 100) == []
    assert first.marker.exists() and second.marker.exists()
    assert poll(second, 110)
    assert not second.marker.exists() and first.marker.exists()
    assert poll(first, 700)
    assert not first.marker.exists()


def test_ordinary_checks_its_own_repository_marker(repositories, monkeypatch):
    first, second = repositories()
    add(first.hub, 2)
    priority(first.hub, 2, "owner")
    mark = first.worker.set_critical_wait
    with ExitStack() as held:
        assert second.worker.acquire(held)

        def publish(now=None):
            mark(now)
            if now is not None:
                held.close()

        monkeypatch.setattr(first.worker, "set_critical_wait", publish)
        assert poll(first, 100) == []
    assert first.marker.exists() and not started(first.cfg)
    assert poll(first, 700)
    assert started(first.cfg) == [2]


def test_critical_heavy_marks_build_wait_only_and_drops_it_when_heavy_is_busy(repositories):
    first, second = repositories(builds=2)
    first.hub.issues[1]["body"] += f"\n{LOAD}"
    reapprove(first.hub)
    priority(first.hub, 1, "owner")
    with ExitStack() as held:
        assert second.worker.acquire(held, heavy=True)
        assert poll(first, 100) == []
        assert not first.marker.exists()
    with ExitStack() as held:
        assert second.worker.acquire(held) and second.worker.acquire(held)
        assert poll(first, 700) == []
        assert first.marker.exists()
    with ExitStack() as held:
        assert second.worker.acquire(held, heavy=True)
        assert poll(first, 1300) == []
        assert not first.marker.exists()
        assert poll(second, 1300)
    assert started(second.cfg) == [1] and not started(first.cfg)


def test_ordinary_checks_for_marker_after_taking_provisional_place(repositories, monkeypatch):
    first, second = repositories()
    priority(first.hub, 1, "owner")
    lock = core.lock
    build_lock = second.worker.folder / "build-0.lock"

    @contextmanager
    def publish_during_acquire(path):
        with lock(path) as locked:
            if locked and path == build_lock:
                assert poll(first, 100) == []
                assert first.marker.exists()
            yield locked

    with monkeypatch.context() as patch:
        patch.setattr(core, "lock", publish_during_acquire)
        assert poll(second, 100) == []
    assert poll(first, 700)  # The ordinary poll released its provisional place.


@pytest.mark.parametrize("stage", ["queued", "retry", "delivery"])
def test_already_started_work_never_reads_markers(repositories, monkeypatch, stage):
    def existing(path, patch):
        if stage == "delivery":
            return story(path, patch, enabled=True)
        return retry_story(path, patch, failures=int(stage == "retry"))

    first, second = repositories(second=existing)
    runner, calls, *publications = second.details
    if stage == "delivery":
        with monkeypatch.context() as patch:
            patch.setattr(runner.integration_api(), "advance", lambda *args, **kw: None)
            assert poll(second, 100, run_jobs=True)
        assert claims(second.cfg)[0]["stage"] == "finished"
    else:
        assert poll(second, 100, run_jobs=stage == "retry")
        job, = service.jobs(second.cfg)
        assert job["status"] == ("waiting_system" if stage == "retry" else "queued")
    priority(first.hub, 1, "owner")
    with ExitStack() as held:
        assert second.worker.acquire(held)
        assert poll(first, 100) == []
    assert first.marker.exists()
    monkeypatch.setattr(second.worker, "critical_waiting", lambda _: pytest.fail("read a marker"))
    poll(second, 200, run_jobs=True)
    if stage == "delivery":
        assert [event for event, _ in publications[0]] == ["push", "pr", "checker"]
    else:
        expected = ["worker", "worker", "reviewer"] if stage == "retry" else ["worker", "reviewer"]
        assert [call[-1] for call in calls] == expected
    assert first.marker.exists()


@pytest.mark.parametrize("status", ["needs-primary", "dispatched"])
def test_started_work_with_claimed_stage_ignores_markers(repositories, monkeypatch, status):
    first, second = repositories()
    runner, = second.details
    if status == "needs-primary":
        def execute(config, state, path, job, role):
            job.update(status="running_" + role, updated_at=core.now())
            runner.save_job(config, path, job)
            if role == "worker":
                deliver(config)
                return result("ready_for_review")
            return result("needs_changes", "reviewer")

        monkeypatch.setattr(runner, "execute", execute)
        assert poll(second, 100, run_jobs=True)
    else:
        save = core.save

        def crash_before_saving_dispatch(path, value):
            if Path(path).parent.name == "claims" and value["stage"] == "dispatched":
                raise Crash
            return save(path, value)

        with monkeypatch.context() as patch:
            patch.setattr(core, "save", crash_before_saving_dispatch)
            with pytest.raises(Crash):
                poll(second, 100)
        claim, = claims(second.cfg)
        assert claim["stage"] == "claimed"
        assert not service.jobs(second.cfg)
    assert core.state(second.hub.issues[1]) == status

    priority(first.hub, 1, "owner")
    with ExitStack() as held:
        assert second.worker.acquire(held)
        assert poll(first, 100) == []
    assert first.marker.exists()
    job_id, = poll(second, 200)
    job = next(job for job in service.jobs(second.cfg) if job["id"] == job_id)
    assert job["assignment"]["lifecycle"]["primary"] == (status == "needs-primary")
    assert core.state(second.hub.issues[1]) == "dispatched"


def test_reapproval_waits_as_new_work(repositories):
    first, second = repositories()
    assert poll(second, 100)
    priority(first.hub, 1, "owner")
    with ExitStack() as held:
        assert second.worker.acquire(held)
        assert poll(first, 100) == []
    reapprove(second.hub)
    assert poll(second, 200) == []
    assert any(claim["stage"] == "claimed" for claim in claims(second.cfg))
    assert len(service.jobs(second.cfg)) == 1
    assert poll(first, 700) and poll(second, 700)
    assert len(service.jobs(second.cfg)) == 2


@pytest.mark.parametrize("supervised", [False, True])
def test_single_repository_uses_its_existing_order(repositories, supervised):
    repo, = repositories(second=None)
    if not supervised:
        del repo.cfg["_supervisor"]
    add(repo.hub, 2)
    priority(repo.hub, 2, "owner")
    core.save(repo.marker, 1500)  # A leftover marker from when the list had multiple repos.
    assert poll(repo, 100)
    assert started(repo.cfg) == [2]
