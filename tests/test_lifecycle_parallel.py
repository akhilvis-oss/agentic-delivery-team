"""Parallel polling with disposable Git worktrees, agents and a file-backed fake GitHub."""

from contextlib import contextmanager, ExitStack, suppress
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from lifecycle import core, parallel, service, supervisor
from test_lifecycle import ROOT, Hub, configured_service, policy
from test_lifecycle_delivery import open_runner_pr, settings, story, trunk
from test_lifecycle_finished import rejected
from test_lifecycle_supervisor import pipe, repo_list, save_config
from test_runner import CLI_VERSION, runner, use_fake
from test_story_queue import add, claims, close, priority, started


@pytest.mark.parametrize("value", [True, 0, 33, 2.5, "2", None])
def test_parallel_limit_is_a_private_bounded_integer(tmp_path, value):
    cfg = policy(tmp_path)
    path = cfg["config_path"]
    assert core.load_config(path)["max_parallel_stories"] == 1
    for limit in (1, 32):
        save_config(dict(cfg, max_parallel_stories=limit))
        assert core.load_config(path)["max_parallel_stories"] == limit
        with pytest.raises(ValueError, match="Private settings"):
            core.load_config(path, local=False)
    save_config(dict(cfg, max_parallel_stories=value))
    with pytest.raises(ValueError, match="max_parallel_stories"):
        core.load_config(path)


@pytest.mark.parametrize("first,second,conflict", [
    ("src/one", "src/two", False), ("src/", "src2/one", False),
    ("src", "src/two", True), ("src/one", "src/one/more", True),
    ("src//./one", "./Src/one/", True), ("a, `b/c`", "b/", True),
    ("café", "cafe\u0301", True), ("a/../b", "b", True), (r"a\b", "a/b", True),
    ("a/*.py", "b", True), ("a?", "b", True), ("a[bc]", "d", True),
    ("", "b", True), ("/abs", "b", True), ("a,", "b", True),
    ("a\n**Files:** c", "b", True),
])
def test_overlap_is_symmetric_and_conservative(first, second, conflict):
    a, b = "**Files:** " + first, "**Files:** " + second + "\r\n"
    assert parallel.overlap(a, b) is parallel.overlap(b, a) is conflict


def approved(hub, number, files=None, *, heavy=False):
    task = "## Story\nSynthetic change."
    if files:
        task += "\n**Files:** " + files
    if heavy:
        task += "\n**Load:** heavy"
    add(hub, number, task + "\n\n## Acceptance criteria\n- AC-1: Deliver the change.")


def test_explicit_one_keeps_inline_execution_and_open_pr_exclusion(tmp_path, monkeypatch):
    cfg, hub, _, calls, _ = story(tmp_path, monkeypatch, enabled=True)
    cfg["max_parallel_stories"] = 1
    approved(hub, 1, "first")
    approved(hub, 2, "second")
    service.poll(cfg, hub.client(), full_list=True)
    assert [role for _, role in calls] == ["worker", "reviewer"]
    assert hub.prs[9]["state"] == "open" and service.queue_waiting(cfg) == {2: {"story": 1}}


@pytest.mark.parametrize("phase", ["running_worker", "running_reviewer"])
def test_recover_only_after_runner_lock_is_free(tmp_path, monkeypatch, phase):
    cfg, hub, tool = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 2
    service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
    path = next((Path(cfg["state_dir"]) / "jobs").glob("*/runner-state/tasks/*.json"))
    core.save(path, dict(core.read(path), status=phase))
    monkeypatch.setattr(tool, "execute", lambda *a: pytest.fail("replayed a phase"))
    with tool.lock(path.parents[1] / "runner.lock") as acquired:
        assert acquired
        service.poll(cfg, hub.client(), full_list=True)
        assert core.read(path)["status"] == phase and claims(cfg)[0]["stage"] == "enqueued"
    service.poll(cfg, hub.client(), full_list=True)
    assert core.read(path)["status"] == "interrupted"
    assert claims(cfg)[0]["error"] == "interrupted_requires_reconciliation"


def test_overlapping_or_missing_scope_waits_for_open_pr_then_starts(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 2
    approved(hub, 1, "src/")
    approved(hub, 2, "src/change")
    approved(hub, 3)
    approved(hub, 4, "docs")
    approved(hub, 5, "tests")

    def poll():
        service.poll(cfg, hub.client(), run_jobs=False, full_list=True)

    poll()
    assert sorted(started(cfg)) == [1, 4]
    assert service.queue_waiting(cfg) == {n: {"story": 1} for n in (2, 3, 5)}
    assert "#2: waiting for the story in progress, #1" in service.status(cfg)
    assert all(core.state(hub.issues[n]) == "approved" for n in (2, 3, 5))
    path = next((Path(cfg["state_dir"]) / "jobs").glob("issue-1-*/runner-state/tasks/*.json"))
    core.save(path, dict(core.read(path), status="ready_for_integration", integration={"pr": 99}))
    hub.prs[99] = dict(number=99, state="open", merged=False)
    hub.issues[1]["body"] = "**Files:** changed-after-approval"
    poll()
    assert sorted(started(cfg)) == [1, 4, 5]
    assert service.queue_waiting(cfg) == {2: {"story": 1}, 3: {"story": 1}}
    hub.prs[99]["state"] = "closed"
    close(hub, 4)
    close(hub, 5)
    poll()
    assert 2 in started(cfg) and service.queue_waiting(cfg) == {3: {"story": 2}}
    close(hub, 2)
    poll()
    assert 3 in started(cfg) and not service.queue_waiting(cfg)


def test_critical_marker_survives_a_sibling_start_and_recovery_ignores_it(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 3
    for n in (1, 2, 3):
        approved(hub, n, str(n))
        if n != 3:
            priority(hub, n, "owner")
    with pipe() as (fd, _), ExitStack() as held:
        worker = cfg["_supervisor"] = supervisor.Worker(
            fd, tmp_path / "places", 1, "here", critical_ttls={"here": 180, "there": 180})
        marker = worker.critical_marker("here")
        assert worker.acquire(held)
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
        assert core.read(marker) == 280
        held.close()
        mark = worker.set_critical_wait
        changes = []

        def record(now=None):
            changes.append(now)
            mark(now)

        monkeypatch.setattr(worker, "set_critical_wait", record)
        # The first gets the place. Take it elsewhere before the next claim.
        enqueue = runner.enqueue

        def take_next(*args, **kwargs):
            result = enqueue(*args, **kwargs)
            assert marker.exists()
            return result

        monkeypatch.setattr(runner, "enqueue", take_next)
        acquire = worker.acquire

        def occupy(stack, **kwargs):
            if started(cfg) and not changes:
                assert acquire(held)
            return acquire(stack, **kwargs)

        monkeypatch.setattr(worker, "acquire", occupy)
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200)
        assert started(cfg) == [1] and changes == [200] and core.read(marker) == 380
        held.close()
        hub.event(2, "draft")
        hub.event(3, "draft")
        monkeypatch.setattr(worker, "critical_waiting", lambda _: pytest.fail("checked a marker"))
        assert service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 300)
        assert not marker.exists()


@contextmanager
def remote(folder):
    """One synthetic API request at a time, shared even across service restarts."""
    with core.lock(folder / "fake.lock", wait=True):
        hub = Hub(core.load_config(folder / "lifecycle.json"))
        path = folder / "fake.json"
        fields = ("issues", "events_by_issue", "comments_by_issue", "prs")
        if path.exists():
            data = core.read(path)
            hub.counter = data["counter"]
            for name in fields:
                setattr(hub, name, dict(data[name]))
            for attempt in data["attempts"]:
                hub.bound_workflow(identity=attempt)
        yield hub
        core.save(path, dict(counter=hub.counter, attempts=[r[0] for r in hub.workflow_attempts],
                             **{name: list(getattr(hub, name).items()) for name in fields}))


class LocalClient:
    def __init__(self, folder, role="runner"):
        self.folder, self.role = folder, role

    def __getattr__(self, method):
        if method not in {"issue", "comments", "events", "pages", "set_state", "notify"}:
            raise AttributeError(method)

        def call(*args):
            with remote(self.folder) as hub:
                return getattr(hub.client(self.role), method)(*args)
        return call

    def push(self, tool, config, head):
        self.head = head

    def request(self, method, path, data=None):
        with remote(self.folder) as hub:
            if method == "POST" and path == "/pulls":
                number = 100 + int(data["head"].split("-")[1])
                repo = {"full_name": hub.cfg["repository"]}
                pr = hub.prs[number] = dict(
                    number=number, state="open", merged=False, node_id=str(number), body=data["body"],
                    head=dict(sha=self.head, ref=data["head"], repo=repo),
                    base=dict(ref=data["base"], repo=repo), user={"login": hub.cfg["actors"]["runner"]})
                return pr
            if path.endswith("/reviews"):
                return {}
            value = hub.client(self.role).request(method, path, data)
            if method == "POST" and path.endswith("/comments"):
                value["html_url"] = "https://github.com/example/project/issues/1#issuecomment-1"
            return value


PROBE = """
import sys
sys.path[:0] = sys.argv[1:3]
from test_lifecycle_parallel import probe
probe(*sys.argv[3:])
"""


def launch(cmd, **options):
    assert cmd[1] == "-I" and options["start_new_session"]
    assert "synthetic-secret" not in " ".join(cmd)
    env = options.get("env", os.environ)
    assert "FOREIGN_TOKEN" not in env
    options["env"] = {k: v for k, v in env.items() if k in (
        "HOME", "PATH", "TMPDIR", "LANG", "_ADT_SUPERVISOR", "RUNNER_GITHUB_TOKEN")}
    return subprocess.Popen([sys.executable, "-I", "-c", PROBE, str(ROOT), str(ROOT / "tests"),
                             *cmd[2:]], **options)


def probe(script, *args):
    """Use the real isolated service and child paths with only local transports."""
    import conftest

    serving = Path(script).name == "service.py"
    folder = Path(args[1] if serving else args[0]).parent
    patch = pytest.MonkeyPatch()
    conftest.build_boundary.__wrapped__(patch, folder).patch(runner)
    service.runner_module = lambda: runner
    runner._LIFECYCLE = core
    core.GitHub = lambda cfg, role="runner", **kw: LocalClient(folder, role)
    service.fetch_target = lambda cfg: service.git(cfg, "rev-parse", "main").stdout.strip()
    api = runner.integration_api()
    api.client_for = lambda *a: LocalClient(folder)
    api.category = lambda *a: ([], "standard")
    api.merge_evidence = lambda *a: "pending"

    def draft(tool, config, job, cfg, opts, client, url, *, saved=None):
        return {"chosen_tier": "standard"}, api.body_for(tool, config, job, cfg, opts, url)

    api.draft = draft
    if serving:
        parallel.subprocess = SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL)
        poll = service.poll

        def quick(cfg, client, **kw):
            cfg["poll_seconds"] = 0.1
            return poll(cfg, client, **kw)

        service.poll = quick
        raise SystemExit(service.main(list(args)))
    assert "_ADT_SUPERVISOR" not in os.environ
    assert os.environ["RUNNER_GITHUB_TOKEN"] == "synthetic-secret"
    lock = core.lock

    def watch(path, **kwargs):
        if Path(path).name == "outbox.lock" and (folder / "go1").exists():
            (folder / "flushing").touch()
        return lock(path, **kwargs)

    core.lock = watch
    parallel.build(*args)


AGENT = """
import json, os, sys, time
from pathlib import Path
assert "RUNNER_GITHUB_TOKEN" not in os.environ and "FOREIGN_TOKEN" not in os.environ
if "--version" in sys.argv:
    print("codex-cli VERSION")
    sys.exit(0)
root = Path(__file__).parent
number = Path.cwd().name.split("-")[1]
review = "read-only" in sys.argv
role = "reviewer" if review else "worker"
with (root / (role + number)).open("a") as f:
    f.write("start\\n")
if not review:
    deadline = time.monotonic() + 30
    while not (root / ("go" + number)).exists() and not (root / "finish-all").exists():
        assert time.monotonic() < deadline
        time.sleep(.02)
    if (root / ("fail" + number)).exists():
        sys.exit(1)
    Path(number + ".txt").write_text("done")
answer = dict(summary="done", tests=[], limitations=[], status="ready_for_review")
if review:
    answer.update(status="ready_for_integration", findings=[])
Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(json.dumps(answer))
""".replace("VERSION", CLI_VERSION)


def until(ready):
    deadline = time.monotonic() + 30
    while not ready():
        assert time.monotonic() < deadline
        time.sleep(.03)


@pytest.fixture
def running(tmp_path, monkeypatch, request):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg, _, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"], limit = getattr(request, "param", (3, 2))
    save_config(cfg)
    settings(cfg, "runner_config", {"enabled": True, "declared_tier": "standard"})
    template = core.read(cfg["runner_config"])
    use_fake(template, tmp_path, AGENT)
    core.save(cfg["runner_config"], template)
    _, (entry,) = supervisor.load(repo_list(tmp_path, cfg))
    monkeypatch.setenv("RUNNER_GITHUB_TOKEN", "synthetic-secret")
    monkeypatch.setenv("FOREIGN_TOKEN", "synthetic-secret")
    monkeypatch.setattr(supervisor, "subprocess", SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL))
    processes = []
    places = tmp_path / "places"
    with pipe() as (fd, stop):
        def start():
            process = supervisor.start(entry, {"FOREIGN_TOKEN"}, fd, places, limit)
            processes.append(process)
            return process

        try:
            yield cfg, start, stop, supervisor.Worker(fd, places, limit, entry.binding)
        finally:
            stop.close()
            (tmp_path / "finish-all").touch()
            for process in processes:
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            parallel.live_jobs(Path(cfg["state_dir"]), wait=True)


@pytest.mark.parametrize("running", [(3, 2), (2, 3)], indirect=True)
def test_two_real_builds_keep_places_across_service_death_and_reach_pr(tmp_path, running):
    cfg, start, stop, worker = running
    with remote(tmp_path) as hub:
        approved(hub, 1, "1.txt", heavy=True)
        approved(hub, 2, "2.txt", heavy=True)
        approved(hub, 3, "3.txt")
        approved(hub, 4, "4.txt")
        approved(hub, 5, "./1.txt")
        approved(hub, 6)
    first = start()
    until(lambda: all((tmp_path / f"worker{n}").exists() for n in (1, 3)))
    assert sorted(started(cfg)) == [1, 3]
    first.kill()
    first.wait(timeout=10)
    with ExitStack() as held:
        if worker.limit == 3:
            assert worker.acquire(held)
        assert not worker.acquire(held)
        with core.lock(worker.folder / "heavy-build-0.lock") as free:
            assert not free
    previous = service.heartbeat(cfg)
    second = start()
    until(lambda: service.heartbeat(cfg) != previous)
    assert sorted(started(cfg)) == [1, 3]
    with remote(tmp_path) as hub:
        assert all(core.state(hub.issues[n]) == "approved" for n in (2, 4, 5, 6))
    for n in (5, 6):
        assert service.queue_waiting(cfg)[n] == {"story": 1}
    stop.close()
    (tmp_path / "go3").touch()
    until(lambda: (tmp_path / "reviewer3").exists())
    assert second.poll() is None
    (tmp_path / "go1").touch()
    assert second.wait(timeout=30) == 0
    assert {j["integration"]["pr"] for j in service.jobs(cfg)} == {101, 103}
    assert len({c["branch"] for c in claims(cfg) if c["stage"] == "finished"}) == 2
    for n in (1, 3):
        for phase in ("worker", "reviewer"):
            assert (tmp_path / f"{phase}{n}").read_text() == "start\n"
    assert not parallel.live_jobs(Path(cfg["state_dir"]))
    with pipe() as (fd, _), ExitStack() as held:
        next_worker = supervisor.Worker(fd, worker.folder, 2, worker.binding)
        assert next_worker.acquire(held, heavy=True) and next_worker.acquire(held)


def test_service_polls_while_agents_run_and_drains_on_term(tmp_path, running):
    cfg, start, _, _ = running
    with remote(tmp_path) as hub:
        approved(hub, 1, "1.txt")
        approved(hub, 2, "2.txt")
    process = start()
    until(lambda: (tmp_path / "worker1").exists() and (tmp_path / "worker2").exists())
    with remote(tmp_path) as hub:
        hub.event(1, "draft")
        approved(hub, 7, "7.txt")
    (tmp_path / "go1").touch()
    until(lambda: (tmp_path / "worker7").exists())
    assert not (tmp_path / "reviewer1").exists()
    (tmp_path / "fail7").touch()
    (tmp_path / "go7").touch()
    until(lambda: any(j["status"] == "failed" for j in service.jobs(cfg)))
    process.terminate()
    (tmp_path / "go2").touch()
    assert process.wait(timeout=30) == 0
    jobs = {j["github_number"]: j for j in service.jobs(cfg)}
    assert jobs[1]["owner_withdrew"] and jobs[2]["integration"]["pr"] == 102
    assert jobs[7]["status"] == "failed"
    assert not parallel.live_jobs(Path(cfg["state_dir"]))
    assert all(b"synthetic-secret" not in p.read_bytes()
               for p in Path(cfg["state_dir"]).rglob("*") if p.is_file())


def test_build_waits_for_outbox_and_another_rejection_is_issue_local(tmp_path, running):
    cfg, start, stop, _ = running
    with remote(tmp_path) as hub:
        approved(hub, 1, "1.txt")
        hub.issue(2, "draft")
    process = start()
    until(lambda: (tmp_path / "worker1").exists())
    stop.close()
    with core.lock(Path(cfg["state_dir"]) / "outbox.lock", wait=True):
        bad = rejected(cfg, issue=2)
        (tmp_path / "go1").touch()
        until(lambda: (tmp_path / "flushing").exists())
        assert process.poll() is None and not (tmp_path / "reviewer1").exists()
    assert process.wait(timeout=30) == 0
    job, = service.jobs(cfg)
    assert job["integration"]["pr"] == 101 and not job["lifecycle_unsynced"]
    if core.read(bad)["status"] == "pending":
        with pytest.raises(core.TransitionRejected):
            core.flush(cfg, LocalClient(tmp_path))
    assert core.read(bad)["status"] == "conflict"


def test_sync_only_reports_its_own_rejections(tmp_path):
    cfg = dict(policy(tmp_path), max_parallel_stories=2)
    save_config(cfg)
    hub = Hub(cfg)
    hub.issue(1, "draft")
    hub.issue(2)
    approval = hub.events_by_issue[2][-1]
    hub.event(2, "dispatched", "runner")
    bad = rejected(cfg, issue=1)
    job = dict(id="other", status="running_worker", round=1,
               assignment={"lifecycle": {"issue": 2, "event": approval["id"]}})
    core.sync_job(cfg["config_path"], job, hub.client())
    assert not job["lifecycle_unsynced"] and core.state(hub.issues[2]) == "in-progress"
    assert core.read(bad)["status"] == "pending"
    with pytest.raises(core.TransitionRejected):
        core.flush(cfg, hub.client())
    assert core.read(bad)["status"] == "conflict"


def fake_builds(monkeypatch, launches, *, stopping=False):
    def start(cmd, **kwargs):
        launches.append(int(cmd[4].split("-")[1]))
        return SimpleNamespace(poll=lambda: None if stopping else 1, wait=lambda: -15 if stopping else 1)

    monkeypatch.setattr(parallel, "subprocess", SimpleNamespace(Popen=start, DEVNULL=subprocess.DEVNULL))


def test_empty_builds_yield_to_new_work_and_stop_after_two_retries(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 2
    for number in (1, 2, 3):
        approved(hub, number, str(number))
    launches = []
    fake_builds(monkeypatch, launches)
    for poll in range(6):
        cfg.pop("_builds", None)  # Lose every child handle on restart.
        service.poll(cfg, hub.client(), full_list=True)
        if poll == 1:
            assert 3 in launches
            close(hub, 3)
    for number in (1, 2):
        assert launches.count(number) == 3
        assert core.state(hub.issues[number]) == "blocked"
        notices = [c["body"] for c in hub.comments_by_issue[number] if "without saving" in c["body"]]
        assert len(notices) == 1 and "re-approve" in notices[0] and str(tmp_path) not in notices[0]
    assert all(c["stage"] == "finished" for c in claims(cfg))


def test_shutdown_and_a_new_runner_save_do_not_spend_retries(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 2
    launches = []
    fake_builds(monkeypatch, launches, stopping=True)
    builds = cfg["_builds"] = parallel.Builds(cfg)
    with builds.monitor(True):
        service.poll(cfg, hub.client(), full_list=True)
        builds.stopping = True
    cfg.pop("_builds")
    fake_builds(monkeypatch, launches)
    for _ in range(3):
        service.poll(cfg, hub.client(), full_list=True)
    assert launches == [1] * 4
    task = next((Path(cfg["state_dir"]) / "jobs").glob("*/runner-state/tasks/*.json"))
    core.save(task, dict(core.read(task), updated_at=core.now()))
    for _ in range(4):
        service.poll(cfg, hub.client(), full_list=True)
    assert launches == [1] * 7 and core.state(hub.issues[1]) == "blocked"


def test_dependency_conflict_waits_for_the_affected_runner(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 2
    approved(hub, 1, "one")
    service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
    claim, = claims(cfg)
    path = Path(cfg["state_dir"]) / "claims" / (claim["job"] + ".json")
    add(hub, 3, "**Files:** three\n## Dependencies\nDepends on #1.")
    decide = core.decision_records

    def conflict(cfg, client, issue, *args, **kwargs):
        if issue["number"] == 1 and not kwargs.get("ignore_conflicts"):
            raise core.WorkflowRecordConflict(1, claim["event"])
        return decide(cfg, client, issue, *args, **kwargs)

    monkeypatch.setattr(core, "decision_records", conflict)
    lock = Path(claim["config"]).parent / "runner-state" / "runner.lock"
    with core.lock(lock) as acquired:
        assert acquired
        service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
        assert core.read(path) == claim
        core.save(path, dict(claim, head="a" * 40))
    service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
    saved = core.read(path)
    assert saved["error"] == "workflow_record_conflict" and saved["head"] == "a" * 40


def test_label_change_defers_only_its_own_outbox_until_stable(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 2
    hub.issue(1, "draft")
    hub.issues[1]["labels"].append({"name": "status:dispatched"})
    hub.issue(2, "draft")
    approved(hub, 3, "three")
    pending = [rejected(cfg, job=job) for job in ("first", "second")]
    other = rejected(cfg, issue=2)
    service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
    assert all(core.read(p)["status"] == "pending" for p in pending)
    assert core.read(other)["status"] == "conflict" and started(cfg) == [3]
    with pytest.raises(core.StatusLabelError):
        core.flush(dict(cfg, max_parallel_stories=1), hub.client())
    for labels in ([], [{"name": "status:unknown"}]):
        hub.issues[1]["labels"] = labels
        with pytest.raises(core.StatusLabelError):
            core.flush(cfg, hub.client())
    hub.issues[1]["labels"] = [{"name": "status:draft"}]
    service.flush_outbox(cfg, hub.client())
    assert any(core.read(p)["status"] == "conflict" for p in pending)


@pytest.mark.parametrize("action", ["run-once", "enqueue-only"])
def test_only_parallel_dispatch_commands_share_service_exclusion(tmp_path, monkeypatch, action):
    cfg, _, _ = configured_service(tmp_path, monkeypatch)
    args = ["--config", cfg["config_path"]]
    calls = []
    monkeypatch.setattr(service, "run_loop", lambda *a, **kw: calls.append(a[2]))
    with core.lock(Path(cfg["state_dir"]) / "serve.lock") as held:
        assert held
        save_config(dict(cfg, max_parallel_stories=2))
        assert service.main([*args, "status"]) == 0
        with pytest.raises(core.Unavailable, match="already running"):
            service.main([*args, action])
        assert not calls
        save_config(dict(cfg, max_parallel_stories=1))
        assert service.main([*args, action]) == 0 and calls == [action]


@pytest.mark.parametrize("scope", [
    "src/{parser,lexer}.py", "src/]", "src/@(parser|lexer)", "src/!parser",
    "src/a\n  **Files:** src/b", "src/a\n\t**Files:** src/b",
])
def test_pattern_or_indented_duplicate_runs_alone(scope):
    assert parallel.files("**Files:** " + scope) == ["*"]


def test_shared_place_wait_clears_former_overlap(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 2
    approved(hub, 1, "same")
    approved(hub, 2, "same")
    with pipe() as (fd, _), ExitStack() as held:
        worker = cfg["_supervisor"] = supervisor.Worker(fd, tmp_path / "places", 1, "here")
        service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
        assert service.queue_waiting(cfg) == {2: {"story": 1}}
        close(hub, 1)
        assert worker.acquire(held)
        service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
        assert not service.queue_waiting(cfg) and core.state(hub.issues[2]) == "approved"


def test_waiting_story_reserves_nothing(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 3
    approved(hub, 1, "one")
    approved(hub, 2)
    approved(hub, 3, "two")
    service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
    assert sorted(started(cfg)) == [1, 3] and service.queue_waiting(cfg) == {2: {"story": 1}}


@pytest.mark.parametrize("action", ["run-once", "enqueue-only"])
def test_no_separate_dispatch_beside_a_build_left_by_a_stopped_service(tmp_path, monkeypatch, action):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    service.poll(cfg, hub.client(), run_jobs=False, full_list=True)
    save_config(dict(cfg, max_parallel_stories=2))
    calls = []
    monkeypatch.setattr(service, "run_loop", lambda *a, **kw: calls.append(a[2]))
    args = ["--config", cfg["config_path"], action]
    lock = next((Path(cfg["state_dir"]) / "jobs").glob("*/runner-state")) / "runner.lock"
    with core.lock(lock) as held:
        assert held
        with pytest.raises(core.Unavailable, match="still running"):
            service.main(args)
        assert not calls
    assert service.main(args) == 0 and calls == [action]


@pytest.mark.parametrize("indent,expected", [("", ["a.py"]), ("   ", ["a.py"]), ("    ", ["*"]), ("\t", ["*"])])
def test_files_line_in_an_indented_code_block_is_not_a_declaration(indent, expected):
    assert parallel.files("## Example\n\n" + indent + "**Files:** a.py") == expected


def test_stop_during_fetch_leaves_dispatch_unpublished(tmp_path, monkeypatch):
    cfg, hub, _ = configured_service(tmp_path, monkeypatch)
    cfg["max_parallel_stories"] = 2
    fetch = service.fetch_target

    def stopping(cfg):
        cfg["_builds"].stopping = True
        return fetch(cfg)

    monkeypatch.setattr(service, "fetch_target", stopping)
    service.poll(cfg, hub.client(), full_list=True)
    assert core.state(hub.issues[1]) == "approved"
    assert claims(cfg)[0]["stage"] == "claimed" and not started(cfg)
    assert not list((Path(cfg["state_dir"]) / "outbox").glob("*.json"))


def again(cfg, hub, at, *, worker=None, run_jobs=True):
    """Poll as a restarted service, with the configuration on disk."""
    fresh = dict(core.load_config(cfg["config_path"]), config_path=cfg["config_path"])
    if worker:
        fresh["_supervisor"] = worker
    service.poll(fresh, hub.client(), run_jobs=run_jobs, full_list=True, clock=lambda: at)
    return service.jobs(cfg)[0]


@pytest.fixture
def corrected(tmp_path, monkeypatch, request):
    """A failed check queued a correction. Builds run in place of their child process."""
    options = trunk(tmp_path, monkeypatch) if getattr(request, "param", None) else {}
    cfg, hub, tool, calls = open_runner_pr(tmp_path, monkeypatch, **options)
    save_config(dict(cfg, max_parallel_stories=2))
    assert again(cfg, hub, 200)["status"] == "queued" and len(calls) == 2
    monkeypatch.setattr(tool.integration_api(), "merge_evidence", lambda *args: "pending")
    spawned = []

    class Child:
        def __init__(self, command, *, pass_fds, **kwargs):
            spawned.append(command[4])
            fds = [os.dup(fd) for fd in pass_fds]
            with monkeypatch.context() as patch:
                patch.setattr(parallel.signal, "signal", lambda *args: None)
                patch.setattr(tool, "execute", self.execute)
                parallel.build(*command[3:-len(fds)], *map(str, fds))
            for fd in fds:
                with suppress(OSError):  # The runner closes its own lock.
                    os.close(fd)

        def execute(self, *args):
            spawned.append(args[-1])
            return execute(*args)

        def poll(self):
            return 0

    execute = tool.execute
    monkeypatch.setattr(tool, "execute", lambda *args: pytest.fail("built inside the poll"))
    monkeypatch.setattr(parallel, "subprocess", SimpleNamespace(Popen=Child, DEVNULL=subprocess.DEVNULL))
    return cfg, hub, tool, spawned


@pytest.mark.parametrize("corrected", [None, "trunk"], indirect=True)
@pytest.mark.parametrize("crowded", [False, True])
def test_queued_correction_builds_in_its_own_process_and_place(tmp_path, corrected, monkeypatch, crowded):
    cfg, hub, tool, spawned = corrected
    job, = service.jobs(cfg)
    monkeypatch.setattr(service, "heavy_story", lambda task: True)
    with pipe() as (fd, _):
        worker = supervisor.Worker(fd, tmp_path / "places", 2, "")

        def poll(at):
            again(cfg, hub, at, worker=worker)

        if crowded:
            with monkeypatch.context() as patch:
                patch.setattr(parallel, "live_jobs", lambda *a, **kw: {"one": 11, "two": 12})
                poll(300)
            with core.lock(worker.folder / "heavy-build-0.lock") as held:
                assert held
                poll(400)
        assert not spawned and service.jobs(cfg)[0]["status"] == "queued"
        build = parallel.build

        def in_place(*args):
            for name in ("build-0.lock", "heavy-build-0.lock"):
                with core.lock(worker.folder / name) as free:
                    assert not free
            assert len(args) == 6  # Config, job, binding, then two places and the runner lock.
            hub.calls.clear()
            build(*args)
            assert ("GET", "/", None) not in hub.calls  # Its branch is saved.

        monkeypatch.setattr(parallel, "build", in_place)
        poll(500)
    assert spawned == [job["id"], "worker", "reviewer"]
    after, = service.jobs(cfg)
    assert after["reviewed_head"] == hub.prs[9]["head"]["sha"] != job["head_commit"]
    claim, = claims(cfg)
    assert claim["stage"] == "finished" and core.state(hub.issues[1]) == "pr-open"
    # The checked review still syncs when only this story's entries are flushed.
    monkeypatch.setattr(tool.integration_api(), "merge_evidence", lambda *args: "pass")
    assert again(cfg, hub, 600)["integration"]["reason"] == "owner_merge_required"
    assert any(r["kind"] == "review" and r["commit"] == after["reviewed_head"] and r["pr"] == 9
               for r in core.records(cfg, hub.comments_by_issue[1], 1))


@pytest.mark.parametrize("live", [False, True])
def test_correction_keeps_its_files_and_does_not_wait_for_itself(corrected, monkeypatch, live):
    cfg, hub, tool, spawned = corrected
    job, = service.jobs(cfg)
    approved(hub, 2)  # No Files line on either story: both need everything.
    if live:
        with tool.lock(Path(cfg["state_dir"], "jobs", job["id"], "runner-state", "runner.lock")) as held:
            assert held
            again(cfg, hub, 300)
        assert not spawned
    else:
        again(cfg, hub, 300)
        assert spawned == [job["id"], "worker", "reviewer"]
    assert service.queue_waiting(cfg) == {2: {"story": 1}} and started(cfg) == [1]


def test_open_pr_is_checked_while_builds_hold_every_place(tmp_path, corrected, monkeypatch):
    cfg, hub, tool, spawned = corrected
    again(cfg, hub, 300)
    reads = []
    monkeypatch.setattr(tool.integration_api(), "merge_evidence", lambda *args: reads.append(1) or "pending")
    with pipe() as (fd, _), ExitStack() as held:
        worker = supervisor.Worker(fd, tmp_path / "places", 1, "")
        assert worker.acquire(held)
        again(cfg, hub, 400, worker=worker)
    assert reads and len(spawned) == 3


def test_queued_correction_can_be_withdrawn_but_a_live_one_ends_itself(corrected):
    cfg, hub, tool, spawned = corrected
    before, = service.jobs(cfg)
    hub.event(1, "draft")
    with tool.lock(Path(cfg["state_dir"], "jobs", before["id"], "runner-state", "runner.lock")) as held:
        assert held
        assert again(cfg, hub, 300) == before
    stopped = again(cfg, hub, 400)
    assert stopped["status"] == "needs_owner" and stopped["owner_withdrew"] and stopped["continuation"]
    assert not spawned and core.state(hub.issues[1]) == "draft"


def test_edited_and_restored_story_stays_suspended(corrected):
    cfg, hub, tool, spawned = corrected
    approved(hub, 2, "two")
    close(hub, 1)
    hub.prs[9]["state"] = "closed"
    again(cfg, hub, 300, run_jobs=False)
    body = hub.issues[2]["body"]
    hub.issues[2]["body"] += " Changed."
    again(cfg, hub, 400)
    hub.issues[2]["body"] = body
    again(cfg, hub, 500)
    assert not spawned and [c["stage"] for c in claims(cfg) if c["issue"] == 2] == ["suspended"]


def test_reopened_queued_stories_build_in_their_own_processes_without_a_deadlock(tmp_path, corrected, monkeypatch):
    cfg, hub, tool, spawned = corrected
    close(hub, 1)
    hub.prs[9]["state"] = "closed"
    for number, at in ((2, 300), (3, 400)):  # Both change the same file.
        approved(hub, number, "two")
        again(cfg, hub, at, run_jobs=False)
        close(hub, number)
        again(cfg, hub, at + 50)
    assert sorted(started(cfg)) == [1, 2, 3] and not spawned
    for number in (2, 3):
        hub.issues[number].update(state="open", closed_at=None)
    with pipe() as (fd, _):
        worker = supervisor.Worker(fd, tmp_path / "places", 1, "")
        build = parallel.build

        def in_place(*args):
            assert len(args) == 5  # Config, job, binding, then its place and the runner lock.
            build(*args)

        monkeypatch.setattr(parallel, "build", in_place)
        again(cfg, hub, 500, worker=worker)
    assert spawned[0].startswith("issue-2-") and not any(s.startswith("issue-3-") for s in spawned)
