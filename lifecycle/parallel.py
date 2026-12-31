"""Opt-in service builds. Only the poll admits work, one child runs one job."""

from contextlib import contextmanager
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unicodedata

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lifecycle import core
from runner import integration, pool


def files(task):
    """Unknown or ambiguous scope is exclusive. Never consult a live checkout."""
    visible, _ = integration.story_without_fences(task)
    lines = [line for line in visible.expandtabs(4).splitlines() if line.lstrip().startswith("**Files:**")]
    # Four spaces make a Markdown code block, not a declaration.
    if len(lines) != 1 or lines[0].startswith("    ") or any(c in lines[0] for c in "{}"):
        return ["*"]
    result = []
    for raw in lines[0].lstrip().removeprefix("**Files:**").split(","):
        name = raw.strip()
        if name.startswith("`") and name.endswith("`"):
            name = name[1:-1]
        path = Path(name)
        if (not path.parts or path.is_absolute() or ".." in path.parts
                or any(not (c.isalnum() or c in "-._/") for c in unicodedata.normalize("NFC", name))):
            return ["*"]
        result.append(unicodedata.normalize("NFC", path.as_posix().casefold()))
    return result


def overlap(task, previous):
    return pool.paths_overlap(files(task), files(previous))


def live_jobs(root, *, wait=False):
    """Also find builds inherited from a crashed service, even before phase one."""
    live = {}
    for path in (root / "jobs").glob("*/runner-state/runner.lock"):
        with core.lock(path, wait=wait) as acquired:
            if not acquired:
                job = path.parent.parent.name
                live[job] = core.read(root / "claims" / (job + ".json"))["issue"]
    return live


class Builds:
    def __init__(self, cfg):
        self.root = Path(cfg["state_dir"])
        self.worker = cfg.get("_supervisor")
        self.limit = cfg["max_parallel_stories"]
        self.children = []
        self.live = {}
        self.stopping = False

    def refresh(self):
        self.children = [(p, job) for p, job in self.children if p.poll() is None]
        self.live = live_jobs(self.root)

    def ready(self, task, now):
        return len(self.live) < self.limit and not (
            task and task["status"] == "waiting_system" and task["retry"]["not_before"] > now)

    def version(self, job):
        # Runner saves atomically replace the task, including on system retries.
        task = self.root / "jobs" / job / "runner-state" / "tasks" / (job + ".json")
        saved = task.stat()
        return [saved.st_ino, saved.st_mtime_ns]

    def attempts(self, claim):
        if claim.get("launch_version") == self.version(claim["job"]):
            return claim["launch_attempts"]
        return 0

    def cancel_attempt(self, job):
        path = self.root / "claims" / (job + ".json")
        with core.lock(self.root / "jobs" / job / "runner-state" / "runner.lock") as acquired:
            if acquired:
                claim = core.read(path)
                if self.attempts(claim):
                    claim["launch_attempts"] -= 1
                    core.save(path, claim)

    def stopped(self, delay=0):
        deadline = time.monotonic() + delay
        while not self.stopping:
            remaining = deadline - time.monotonic()
            timeout = max(0, min(remaining, 0.25))
            if self.worker:
                if self.worker.stopped(timeout):
                    return True
            elif timeout:
                time.sleep(timeout)
            if remaining <= 0:
                break
        return self.stopping

    @contextmanager
    def monitor(self, serving):
        def stop(*_):
            self.stopping = True

        handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            yield
        finally:
            try:
                for child, job in self.children:
                    running = child.poll() is None
                    code = child.wait()
                    if self.stopped() and (running or code in {-signal.SIGINT, -signal.SIGTERM}):
                        self.cancel_attempt(job)
                if serving:
                    live_jobs(self.root, wait=True)
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)

    def start(self, cfg, claim, place_fds):
        job = claim["job"]
        lock = self.root / "jobs" / job / "runner-state" / "runner.lock"
        # Take the runner lock before spawning. The next poll can never see
        # an unlocked queued job between dispatch and the child's first save.
        with core.lock(lock, pass_fds=place_fds) as acquired:
            if not acquired or self.stopped():
                return False
            if any((lock.parent / flag).exists() for flag in ("PAUSE", "CANCEL")):
                return False
            # Charge before spawn so a lost parent cannot erase an empty attempt.
            claim.update(launch_attempts=self.attempts(claim) + 1, launch_version=self.version(job))
            core.save(self.root / "claims" / (job + ".json"), claim)
            child = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), cfg["config_path"], job,
                 self.worker.binding if self.worker else "", *map(str, place_fds)],
                pass_fds=tuple(place_fds), start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.children.append((child, job))
            self.live[job] = claim["issue"]
            return True


def build(config_path, job_id, binding, *descriptors):
    from lifecycle import service, supervisor

    fds = list(map(int, descriptors))
    for fd in fds:
        os.set_inheritable(fd, False)
    cfg = core.load_config(config_path)
    cfg["config_path"] = config_path
    core.validate_state(cfg)
    if binding and supervisor.read_entry("", Path(config_path), cfg).binding != binding:
        raise core.IntegrityError("Supervised configuration changed")
    runner = service.runner_module()

    def interrupt(*_):
        raise runner.Cancelled("Coordinator interrupted; reconcile before retry")

    signal.signal(signal.SIGTERM, interrupt)
    reads = core.pull_request_client(cfg)
    if reads is not None:
        reads = service._PollPullRequestReads(reads)
    config, job = service.source_work(cfg, job_id, pr_client=reads)
    if binding:
        supervisor.check_receipts(cfg["repository"].casefold(), config)
    if not runner.service_claim_owns(cfg, config, job):
        raise core.IntegrityError("Build claim binding changed")
    path = Path(cfg["state_dir"]) / "claims" / (job_id + ".json")
    claim = core.read(path)
    config["_service_retry_clock"] = time.time
    runner.run_once(config, task_id=job_id, lock_fd=fds[-1])
    job = core.read(Path(config["state_dir"]) / "tasks" / (job_id + ".json"))
    if job["status"] in runner.TERMINAL:
        claim.update(stage="finished", head=job.get("head_commit"))
        if job.get("readiness_stopped"):
            claim["readiness_stopped"] = True
        core.save(path, claim)


if __name__ == "__main__":
    build(*sys.argv[1:])
