"""Request-scoped LLM measurements. Never collect prompts, results or endpoint URLs."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
from threading import Lock

log = logging.getLogger(__name__)
_current = ContextVar("llm_measurements", default=None)
_writer_lock = Lock()
_last_rotation = None


class Measurements:
    def __init__(self, operation):
        self.operation = operation
        self.calls = []

    def fields(self, *, accepted=True, last_only=False):
        """Keep failed or rejected attempts separate from the output's provenance."""
        if not self.calls:
            return {}
        if not accepted:
            return {"llm_attempts": self.calls}
        return {"llm_calls": self.calls[-1:] if last_only else self.calls}


@contextmanager
def capture(operation):
    """One logical output can require several requests, even across tool calls."""
    measurements = Measurements(operation)
    token = _current.set(measurements)
    try:
        yield measurements
    finally:
        _current.reset(token)


def current_operation():
    scope = _current.get()
    return scope.operation if scope else None


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _positive(value):
    if type(value) in (int, float) and 0 < value < 2**63:
        return value
    return None


def _rate(tokens, milliseconds):
    if tokens is None or not milliseconds:
        return None
    value = tokens * 1000 / milliseconds
    return round(value, 4) if math.isfinite(value) else None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def token_counts(data):
    usage = _mapping(_mapping(data).get("usage"))
    return {key: _count(usage.get(key)) for key in ("prompt_tokens", "completion_tokens", "total_tokens")}


def measure(data, elapsed, operation):
    data = _mapping(data)
    usage, timings = _mapping(data.get("usage")), _mapping(data.get("timings"))
    counts = token_counts(data)
    output = counts["completion_tokens"]
    # llama.cpp's predicted timings refer to its own predicted_n. Never pair
    # unrelated timing and token fields or infer decode time from HTTP latency.
    decode_ms = _positive(timings.get("predicted_ms"))
    decode_tokens = _count(timings.get("predicted_n"))
    decode_rate = _positive(timings.get("predicted_per_second"))
    if decode_ms is None and decode_rate is None:
        decode_ms = _positive(timings.get("decode_ms")) or _positive(usage.get("decode_ms"))
        decode_tokens = output if decode_ms else None
        decode_rate = _positive(timings.get("decode_tokens_per_second")) or _positive(usage.get("decode_tokens_per_second"))
    if operation == "tokenize":
        counts.update(prompt_tokens=_count(data.get("count")), completion_tokens=None)
        output = decode_ms = decode_tokens = decode_rate = None
    duration = _positive(elapsed * 1000)
    return {**counts,
            "elapsed_ms": round(duration, 4) if duration else None, "decode_ms": decode_ms,
            "decode_tokens": decode_tokens, "tokens_per_second": _rate(output, duration),
            "decode_tokens_per_second": decode_rate or _rate(decode_tokens, decode_ms)}


def _rotate(directory, today):
    global _last_rotation
    if _last_rotation == (directory, today):
        return
    for path in directory.glob("ledger-llm-????-??-??.jsonl"):
        try:
            day = date.fromisoformat(path.stem.removeprefix("ledger-llm-"))
        except ValueError:
            continue
        if day <= today - timedelta(days=30) and not path.is_symlink() and path.is_file():
            path.unlink(missing_ok=True)
    _last_rotation = (directory, today)


def _append(directory, today, record):
    path = directory / f"ledger-llm-{today}.jsonl"
    # One append syscall per short JSON line, shared by all workers on a local
    # host filesystem. Each write opens today's file, even after a restart.
    line = (json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
    flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o640)
    try:
        if os.write(fd, line) != len(line):
            raise OSError("Incomplete LLM metric")
    finally:
        os.close(fd)
    _rotate(directory, today)


def record(engine, model, operation, outcome, status, data, elapsed):
    """Telemetry failures must never retry a completed inference or mask its exception."""
    try:
        scope = _current.get()
        stamp = datetime.now(timezone.utc)
        entry = {"at": stamp.isoformat(), "engine": engine, "model": model,
                 "operation": scope.operation if scope and operation != "tokenize" else operation,
                 "outcome": outcome, "http_status": status if type(status) is int else None,
                 **measure(data, elapsed, operation)}
        if scope and operation != "tokenize":
            scope.calls.append(entry)
        directory = os.environ.get("LEDGER_LLM_LOG_DIR")
        if directory:
            with _writer_lock:
                _append(Path(directory), stamp.date(), entry)
    except Exception as exc:
        log.warning("LLM performance log unavailable: %s", type(exc).__name__)
