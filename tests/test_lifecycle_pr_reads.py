"""Poll PR reads and permission failures use only synthetic GitHub clients."""

import io
from pathlib import Path
from types import SimpleNamespace
import urllib.error

import pytest

from lifecycle import app_tokens, core, service, upgrade
from test_lifecycle import Hub, configured_service, owner_merge_fixture, policy, pr_fixture
from test_story_queue import add, claims, started


def track_reads(monkeypatch, *clients):
    reads = []

    def track(client, original, method, path, *args):
        if method == "GET" and path.startswith("/pulls"):
            reads.append((path, client.role, getattr(client, "token_options", {})))
        return original(*args)

    for client in clients:
        def request(method, path, data=None, *, client=client, original=client.request):
            return track(client, original, method, path, method, path, data)

        def pages(path, *, client=client, original=client.pages):
            return track(client, original, "GET", path, path)

        monkeypatch.setattr(client, "request", request)
        monkeypatch.setattr(client, "pages", pages)
    return reads


def pending_pr(tmp_path, monkeypatch):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    path, = (Path(cfg["state_dir"]) / "jobs").glob("*/runner-state/tasks/*.json")
    job = runner.read(path)
    job.update(status="needs_owner", integration={"pr": 77, "stage": "owner"})
    runner.save(path, job)
    hub.event(1, "needs-owner", "runner")
    hub.prs[77] = {"number": 77, "state": "open", "merged": False}
    return cfg, hub


def pending_cleanup(tmp_path, cfg, hub):
    pr = pr_fixture(cfg, hub)
    pr.update(merged=False, state="closed")
    hub.event(1, "pr-open", "workflow")
    hub.event(1, "merged", "workflow")
    hub.issues[1]["state"] = "closed"
    record = core.public_record(cfg, 1, "pr-7", 0, "merged", pr=7, commit="b" * 40)
    record.update({"from": "pr-open", "actor": cfg["actors"]["workflow"]})
    hub.comments_by_issue[1].append({
        "user": {"login": cfg["actors"]["workflow"]}, "body": core.record_body(record),
    })
    claim, = claims(cfg)
    # A real local branch distinct from main forces cleanup to verify the PR.
    service.git(cfg, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-qm", "not an ancestor", "--allow-empty", worktree=claim["worktree"])
    claim["stage"] = "finished"
    core.save(Path(cfg["state_dir"]) / "claims" / (claim["job"] + ".json"), claim)
    assert Path(claim["worktree"]).is_relative_to(tmp_path)


def pending_backfill(cfg, hub):
    hub.prs.pop(77)
    owner_merge_fixture(cfg, hub)
    hub.issues[1]["state"] = "closed"


def queue_owner_merge(cfg, hub, role="runner"):
    pr = owner_merge_fixture(cfg, hub)
    return core.queue(cfg, core.public_record(cfg, 1, "pr-7", 0, "merged", pr=7,
                                             commit=pr["merge_commit_sha"]), role=role)


@pytest.mark.parametrize("scenario,expected", [
    ("slot", ["/pulls/77"]),
    ("continuation", ["/pulls/77"]),
    ("cleanup", ["/pulls/7"]),
    ("backfill", ["/pulls?state=closed", "/pulls/7", "/pulls/7"]),
    ("flush", ["/pulls/7"]),
])
def test_poll_pr_reads_use_product(tmp_path, monkeypatch, scenario, expected):
    cfg, hub = pending_pr(tmp_path, monkeypatch)
    if scenario == "slot":
        add(hub, 2)
    elif scenario == "continuation":
        hub.event(1, "approved")
        hub.approve()
    elif scenario == "cleanup":
        pending_cleanup(tmp_path, cfg, hub)
    elif scenario == "backfill":
        pending_backfill(cfg, hub)
    else:
        queue_owner_merge(cfg, hub)

    runner = hub.client()
    product = hub.client("product")
    reads = track_reads(monkeypatch, runner, product)
    service.poll(cfg, runner, run_jobs=False, clock=lambda: 200, pr_client=product)

    # Check outside story_boundary, which isolates assertion failures inside it.
    assert [path for path, _, _ in reads] == expected
    assert all("pull_requests" in app_tokens.permissions(role, **options)
               for _, role, options in reads)
    if scenario == "slot":
        assert started(cfg) == [1]
        assert next(claim["waiting"] for claim in claims(cfg) if claim["issue"] == 2) == {"story": 1}
    elif scenario == "continuation":
        assert claims(cfg)[-1]["error"] == "pr_open_reapproval"
    elif scenario == "cleanup":
        assert claims(cfg)[0]["cleanup_pending"] == "branch_not_verified_merged"
    else:
        assert core.state(hub.issues[1]) == "merged"


def active_job_with_pending_owner_merge(tmp_path, monkeypatch):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    del hub.issues[1]
    add(hub, 2)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    claim, = claims(cfg)
    job_path, = (Path(cfg["state_dir"]) / "jobs").glob("*/runner-state/tasks/*.json")
    job = runner.read(job_path)
    # Recover an existing interrupted phase without starting a new worker.
    job["status"] = "running_worker"
    runner.save(job_path, job)
    hub.event(2, "in-progress", "runner")
    pending = queue_owner_merge(cfg, hub)
    cfg["app_auth"] = {"product": {}}
    return cfg, hub, runner, claim, job_path, pending


def test_runner_job_sync_reuses_the_poll_product_reader(tmp_path, monkeypatch):
    cfg, hub, runner, claim, job_path, pending = active_job_with_pending_owner_merge(tmp_path, monkeypatch)
    writer = hub.client()
    reader = hub.client("product")
    request = reader.request
    refusals = []
    product_constructions = []

    def refuse_once(method, path, data=None):
        if method == "GET" and path == "/pulls/7" and not refusals:
            refusals.append(path)
            raise core.PermissionRefused("GitHub refused a read")
        return request(method, path, data)

    def construct(cfg, role="runner"):
        if role == "product":
            product_constructions.append(role)
            return reader
        return writer

    monkeypatch.setattr(reader, "request", refuse_once)
    monkeypatch.setattr(core, "GitHub", construct)
    reads = track_reads(monkeypatch, writer, reader)
    service.poll(cfg, writer, clock=lambda: 200, pr_client=core.pull_request_client(cfg))

    assert refusals == ["/pulls/7"]
    assert product_constructions == ["product"]
    assert [path for path, _, _ in reads] == ["/pulls/7", "/pulls/7"]
    assert all("pull_requests" in app_tokens.permissions(role, **options)
               for _, role, options in reads)
    assert core.read(pending)["status"] == "synced"
    assert runner.read(job_path)["status"] == "interrupted"
    assert "_lifecycle_sync_job" not in core.read(claim["config"])


def test_indirect_product_setup_failure_aborts_poll_after_durable_job_save(tmp_path, monkeypatch):
    cfg, hub, runner, _, job_path, pending = active_job_with_pending_owner_merge(tmp_path, monkeypatch)
    hub.issue(3, "in-review")
    earlier = core.public_record(cfg, 3, "earlier-work", 0, "needs-owner")
    earlier["timestamp"] = "2026-01-01T00:00:00+00:00"
    early_outbox = core.queue(cfg, earlier)
    add(hub, 4)
    # The approval attempt was already verified before this PR-read outage.
    core.decision_records(cfg, hub.client(), hub.issues[4])

    writer = hub.client()
    product = hub.client("product")
    issue = writer.issue
    missing = core.Unavailable("synthetic Product construction failure")
    interrupted = []
    builds = []

    def issue_read(number):
        if number == 3 and not interrupted:
            interrupted.append(number)
            raise core.Unavailable("earlier issue read failed")
        return issue(number)

    def construct(cfg, role="runner"):
        if role == "runner":
            return writer
        builds.append(role)
        if builds == ["product"]:
            assert runner.read(job_path)["status"] == "interrupted"
            raise missing
        return product

    monkeypatch.setattr(writer, "issue", issue_read)
    monkeypatch.setattr(core, "GitHub", construct)
    pr_client = core.pull_request_client(cfg)
    with pytest.raises(core.Unavailable) as failure:
        service.poll(cfg, writer, clock=lambda: 200, pr_client=pr_client)
    assert failure.value is missing
    assert core.read(early_outbox)["status"] == "synced"
    assert core.read(pending)["status"] == "unsynced"
    assert runner.read(job_path)["status"] == "interrupted"
    assert core.state(hub.issues[4]) == "approved"
    assert started(cfg) == [2]
    assert service.heartbeat(cfg) == 100

    # The same process-level reader can retry construction on a later poll.
    service.poll(cfg, writer, run_jobs=False, clock=lambda: 300, pr_client=pr_client)
    assert builds == ["product", "product"]
    assert core.read(pending)["status"] == "synced"
    assert service.heartbeat(cfg) == 300


@pytest.mark.parametrize("site", ["enqueue", "phase"])
def test_indirect_product_setup_failure_defers_worker_without_launch(tmp_path, monkeypatch, site):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    del hub.issues[1]
    add(hub, 2)

    class InterruptedDispatch(BaseException):
        pass

    def stop_after_dispatch(*args, **kwargs):
        raise InterruptedDispatch

    if site == "enqueue":
        with monkeypatch.context() as patch:
            patch.setattr(runner, "enqueue", stop_after_dispatch)
            with pytest.raises(InterruptedDispatch):
                service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    else:
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    claim, = claims(cfg)
    before_heartbeat = service.heartbeat(cfg)
    job_dir = Path(cfg["state_dir"]) / "jobs" / claim["job"] / "runner-state"
    job_path = job_dir / "tasks" / (claim["job"] + ".json")
    receipt_path = job_dir / "receipts" / job_path.name
    before_job = core.read(job_path) if job_path.exists() else None
    before_receipt = receipt_path.read_bytes() if receipt_path.exists() else None
    pending = queue_owner_merge(cfg, hub)
    hub.issue(3, "in-review")
    earlier = core.public_record(cfg, 3, "earlier-work", 0, "needs-owner")
    earlier["timestamp"] = "2026-01-01T00:00:00+00:00"
    older_outbox = core.queue(cfg, earlier)
    add(hub, 4)
    # The approval attempt was already verified before this PR-read outage.
    core.decision_records(cfg, hub.client(), hub.issues[4])
    cfg["app_auth"] = {"product": {}}

    writer = hub.client()
    product = hub.client("product")
    issue = writer.issue
    missing = core.Unavailable("synthetic Product construction failure")
    interrupted, attempts, launches = [], [], []
    popen = runner.subprocess.Popen

    class AttemptedLaunch(BaseException):
        pass

    def intercept_spawn(args, *positional, **keywords):
        if args and args[0] == "/must-not-launch":
            launches.append(args[0])
            raise AttemptedLaunch
        return popen(args, *positional, **keywords)

    def issue_read(number):
        if number == 3 and not interrupted:
            interrupted.append(number)
            raise core.Unavailable("earlier issue read failed")
        return issue(number)

    def construct(cfg, role="runner"):
        if role == "runner":
            return writer
        attempts.append(core.read(job_path)["status"])
        if len(attempts) == 1:
            raise missing
        return product

    monkeypatch.setattr(runner.subprocess, "Popen", intercept_spawn)
    monkeypatch.setattr(writer, "issue", issue_read)
    monkeypatch.setattr(core, "GitHub", construct)
    pr_client = core.pull_request_client(cfg)
    with pytest.raises(core.Unavailable) as failure:
        service.poll(cfg, writer, clock=lambda: 200, pr_client=pr_client)
    assert failure.value is missing
    assert attempts == ["queued" if site == "enqueue" else "running_worker"]
    assert launches == []
    assert core.read(pending)["status"] == "unsynced"
    assert core.read(older_outbox)["status"] == "synced"
    assert core.read(job_path)["status"] == core.read(receipt_path)["status"] == "queued"
    if before_job is not None:
        assert core.read(job_path) == before_job
        assert receipt_path.read_bytes() == before_receipt
    assert not list((job_dir / "runs").glob("*/*"))
    assert core.state(hub.issues[2]) == "dispatched"
    assert core.state(hub.issues[4]) == "approved"
    assert started(cfg) == [2]
    assert service.heartbeat(cfg) == before_heartbeat

    with pytest.raises(AttemptedLaunch):
        service.poll(cfg, writer, clock=lambda: 300, pr_client=pr_client)
    assert launches == ["/must-not-launch"]
    assert core.read(pending)["status"] == "synced"


@pytest.mark.parametrize("site", ["verification_entry", "verification_command", "published_commit"])
def test_managed_sync_failure_stops_required_checks(tmp_path, monkeypatch, site):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    del hub.issues[1]
    add(hub, 2)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    claim, = claims(cfg)
    config_path = Path(claim["config"])
    runner_cfg = core.read(config_path)
    # Keep the build-user scratch folder from the fixture (#274); replace only the commands.
    runner_cfg["verification"] = {**runner_cfg.get("verification", {}),
                                  "commands": [["/usr/bin/true"]], "timeout_seconds": 3}
    core.save(config_path, runner_cfg)
    job_dir = Path(runner_cfg["state_dir"])
    job_path = job_dir / "tasks" / (claim["job"] + ".json")
    receipt_path = job_dir / "receipts" / job_path.name
    pending = queue_owner_merge(cfg, hub)
    hub.issue(3, "in-review")
    earlier = core.public_record(cfg, 3, "earlier-work", 0, "needs-owner")
    earlier["timestamp"] = "2026-01-01T00:00:00+00:00"
    core.queue(cfg, earlier)
    add(hub, 4)
    # The approval attempt was already verified before this PR-read outage.
    core.decision_records(cfg, hub.client(), hub.issues[4])
    cfg["app_auth"] = {"product": {}}
    writer, product = hub.client(), hub.client("product")
    issue = writer.issue
    popen = runner.subprocess.Popen
    missing = core.Unavailable("synthetic Product construction failure")
    attempts, children, roles = [], [], []

    class AttemptedCheck(BaseException):
        pass

    def execute(config, state, path, job, role):
        roles.append(role)
        assert role == "worker"
        job.update(status="running_worker", updated_at=runner.now())
        runner.save_job(config, path, job)
        (Path(config["worktree"]) / "result.txt").write_text("fixture result\n")
        return dict(status="ready_for_review", summary="Synthetic worker result",
                    tests=[], limitations=[])

    def intercept_spawn(args, *positional, **keywords):
        if args and args[0] == "/usr/bin/true":
            children.append(args[0])
            raise AttemptedCheck
        return popen(args, *positional, **keywords)

    def setup_site(job):
        if site == "published_commit":
            return any(r["state"] == "committed" for r in job.get("runner_commits", []))
        entries = job.get("verification_runs", [])
        return entries and (site == "verification_entry" or entries[-1]["results"])

    def issue_read(number):
        if number == 3 and not attempts and not setup_site(core.read(job_path)):
            raise core.Unavailable("earlier issue read failed")
        return issue(number)

    def construct(cfg, role="runner"):
        if role == "runner":
            return writer
        attempts.append(core.read(job_path))
        if len(attempts) == 1:
            raise missing
        return product

    monkeypatch.setattr(runner, "execute", execute)
    monkeypatch.setattr(runner.subprocess, "Popen", intercept_spawn)
    monkeypatch.setattr(writer, "issue", issue_read)
    monkeypatch.setattr(core, "GitHub", construct)
    pr_client = core.pull_request_client(cfg)
    with pytest.raises(core.Unavailable) as failure:
        service.poll(cfg, writer, clock=lambda: 200, pr_client=pr_client)
    assert failure.value is missing
    assert len(attempts) == 1 and setup_site(attempts[0])
    assert children == [] and roles == ["worker"]
    assert core.state(hub.issues[4]) == "approved"
    assert service.heartbeat(cfg) == 100
    assert core.read(pending)["status"] == "unsynced"
    before_job = core.read(job_path)
    assert before_job["status"] == "running_worker" and "child_pid" not in before_job
    assert before_job["runner_commits"][-1]["state"] == "committed"
    head = before_job["head_commit"]
    assert runner.git(runner_cfg, "rev-parse", "HEAD") == head
    assert runner.git(runner_cfg, "status", "--porcelain") == ""
    if site != "published_commit":
        entry, = before_job["verification_runs"]
        assert entry["status"] == "blocked" and entry["reason"] == "lifecycle_setup_unavailable"
        assert entry["results"] == [] or entry["results"][0]["status"] == "blocked"
        assert core.read(receipt_path)["verification_runs"] == [entry]
    assert not list((job_dir / "verification").glob("check-*"))

    # Observe recovery of the interrupted build alone after the outage clears.
    hub.issues[4]["state"] = "closed"
    service.poll(cfg, writer, clock=lambda: 300, pr_client=pr_client)
    assert len(attempts) == 2 and core.read(pending)["status"] == "synced"
    after_job = core.read(job_path)
    assert after_job["status"] == "interrupted" and after_job["head_commit"] == head
    if site != "published_commit":
        assert after_job["verification_runs"] == [entry]
    assert children == [] and roles == ["worker"]


@pytest.mark.parametrize("runner_app", [False, True])
def test_poll_without_product_app_keeps_ordinary_client(tmp_path, monkeypatch, runner_app):
    cfg, hub = pending_pr(tmp_path, monkeypatch)
    if runner_app:
        cfg["app_auth"] = {"runner": {}}
    add(hub, 2)
    client = hub.client()
    reads = track_reads(monkeypatch, client)
    service.poll(cfg, client, run_jobs=False, clock=lambda: 200,
                 pr_client=core.pull_request_client(cfg))
    assert reads == [("/pulls/77", "runner", {})]
    assert started(cfg) == [1]


def test_flush_workflow_keeps_workflow_client(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    path = queue_owner_merge(cfg, hub, "workflow")
    workflow = hub.client("workflow")
    product = hub.client("product")
    reads = track_reads(monkeypatch, workflow, product)
    core.flush(cfg, workflow, pr_client=product)
    assert reads == [("/pulls/7", "workflow", {})]
    assert core.read(path)["status"] == "synced"


@pytest.mark.parametrize("method,status,expected,invalidated", [
    ("GET", 403, "PermissionRefused", False),
    ("GET", 401, "Unavailable", True),
    ("POST", 403, "Unavailable", False),
])
def test_http_failures_keep_fixed_diagnostics(tmp_path, monkeypatch, method, status, expected, invalidated):
    wire = core.GitHub(policy(tmp_path), "product", token="synthetic-token")
    wire.identity_verified = True
    invalidations = []
    monkeypatch.setattr(wire, "invalidate_app_token", lambda: invalidations.append(True))

    def refuse(req, *, timeout):
        raise urllib.error.HTTPError(req.full_url, status, "private message", {},
                                     io.BytesIO(b"private response"))

    wire.opener = SimpleNamespace(open=refuse)
    path = "/pulls/7?view=private-query" if method == "GET" else "/issues/1/comments"
    with pytest.raises(core.Unavailable) as failure:
        wire.request(method, path)
    assert type(failure.value).__name__ == expected
    assert str(failure.value) == ("GitHub refused a read" if expected == "PermissionRefused"
                                  else "GitHub request rejected")
    assert bool(invalidations) is invalidated


@pytest.mark.parametrize("scenario", ["slot", "continuation", "cleanup", "backfill"])
def test_denied_service_pr_read_stops_before_admission(tmp_path, monkeypatch, scenario):
    wire = core.GitHub(policy(tmp_path), "product", token="synthetic-token")
    wire.identity_verified = True
    cfg, hub = pending_pr(tmp_path, monkeypatch)
    hub.prs[77]["state"] = "closed"
    if scenario == "continuation":
        hub.event(1, "approved")
        hub.approve()
    elif scenario == "cleanup":
        pending_cleanup(tmp_path, cfg, hub)
    elif scenario == "backfill":
        pending_backfill(cfg, hub)
    add(hub, 2)

    def refuse(req, *, timeout):
        raise urllib.error.HTTPError(req.full_url, 403, "private message", {}, None)

    wire.opener = SimpleNamespace(open=refuse)
    with pytest.raises(core.Unavailable) as failure:
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200, pr_client=wire)
    assert type(failure.value).__name__ == "PermissionRefused"
    assert started(cfg) == [1]
    assert core.state(hub.issues[2]) == "approved"


def test_serve_records_denied_slot_and_reports_recovery(tmp_path, monkeypatch):
    wire = core.GitHub(policy(tmp_path), "product", token="synthetic-token")
    wire.identity_verified = True
    cfg, hub = pending_pr(tmp_path, monkeypatch)
    add(hub, 2)
    failure_path = Path(cfg["state_dir"]) / "poll-failure.json"
    failures = []
    original_poll = service.poll
    clock = iter([200, 300])

    def request(req, *, timeout):
        if not failures:
            raise urllib.error.HTTPError(req.full_url, 403, "private message", {}, None)
        return io.BytesIO(b'{"state":"open"}')

    def poll(cfg, client, **kwargs):
        return original_poll(cfg, client, clock=lambda at=next(clock): at, **kwargs)

    class StopServing(Exception):
        pass

    def sleep(delay):
        if failures:
            raise StopServing
        failures.append(core.read(failure_path))
        assert core.state(hub.issues[2]) == "approved"

    wire.opener = SimpleNamespace(open=request)
    monkeypatch.setattr(service, "poll", poll)
    monkeypatch.setattr(service.time, "sleep", sleep)
    with pytest.raises(StopServing):
        service.run_loop(cfg, hub.client(), "serve", pr_client=wire)
    assert len(failures) == 1 and failures[0]["exception_class"] == "PermissionRefused"
    assert "private message" not in str(failures)
    journal = core.read(Path(cfg["state_dir"]) / "public-heartbeat.json")
    bodies = [entry["body"] for entry in hub.comments_by_issue[journal["issue"]]]
    assert any("exception class: PermissionRefused" in body for body in bodies)
    assert all("private message" not in body for body in bodies)
    assert not failure_path.exists()


@pytest.mark.parametrize("build_failure", [False, True])
def test_outbox_refusal_retries_and_product_construction_escapes(tmp_path, monkeypatch, build_failure):
    cfg = policy(tmp_path)
    hub = Hub(cfg)
    pending = queue_owner_merge(cfg, hub)
    runner = hub.client()
    product = hub.client("product")
    cfg["app_auth"] = {"product": {}}
    unavailable = core.Unavailable("synthetic construction failure")

    def construct(cfg, role):
        if build_failure:
            raise unavailable
        return product

    def denied(*args):
        raise core.PermissionRefused("GitHub refused a read")

    monkeypatch.setattr(core, "GitHub", construct)
    if build_failure:
        with pytest.raises(core.Unavailable) as failure:
            service.poll(cfg, runner, run_jobs=False, clock=lambda: 100,
                         pr_client=core.pull_request_client(cfg))
        assert failure.value is unavailable
    else:
        with monkeypatch.context() as patch:
            patch.setattr(product, "request", denied)
            core.flush(cfg, runner, pr_client=core.pull_request_client(cfg))
    assert core.read(pending)["status"] == "unsynced"
    assert core.state(hub.issues[1]) == "needs-owner"
    build_failure = False
    core.flush(cfg, runner, pr_client=core.pull_request_client(cfg))
    assert core.read(pending)["status"] == "synced"


@pytest.mark.parametrize("action", ["serve", "run-once", "enqueue-only"])
def test_polling_cli_uses_one_lazy_product_client(tmp_path, monkeypatch, action):
    cfg = policy(tmp_path)
    cfg["app_auth"] = {"product": {}}
    hub = Hub(cfg)
    hub.prs[7] = {"number": 7, "state": "open"}
    roles = []
    readers = []

    def construct(cfg, role="runner"):
        roles.append(role)
        return hub.client(role)

    def poll(cfg, client, *, run_jobs, pr_client, **kwargs):
        readers.append(pr_client)
        assert run_jobs == (action != "enqueue-only")
        if len(readers) == 1:
            assert roles == ["runner"]
            if action == "serve":
                return []
        assert pr_client.request("GET", "/pulls/7")["state"] == "open"
        assert pr_client.pages("/pulls?state=open") == [hub.prs[7]]
        return upgrade.SWITCH

    monkeypatch.setattr(core, "load_config", lambda _: cfg)
    monkeypatch.setattr(core, "GitHub", construct)
    monkeypatch.setattr(service, "poll", poll)
    monkeypatch.setattr(service.time, "sleep", lambda _: None)
    assert service.main(["--config", cfg["config_path"], action]) == 0
    assert roles == ["runner", "product"]
    assert len(readers) == (2 if action == "serve" else 1)
    assert readers[0] is readers[-1]
