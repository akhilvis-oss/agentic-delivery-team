"""App-authenticated fetches use synthetic transport and disposable repositories."""

import base64
from pathlib import Path
import subprocess

import pytest

from lifecycle import app_tokens, core, service
from test_lifecycle import configured_service
from test_lifecycle_app_tokens import AT

FETCH = service.fetch_target
SYNTHETIC_TOKEN = "synthetic-" + "fetch-token"


class Crash(BaseException):
    """Simulated process loss bypasses story error isolation."""


def command(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", *args],
        check=True, capture_output=True,
    ).stdout.decode().strip()


def transport(tmp_path, monkeypatch):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    source = Path(cfg["repository_root"])
    remote = tmp_path / "remote"
    subprocess.run(["git", "clone", "-q", str(source), str(remote)], check=True)
    # Deliberately select a configured non-default target and leave local main stale.
    command(remote, "checkout", "-b", "target")
    command(remote, "commit", "--allow-empty", "-qm", "remote advance")
    cfg["base_branch"] = "target"
    for row in hub.workflow_attempts.values():
        row["repository"]["default_branch"] = hub.default_branch
    cfg["app_auth"] = {"runner": {"app_id": 1, "keychain_service": "fixture", "keychain_account": "fixture"}}
    monkeypatch.setattr(service, "fetch_target", FETCH)
    minted, network = [], []

    def mint(c, role, **kwargs):
        assert c is cfg and role == "runner"
        minted.append(kwargs)
        return SYNTHETIC_TOKEN, AT + 3600

    monkeypatch.setattr(app_tokens, "mint", mint)
    original = subprocess.run

    def run(argv, **kwargs):
        if "https://github.com/example/project.git" in argv:
            network.append((list(argv), dict(kwargs)))
            env = kwargs["env"]
            assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
            assert env["GIT_CONFIG_NOSYSTEM"] == "1"
            assert env["GIT_TERMINAL_PROMPT"] == "0"
            assert not any(k in env for k in ("GH_TOKEN", "GIT_DIR", "GIT_ASKPASS"))
            encoded = base64.b64encode(("x-access-token:" + SYNTHETIC_TOKEN).encode()).decode()
            assert env["GIT_CONFIG_VALUE_0"] == "AUTHORIZATION: basic " + encoded
            assert SYNTHETIC_TOKEN not in str(argv)
            assert "credential.helper=" in argv and "http.followRedirects=false" in argv
            assert not (Path(argv[2]) / "config").read_text().count("include")
            argv = [str(remote) if x == "https://github.com/example/project.git" else x for x in argv]
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return cfg, hub, runner, remote, minted, network


def claims(cfg):
    return [core.read(p) for p in sorted((Path(cfg["state_dir"]) / "claims").glob("*.json"))]


def test_fetch_pins_remote_commit_and_recovery_keeps_it(tmp_path, monkeypatch):
    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "synthetic-owner-token")
    monkeypatch.setenv("GIT_ASKPASS", "/must-not-run")
    expected = command(remote, "rev-parse", "HEAD")
    original = service.ensure_worktree
    monkeypatch.setattr(service, "ensure_worktree", lambda *a: (_ for _ in ()).throw(Crash("crash")))
    with pytest.raises(Crash, match="crash"):
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    assert claims(cfg)[0]["start_commit"] == expected
    command(remote, "commit", "--allow-empty", "-qm", "later advance")
    monkeypatch.setattr(service, "ensure_worktree", original)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200)
    claim = claims(cfg)[0]
    assert command(claim["worktree"], "rev-parse", "HEAD") == expected
    assert command(cfg["repository_root"], "rev-parse", "main") != expected
    assert runner.read(next((Path(cfg["state_dir"]) / "jobs").glob("*/runner-state/tasks/*.json")))["base_commit"] == expected
    assert len(network) == 1 and network[0][0][-1] == "refs/heads/target"
    assert minted == [{"fetch_enabled": True, "integration_enabled": False}]


@pytest.mark.parametrize("failure", ["missing_branch", "transport", "authentication"])
def test_failed_fetch_waits_approved_and_recovers(tmp_path, monkeypatch, failure):
    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    real_run, real_mint = subprocess.run, app_tokens.mint
    if failure == "missing_branch":
        cfg["base_branch"] = "missing"
        for row in hub.workflow_attempts.values():
            row["head_branch"] = "missing"
    elif failure == "transport":
        def fail(argv, **kwargs):
            if "https://github.com/example/project.git" in argv:
                raise subprocess.CalledProcessError(1, argv, stderr=b"synthetic-private-output")
            return real_run(argv, **kwargs)
        monkeypatch.setattr(subprocess, "run", fail)
    else:
        def fail_mint(*args, **kwargs):
            raise app_tokens.AuthenticationError("synthetic-private-output")
        monkeypatch.setattr(app_tokens, "mint", fail_mint)
    assert service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100) == []
    claim = claims(cfg)[0]
    assert claim["stage"] == "claimed" and claim["error"] == "target_branch_fetch_failed"
    assert "start_commit" not in claim and not Path(claim["worktree"]).exists()
    assert core.state(hub.issues[1]) == "approved" and service.jobs(cfg) == []
    assert "synthetic-private-output" not in str(claim)
    assert not list((Path(cfg["state_dir"]) / "outbox").glob("*.json"))
    cfg["base_branch"] = "target"
    for row in hub.workflow_attempts.values():
        row["head_branch"] = "target"
    monkeypatch.setattr(subprocess, "run", real_run)
    monkeypatch.setattr(app_tokens, "mint", real_mint)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200)
    assert len(service.jobs(cfg)) == 1
    assert "error" not in claims(cfg)[0]


def test_next_story_fetches_after_previous_story_merge(tmp_path, monkeypatch):
    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    hub.issue(2)
    hub.approve(2)
    initial = command(remote, "rev-parse", "HEAD")
    starts = []

    def execute(config):
        path = next((Path(config["state_dir"]) / "tasks").glob("*.json"))
        job = runner.read(path)
        starts.append(job["base_commit"])
        assert len(network) == len(starts)  # Next fetch cannot precede this job.
        if len(starts) == 1:
            command(remote, "checkout", "-b", "previous-story")
            (remote / "merged.txt").write_text("previous story\n")
            command(remote, "add", "merged.txt")
            command(remote, "commit", "-qm", "previous story")
            command(remote, "checkout", "target")
            command(remote, "merge", "--no-ff", "-m", "merge previous story", "previous-story")
        else:
            assert (Path(config["worktree"]) / "merged.txt").read_text() == "previous story\n"
        # Model the normal runner's intermediate lifecycle labels. Skipping them
        # would queue a rejected dispatched-to-in-review transition.
        number = job["assignment"]["lifecycle"]["issue"]
        for target in ("in-progress", "committed", "in-review"):
            hub.event(number, target, "runner")
        job["status"] = "ready_for_integration"
        runner.save_job(config, path, job)

    monkeypatch.setattr(runner, "run_once", execute)
    service.poll(cfg, hub.client(), clock=lambda: 100)
    assert starts == [initial]
    hub.issues[1].update(state="closed", closed_at="2026-01-01T10:00:00Z")
    service.poll(cfg, hub.client(), clock=lambda: 200)
    assert starts == [initial, command(remote, "rev-parse", "target")]
    assert [c["start_commit"] for c in claims(cfg)] == starts


def test_fetch_requires_runner_app_without_environment_fallback(tmp_path, monkeypatch):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    cfg.pop("app_auth", None)
    monkeypatch.setenv("RUNNER_GITHUB_TOKEN", "synthetic-owner-token")
    monkeypatch.setattr(service, "fetch_target", FETCH)
    monkeypatch.setattr(app_tokens, "mint", lambda *a, **k: pytest.fail("missing App must stop"))
    assert service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100) == []
    assert claims(cfg)[0]["error"] == "target_branch_fetch_failed"
    assert core.state(hub.issues[1]) == "approved" and not service.jobs(cfg)


def test_synthetic_fetch_fixture_passes_private_content_scan():
    from scripts.check_private_content import scan_text

    assert list(scan_text(Path(__file__).read_text())) == []


@pytest.mark.parametrize("enabled", [False, True])
def test_fetch_uses_configured_delivery_permissions(tmp_path, monkeypatch, enabled):
    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    settings = core.read(cfg["runner_config"])
    settings["integration"] = {"enabled": enabled, "declared_tier": "standard"}
    core.save(cfg["runner_config"], settings)
    core.private(cfg["state_dir"])
    assert FETCH(cfg) == command(remote, "rev-parse", "target")
    assert minted == [{"fetch_enabled": True, "integration_enabled": enabled}]


def test_legacy_fetch_defaults_to_main(tmp_path, monkeypatch):
    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    cfg.pop("base_branch")
    core.private(cfg["state_dir"])
    assert FETCH(cfg) == command(remote, "rev-parse", "main")
    assert network[0][0][-1] == "refs/heads/main"


@pytest.mark.parametrize("failure", ["offline", None, "", "runner/managed", "../bad", "-bad", ["trunk"]])
def test_default_discovery_retries_without_stopping_an_existing_claim(tmp_path, monkeypatch, failure):
    from test_lifecycle_poll_budget import SinceClient

    cfg, hub, runner, remote, _, network = transport(tmp_path, monkeypatch)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    cfg.pop("base_branch")
    hub.default_branch = "trunk"
    command(remote, "branch", "trunk")
    hub.issues[1]["updated_at"] = service.timestamp(650).replace("+00:00", "Z")
    for number in (2, 3):
        hub.issue(number)["updated_at"] = hub.issues[1]["updated_at"]
        hub.approve(number)
    client = SinceClient(hub)
    request = client.request
    results = []

    def metadata(method, path, data=None):
        if path != "/":
            return request(method, path, data)
        results.append(failure)
        if failure == "offline":
            raise core.Unavailable("synthetic outage")
        return {"default_branch": failure}

    monkeypatch.setattr(client, "request", metadata)
    assert service.poll(cfg, client, run_jobs=False, clock=lambda: 1000) == ["issue-1-event-101"]
    assert results == [failure]
    assert [c["base_branch"] for c in claims(cfg)] == ["target"]
    assert len(network) == 1
    assert all(core.state(hub.issues[i]) == "approved" for i in (2, 3))
    assert service.heartbeat(cfg) == 1000

    monkeypatch.setattr(client, "request", request)
    service.poll(cfg, client, run_jobs=False, clock=lambda: 1400)
    assert [c["base_branch"] for c in claims(cfg)] == ["target", "trunk", "trunk"]
    assert hub.calls.count(("GET", "/", None)) == 1


def test_pre_fetch_dispatched_claim_retries_without_local_fallback(tmp_path, monkeypatch):
    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    original = service.ensure_worktree
    monkeypatch.setattr(service, "ensure_worktree", lambda *a: (_ for _ in ()).throw(Crash("crash")))
    with pytest.raises(Crash, match="crash"):
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    claim_path = next((Path(cfg["state_dir"]) / "claims").glob("*.json"))
    claim = core.read(claim_path)
    assert claim["stage"] == "dispatched"
    claim.pop("start_commit")  # A receipt from before authenticated fetches.
    remove_saved_branch(cfg, runner, claim)
    core.save(claim_path, claim)
    monkeypatch.setattr(service, "ensure_worktree", original)
    cfg["base_branch"] = "missing"
    assert service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200) == []
    claim = core.read(claim_path)
    assert claim["error"] == "target_branch_fetch_failed"
    assert "start_commit" not in claim and not Path(claim["worktree"]).exists()
    assert not service.jobs(cfg)
    cfg["base_branch"] = "target"
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 300)
    claim = core.read(claim_path)
    assert "error" not in claim
    assert claim["start_commit"] == command(remote, "rev-parse", "target")
    assert len(service.jobs(cfg)) == 1


def test_fetch_isolates_source_config_and_inherited_credentials(tmp_path, monkeypatch):
    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    expected = command(remote, "rev-parse", "target")
    source = Path(cfg["repository_root"])
    command(source, "config", "url.file:///must-not-fetch/.insteadOf", "https://github.com/")
    command(source, "config", "credential.helper", "!exit 99")
    command(source, "config", "http.extraHeader", "synthetic-owner-header")
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text('[url "file:///must-not-fetch/"]\n    insteadOf = https://github.com/\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.file:///must-not-fetch/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")
    monkeypatch.setenv("GH_TOKEN", "synthetic-owner-token")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing-git-dir"))
    monkeypatch.setenv("GIT_ASKPASS", "/must-not-run")
    core.private(cfg["state_dir"])
    assert FETCH(cfg) == expected
    assert len(network) == 1
    assert network[0][1]["env"]["GIT_CONFIG_COUNT"] == "1"
    assert network[0][1]["env"]["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"


def remove_saved_branch(cfg, runner, claim):
    claim.pop("base_branch")
    path = Path(cfg["state_dir"]) / "jobs" / claim["job"] / "runner-state" / "tasks" / (claim["job"] + ".json")
    if path.exists():
        job = runner.read(path)
        job["assignment"].pop("base_branch")
        job["assignment_sha256"] = runner.digest(job["assignment"])
        runner.save(path, job)


def legacy_dispatch(tmp_path, monkeypatch, boundary):
    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    owner, name = ((service, "ensure_worktree") if boundary == "worktree"
                   else (runner, "enqueue"))
    original = getattr(owner, name)

    def crash(*args, **kwargs):
        original(*args, **kwargs)
        raise Crash("crash after " + boundary)

    monkeypatch.setattr(owner, name, crash)
    with pytest.raises(Crash, match="crash after"):
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    monkeypatch.setattr(owner, name, original)
    path = next((Path(cfg["state_dir"]) / "claims").glob("*.json"))
    claim = core.read(path)
    assert claim["stage"] == "dispatched"
    start = claim.pop("start_commit")  # Simulate a pre-upgrade dispatch receipt.
    remove_saved_branch(cfg, runner, claim)
    core.save(path, claim)
    command(remote, "commit", "--allow-empty", "-qm", "later remote merge")
    assert command(remote, "rev-parse", "HEAD") != start
    return cfg, hub, runner, remote, network, path, start


@pytest.mark.parametrize("boundary", ["worktree", "enqueue"])
@pytest.mark.parametrize("remote_available", [False, True])
def test_legacy_dispatch_preserves_existing_work_without_fetch(
    tmp_path, monkeypatch, boundary, remote_available
):
    cfg, hub, runner, remote, network, path, start = legacy_dispatch(
        tmp_path, monkeypatch, boundary
    )
    claim = core.read(path)
    before_history = command(claim["worktree"], "rev-list", "HEAD")
    before_comments = list(hub.comments_by_issue[1])
    # Preserve every already-written runner receipt, not just the queued task.
    job_root = Path(cfg["state_dir"]) / "jobs" / claim["job"]
    receipts = {p: p.read_bytes() for p in job_root.rglob("*") if p.is_file()}
    if not remote_available:
        cfg["base_branch"] = "missing"
    assert service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200) == [claim["job"]]
    recovered = core.read(path)
    assert recovered["start_commit"] == start and recovered["stage"] == "enqueued"
    assert "error" not in recovered
    assert len(network) == 1  # Recovery must not contact GitHub at either boundary.
    assert command(claim["worktree"], "rev-list", "HEAD") == before_history
    assert hub.comments_by_issue[1] == before_comments
    assert all(p.read_bytes() == content for p, content in receipts.items())
    job = service.jobs(cfg)[0]
    assert job["base_commit"] == job["assignment"]["base_commit"] == start
    assert "base_branch" not in recovered and "base_branch" not in job["assignment"]
    assert len(service.jobs(cfg)) == 1


@pytest.mark.parametrize("mutation", ["branch", "assignment", "lifecycle", "head", "missing_worktree"])
def test_legacy_dispatch_rejects_inconsistent_existing_evidence(
    tmp_path, monkeypatch, mutation
):
    cfg, hub, runner, remote, network, path, start = legacy_dispatch(
        tmp_path, monkeypatch, "enqueue"
    )
    claim = core.read(path)
    job_path = next((Path(cfg["state_dir"]) / "jobs").glob("*/runner-state/tasks/*.json"))
    if mutation == "branch":
        command(claim["worktree"], "checkout", "-b", "unexpected")
    elif mutation == "head":
        command(claim["worktree"], "commit", "--allow-empty", "-qm", "unexpected")
    elif mutation == "missing_worktree":
        command(cfg["repository_root"], "worktree", "remove", claim["worktree"])
    else:
        job = core.read(job_path)
        if mutation == "assignment":
            job["assignment"]["base_commit"] = "f" * 40
        else:
            job["assignment"]["lifecycle"]["event"] += 1
            job["assignment_sha256"] = runner.digest(job["assignment"])
        core.save(job_path, job)
    before_job = job_path.read_bytes()
    before_claim = path.read_bytes()
    with pytest.raises((core.Unavailable, ValueError, runner.Blocked)):
        service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200)
    assert len(network) == 1
    assert job_path.read_bytes() == before_job and path.read_bytes() == before_claim


def test_legacy_dispatch_recovers_job_base_after_recorded_progress(tmp_path, monkeypatch):
    cfg, hub, runner, remote, network, path, start = legacy_dispatch(
        tmp_path, monkeypatch, "enqueue"
    )
    claim = core.read(path)
    command(claim["worktree"], "commit", "--allow-empty", "-qm", "runner progress")
    head = command(claim["worktree"], "rev-parse", "HEAD")
    job_path = next((Path(cfg["state_dir"]) / "jobs").glob("*/runner-state/tasks/*.json"))
    job = core.read(job_path)
    job.update(head_commit=head, status="ready_for_integration")
    core.save(job_path, job)
    before = job_path.read_bytes()
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200)
    assert core.read(path)["start_commit"] == start != head
    assert command(claim["worktree"], "rev-parse", "HEAD") == head
    assert job_path.read_bytes() == before and len(network) == 1


@pytest.mark.parametrize("mode", ["merge", "squash_owner", "squash_runner", "unmerged", "unreviewed"])
def test_cleanup_uses_fresh_target_or_verified_reviewed_merge_head(tmp_path, monkeypatch, mode):
    from test_lifecycle import owner_merge_fixture, pr_fixture

    cfg, hub, runner, remote, minted, network = transport(tmp_path, monkeypatch)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    claim_path = next((Path(cfg["state_dir"]) / "claims").glob("*.json"))
    claim = core.read(claim_path)
    worktree = Path(claim["worktree"])
    (worktree / "story.txt").write_text("reviewed story\n")
    command(worktree, "add", "story.txt")
    command(worktree, "commit", "-qm", "story")
    head = command(worktree, "rev-parse", "HEAD")
    claim.update(stage="finished", head=head, cleanup_pending="branch_not_in_local_base")
    # Simulate the old cleanup having removed the worktree but retained its branch.
    command(cfg["repository_root"], "worktree", "remove", str(worktree))
    # Existing multi-valued upstream configuration must not override the
    # invocation's verified merge reference, even with a stale local base.
    command(cfg["repository_root"], "config", "branch." + claim["branch"] + ".remote", ".")
    command(cfg["repository_root"], "config", "branch." + claim["branch"] + ".merge", "refs/heads/main")
    core.save(claim_path, claim)
    command(remote, "fetch", cfg["repository_root"], claim["branch"])
    if mode == "merge":
        command(remote, "merge", "--no-ff", "-m", "merge story", "FETCH_HEAD")
    elif mode.startswith("squash") or mode == "unreviewed":
        command(remote, "merge", "--squash", "FETCH_HEAD")
        command(remote, "commit", "-qm", "squash story")
    merged = command(remote, "rev-parse", "HEAD")
    # Reuse the authenticated owner/runner PR fixtures, binding their review
    # and merged records to real disposable commits.
    pr = owner_merge_fixture(cfg, hub) if mode == "squash_owner" else pr_fixture(cfg, hub)
    pr["base"]["ref"] = "target"
    pr["head"]["sha"] = head
    pr.update(state="closed", merged=mode != "unmerged", merge_commit_sha=merged)
    review = core.public_record(
        cfg, 1, "cleanup-review", 1, "in-review", kind="review",
        outcome="ready_for_integration", commit=head if mode != "unreviewed" else "f" * 40)
    review.update({"from": "in-review", "actor": cfg["actors"]["runner"]})
    hub.comments_by_issue[1].append(dict(
        user={"login": review["actor"]}, body=core.record_body(review)))
    record = core.public_record(cfg, 1, "pr-7", 0, "merged", commit=merged, pr=7)
    record.update({"from": "needs-owner" if mode == "squash_owner" else "pr-open",
                   "actor": cfg["actors"]["runner" if mode == "squash_owner" else "workflow"]})
    hub.comments_by_issue[1].append(dict(
        user={"login": record["actor"]}, body=core.record_body(record)))
    if mode == "squash_owner":
        hub.event(1, "merged", "workflow")
    else:
        hub.event(1, "pr-open", "workflow")
        hub.event(1, "merged", "workflow")
    hub.issues[1]["state"] = "closed"
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 200)
    result = core.read(claim_path)
    exists = service.git(cfg, "show-ref", "--verify", "refs/heads/" + claim["branch"], check=False).returncode == 0
    assert exists == (mode in {"unmerged", "unreviewed"})
    if exists:
        assert result["cleanup_pending"] == "branch_not_verified_merged"
        assert not result.get("cleaned")
    else:
        assert result["cleaned"] and "cleanup_pending" not in result
    assert command(cfg["repository_root"], "rev-parse", "main") != merged
    assert len(network) == 2  # Admission fetch plus the next poll's cleanup fetch.


@pytest.mark.parametrize("failure", [
    "fetch", "concurrent_advance", "in_use", "attach_during_fetch", "attach_at_deletion",
])
def test_cleanup_retains_branch_when_fetch_or_ownership_changes(tmp_path, monkeypatch, failure):
    cfg, hub, runner = configured_service(tmp_path, monkeypatch)
    service.poll(cfg, hub.client(), run_jobs=False, clock=lambda: 100)
    claim = core.read(next((Path(cfg["state_dir"]) / "claims").glob("*.json")))
    issue = dict(hub.issues[1], state="closed", labels=[{"name": "status:merged"}])
    original = service.git
    head = original(cfg, "rev-parse", "HEAD", worktree=claim["worktree"]).stdout.strip()
    if failure == "fetch":
        def unavailable(c):
            raise core.Unavailable("synthetic fetch outage")
        monkeypatch.setattr(service, "fetch_target", unavailable)
    elif failure == "concurrent_advance":
        def advance(c, *args, **kwargs):
            if args[-4:] == ("branch", "-d", "--", claim["branch"]):
                newer = command(c["repository_root"], "commit-tree", head + "^{tree}", "-p", head, "-m", "advance")
                original(c, "update-ref", "refs/heads/" + claim["branch"], newer)
            return original(c, *args, **kwargs)
        monkeypatch.setattr(service, "git", advance)
    elif failure == "attach_during_fetch":
        def fetch_and_attach(c):
            command(c["repository_root"], "worktree", "add", str(tmp_path / "other"), claim["branch"])
            return head
        monkeypatch.setattr(service, "fetch_target", fetch_and_attach)
    elif failure == "attach_at_deletion":
        def attach(c, *args, **kwargs):
            if args[-4:] == ("branch", "-d", "--", claim["branch"]):
                command(c["repository_root"], "worktree", "add", str(tmp_path / "other"), claim["branch"])
            return original(c, *args, **kwargs)
        monkeypatch.setattr(service, "git", attach)
    else:
        command(cfg["repository_root"], "worktree", "remove", claim["worktree"])
        command(cfg["repository_root"], "worktree", "add", str(tmp_path / "other"), claim["branch"])
    service.cleanup(cfg, claim, issue)
    assert original(cfg, "show-ref", "--verify", "refs/heads/" + claim["branch"], check=False).returncode == 0
    assert claim["cleanup_pending"] == {
        "fetch": "target_branch_fetch_failed", "concurrent_advance": "history_changed_requires_owner",
        "in_use": "branch_in_use_requires_owner",
        "attach_during_fetch": "branch_in_use_requires_owner",
        "attach_at_deletion": "branch_in_use_requires_owner"}[failure]
    assert not claim.get("cleaned")
    assert original(cfg, "for-each-ref", "refs/agentic/cleanup/").stdout == ""
    if failure in {"attach_during_fetch", "attach_at_deletion"}:
        other = tmp_path / "other"
        assert command(other, "branch", "--show-current") == claim["branch"]
        assert command(other, "rev-parse", "HEAD") == head


def test_fetch_accepts_linux_key_settings(tmp_path, monkeypatch):
    # Linux platform is mocked; transport is disposable local git, mint synthetic.
    monkeypatch.setattr(app_tokens.sys, "platform", "linux")
    cfg, _, _, remote, minted, _ = transport(tmp_path, monkeypatch)
    cfg["app_auth"]["runner"] = {"app_id": 1, "key_file": "/synthetic/key.pem"}
    core.private(cfg["state_dir"])
    head = service.fetch_target(cfg)
    assert head == command(remote, "rev-parse", "target")
    assert minted == [{"fetch_enabled": True, "integration_enabled": False}]
