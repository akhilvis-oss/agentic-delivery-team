"""Run one isolated lifecycle service process per entry in a private list."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time

from lifecycle import core, service


RESTART_DELAY = 30
DEFAULT_TOKENS = {"RUNNER_GITHUB_TOKEN", "PRODUCT_GITHUB_TOKEN", "PRODUCT_API_KEY",
                  "GH_TOKEN", "GITHUB_TOKEN"}


class InvalidList(ValueError):
    """Only safe entry IDs and fixed diagnostics may be printed."""


@dataclass
class Entry:
    name: str
    config: Path
    repository: str
    roots: list[Path]
    tokens: set[str]
    poll_seconds: int
    heavy_limit: int = 1
    critical_ttls: dict[str, int] | None = None
    parallel: bool = False

    @property
    def binding(self):
        return core.key([self.repository, list(map(str, self.roots)), sorted(self.tokens)])


def check_receipts(repository, settings):
    receipts = settings.get("github_receipts", {})
    if receipts.get("enabled") and receipts.get("repository", "").casefold() != repository:
        raise core.IntegrityError("Receipt destination differs from worker repository")


def describe(name, config, cfg, digest):
    repository = cfg["repository"].casefold()
    roots = [Path(cfg[field]).resolve() for field in ("state_dir", "worktree_root", "repository_root")]
    tokens = {cfg["token_env"], cfg.get("product_token_env", "PRODUCT_GITHUB_TOKEN")}
    if digest:
        policy = digest["lifecycle"]
        if policy["repository"].casefold() != repository:
            raise core.IntegrityError("Digest repository differs from worker repository")
        roots.extend([Path(digest["state_dir"]).resolve(), Path(policy["state_dir"]).resolve()])
        tokens.update((policy["token_env"], policy.get("product_token_env", "PRODUCT_GITHUB_TOKEN")))
        if key := digest.get("model", {}).get("key_env"):
            tokens.add(key)
    if not all(isinstance(token, str) and token for token in tokens):
        raise ValueError("Invalid token variable")
    return Entry(name, config, repository, roots, tokens, cfg["poll_seconds"],
                 parallel=cfg.get("max_parallel_stories", 1) > 1)


def read_entry(name, config, cfg=None):
    if not config.is_absolute():
        raise ValueError
    if cfg is None:
        cfg = core.load_config(config)
    service.validate_local(cfg)
    digest = None
    if cfg.get("digest_config"):
        from digest import standup

        digest = standup.load_config(cfg["digest_config"])
    entry = describe(name, config, cfg, digest)
    for key in ("runner_config", "primary_runner_config"):
        check_receipts(entry.repository, core.read(cfg[key]))
    return entry


def overlaps(a, b):
    # Resolve links first. Also catch case aliases on common macOS volumes.
    if sys.platform == "darwin":
        a, b = Path(str(a).casefold()), Path(str(b).casefold())
    return a.is_relative_to(b) or b.is_relative_to(a)


def load(path):
    data = core.read(path)
    if not isinstance(data, dict):
        raise InvalidList("Expected a repository list object")
    limit = data.get("max_builds", 2)
    if type(limit) is not int or not 1 <= limit <= 32:
        raise InvalidList("max_builds must be an integer from 1 to 32")
    heavy_limit = data.get("max_heavy_builds", 1)
    if type(heavy_limit) is not int or not 1 <= heavy_limit <= limit:
        raise InvalidList("max_heavy_builds must be an integer from 1 to max_builds")
    if not isinstance(data.get("repos"), list) or not data["repos"]:
        raise InvalidList("Expected a nonempty repos list")
    entries = []
    for index, item in enumerate(data["repos"], 1):
        name = item.get("id") if isinstance(item, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            raise InvalidList(f"Entry {index} needs a safe ID")
        try:
            entry = read_entry(name, Path(item["config"]))
        except Exception:
            raise InvalidList(f"{name} has an invalid configuration or write destination") from None
        for other in entries:
            if name == other.name or entry.repository == other.repository:
                raise InvalidList(f"{name} duplicates the ID or repository of {other.name}")
            if any(overlaps(a, b) for a in entry.roots for b in other.roots):
                raise InvalidList(f"{name} shares or nests a directory with {other.name}")
        entry.heavy_limit = heavy_limit
        entries.append(entry)
    if len(entries) > 1:
        critical_ttls = {entry.binding: 3 * entry.poll_seconds for entry in entries}
        for entry in entries:
            entry.critical_ttls = critical_ttls
    return limit, entries


class Worker:
    """Process-local connection. Only the supervisor holds the pipe's write end."""

    def __init__(self, fd, folder, limit, binding, heavy_limit=1, critical_ttls=None):
        os.set_inheritable(fd, False)
        self.fd, self.folder, self.limit, self.binding = fd, Path(folder), limit, binding
        self.heavy_limit = heavy_limit
        self.critical_ttls = critical_ttls or {}

    @classmethod
    def connect(cls, cfg):
        worker = cls(*json.loads(os.environ.pop("_ADT_SUPERVISOR")))
        if read_entry("", Path(cfg["config_path"]), cfg).binding != worker.binding:
            raise core.IntegrityError("Supervised configuration changed")
        return worker

    def stopped(self, timeout=0):
        return bool(select.select([self.fd], [], [], timeout)[0])

    def critical_marker(self, binding):
        return self.folder / f"critical-{binding}.json"

    def set_critical_wait(self, now=None):
        marker = self.critical_marker(self.binding)
        with suppress(OSError, ValueError):
            if now is None:
                marker.unlink(missing_ok=True)
            else:
                core.save(marker, now + self.critical_ttls[self.binding])

    def critical_waiting(self, now):
        for binding, ttl in self.critical_ttls.items():
            marker = self.critical_marker(binding)
            try:
                if marker.is_symlink() or not marker.is_file():
                    continue
                with marker.open("rb") as handle:
                    data = handle.read(64)
                if len(data) == 64:
                    continue
                expires = json.loads(data)
                if type(expires) in (int, float) and now < expires <= now + ttl:
                    return True
            except (OSError, ValueError):
                continue
        return False

    def acquire(self, stack, *, heavy=False, ordinary_clock=None, on_build_wait=None, pass_fds=None):
        if ordinary_clock is not None and self.critical_waiting(ordinary_clock()):
            return False
        # Retain locks in the claim's stack only after admitting the story.
        options = {"pass_fds": pass_fds} if pass_fds is not None else {}
        try:
            with ExitStack() as held:
                if heavy and not any(
                    held.enter_context(core.lock(self.folder / f"heavy-build-{number}.lock", **options))
                    for number in range(self.heavy_limit)
                ):
                    return False
                for number in range(self.limit):
                    if held.enter_context(core.lock(self.folder / f"build-{number}.lock", **options)):
                        if self.stopped():
                            return False
                        # A marker published before the place was taken is visible here.
                        if ordinary_clock is not None and self.critical_waiting(ordinary_clock()):
                            return False
                        stack.enter_context(held.pop_all())
                        return True
                if on_build_wait is not None and not self.stopped():
                    on_build_wait()
        except (OSError, ValueError) as exc:
            raise core.Unavailable("Cannot check build places") from exc
        return False

    def check_config(self, cfg, digest):
        if describe("", Path(cfg["config_path"]), cfg, digest).binding != self.binding:
            raise core.IntegrityError("Supervised configuration changed")

    def check_job(self, cfg, job_config):
        if job_config.get("lifecycle_config") != cfg["config_path"]:
            raise core.IntegrityError("Unexpected lifecycle config for supervised job")
        check_receipts(cfg["repository"].casefold(), job_config)


def start(entry, tokens, fd, folder, limit):
    excluded = (tokens - entry.tokens) | {"ADT_VERSIONS_DIR"}
    env = {k: v for k, v in os.environ.items() if k not in excluded}
    env["_ADT_SUPERVISOR"] = json.dumps(
        [fd, str(folder), limit, entry.binding, entry.heavy_limit, entry.critical_ttls])
    return subprocess.Popen(
        [sys.executable, "-I", str(Path(service.__file__).resolve()), "--config", str(entry.config), "serve"],
        start_new_session=True, pass_fds=(fd,), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def serve(entries, folder, limit):
    tokens = DEFAULT_TOKENS.union(*(entry.tokens for entry in entries))
    workers, retry = {}, {}
    parallel_started = False
    reader, writer = os.pipe()
    stopping = False

    def stop(*_):
        nonlocal stopping
        if not stopping:
            stopping = True
            os.close(writer)

    handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        while not stopping:
            for entry in entries:
                if stopping:
                    break
                name = entry.name
                if name in workers:
                    if workers[name].poll() is None:
                        continue
                    del workers[name]
                elif time.monotonic() < retry.get(name, 0):
                    continue
                else:
                    try:
                        if not service.serving(entry.roots[0]):
                            workers[name] = start(entry, tokens, reader, folder, limit)
                            parallel_started |= entry.parallel
                        continue
                    except OSError:
                        pass
                retry[name] = time.monotonic() + RESTART_DELAY
                print(f"{name} worker unavailable, retrying in {RESTART_DELAY} seconds",
                      file=sys.stderr, flush=True)
            if not stopping:
                time.sleep(0.5)
    finally:
        stop()
        os.close(reader)
        for process in workers.values():
            process.wait()
        if parallel_started:
            # A worker can die before its replacement starts. Its builds
            # still own their places, even with no worker left to join them.
            for number in range(limit):
                with core.lock(folder / f"build-{number}.lock", wait=True):
                    pass
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repos", type=Path, required=True)
    parser.add_argument("action", choices=["serve"])
    args = parser.parse_args(argv)
    try:
        path = args.repos.resolve()
        limit, entries = load(path)
        folder = core.private(path.with_name(path.name + ".state"))
    except InvalidList as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError):
        print("Cannot read private repository list or open supervisor state", file=sys.stderr)
        return 2
    serve(entries, folder, limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
