"""Coordinate Compose workers through the existing local, shared log mount."""
import json
import os
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

HOLD = ".benchmark-hold"
RESUMED = ".benchmark-resumed"
CAPTURE = ".benchmark-capture"
SAMPLES = ".benchmark-samples.jsonl"
_admitted = ContextVar("ledger_admitted", default=False)


def directory():
    path = os.environ.get("LEDGER_LLM_LOG_DIR")
    return Path(path) if path else None


@contextmanager
def admission():
    """A shared lock covers claim through completion, including follow-up model calls."""
    root = directory()
    if root is None or _admitted.get():
        yield True
        return
    if sys.platform != "linux":
        yield not (root / HOLD).exists()
        return
    import fcntl
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        # Logging is optional outside maintenance. Preflight refuses to start
        # a benchmark unless every configured worker can open this mount.
        yield True
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        if (root / HOLD).exists():
            os.close(fd)
            fd = None
            yield False
            return
        token = _admitted.set(True)
        try:
            yield True
        finally:
            _admitted.reset(token)
    finally:
        if fd is not None:
            os.close(fd)


def after_hold(job):
    root = directory()
    if root and job.get("created_at"):
        try:
            return job["created_at"].timestamp() < (root / RESUMED).stat().st_mtime
        except FileNotFoundError:
            pass
    return False


def step(worker, collection, **filters):
    with admission() as allowed:
        if allowed:
            return worker.step(collection, **filters)
        if collection == "ledger_inbox" and not filters.get("kinds"):
            # Keep Slack events, opt-outs, reconciliation and accounting running.
            return worker.step(collection, exclude=[*filters.get("exclude", ()), "engagement", "command"])
        if "remove" in filters.get("kinds", ()):
            # Provisioning may produce a generated welcome. Keep cleanup available.
            return worker.step(collection, kinds=["remove", "intro_maintain"])
        if collection == "ledger_outbox" and "exclude" in filters and not filters.get("kinds"):
            return worker.step(collection, kinds=["avatar_cleanup"])
        return False


def hold(root, owner, timeout=300):
    import fcntl
    path = root / HOLD
    with path.open("x") as stream:
        stream.write(owner)
    # The marker prevents fresh claims. An exclusive lock proves all jobs
    # admitted before the marker have finished, even across worker processes.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Workers did not drain")
                time.sleep(.2)
    finally:
        os.close(fd)


def release(root, owner):
    path = root / HOLD
    if path.exists():
        if path.read_text() != owner:
            raise RuntimeError("A different maintenance window owns this hold")
        (root / RESUMED).touch()
        path.unlink()


def main(command, *args):
    root = directory()
    if not root or not root.is_dir() or not os.access(root, os.R_OK | os.W_OK | os.X_OK):
        raise RuntimeError("The shared Ledger log directory must be readable and writable")
    if command == "check":
        with admission() as allowed:
            print(json.dumps({"version": 1, "held": not allowed}))
    elif command == "hold":
        hold(root, args[0])
    elif command == "release":
        release(root, args[0])
    elif command == "capture":
        seconds = int(args[0])
        if not 1 <= seconds <= 604800:
            raise ValueError("Choose 1 second to 7 days")
        (root / CAPTURE).unlink(missing_ok=True)
        (root / SAMPLES).unlink(missing_ok=True)
        (root / CAPTURE).write_text(str(time.time() + seconds))
    elif command == "finish":
        (root / CAPTURE).unlink(missing_ok=True)
        if (root / SAMPLES).exists():
            print((root / SAMPLES).read_text())
    else:
        raise ValueError("Unknown control operation")


if __name__ == "__main__":
    main(*sys.argv[1:])
