"""Clock, leases and Mongo failure paths for the dedicated suggestions worker."""
from datetime import timedelta
from unittest.mock import Mock

import pytest
from pymongo.errors import NetworkTimeout, ServerSelectionTimeoutError

from conftest import oid
from ledger import cli, suggestion_candidates, suggestions as s
from ledger.storage import now
from test_suggestions import MEMBER, checkout, one
from test_worker import worker


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setenv("LEDGER_OBSERVATION", "false")
    monkeypatch.setenv("LEDGER_SUGGESTIONS_ENABLED", "true")
    monkeypatch.setattr(suggestion_candidates, "feed", lambda *_: [])


@pytest.mark.parametrize("status", ["failed", "done", "cancelled", "missing"])
def test_recovers_exact_page_once_even_after_midnight(env, status):
    ledger, store, src, *_ = env
    stamp = now() - timedelta(days=2)
    src.data["members"] = [{**src.data["members"][0], "_id": oid(i)} for i in range(1, 42)]
    src.data["tool_checkouts"] = [checkout(501, 311, stamp, member_id=oid(41))]
    w = worker(env)
    s.schedule(ledger, stamp)
    one(w, "suggestion_scan")
    state = store.get("ledger_catalog", "suggestion-scan")
    assert state["page"]["cursor"] == oid(40)
    assert state["through"] == stamp - timedelta(days=1)
    if status == "missing":
        store.delete("ledger_outbox", state["job"])
    else:
        job = store.get("ledger_outbox", state["job"])
        job.update(status=status, attempts=10, lease="lost")
        store.put("ledger_outbox", job)
    s.schedule(ledger, now())
    s.schedule(ledger, now())
    resumed = one(w, "suggestion_scan")
    assert resumed["payload"] == state["page"] and resumed["attempts"] == 1
    assert store.count("ledger_outbox", {"kind": "suggestion_generate"}) == 1
    assert store.get(s.COLLECTION, str(oid(41)))["pending_ids"] == [str(oid(501))]
    assert not store.claim("ledger_outbox", kinds=["suggestion_scan"])
    state = store.get("ledger_catalog", "suggestion-scan")
    assert not state["running"] and state["through"] == stamp
    s.schedule(ledger, now())
    assert one(w, "suggestion_scan")["payload"]["since"] == stamp


def test_restore_legacy_missing_job_without_replaying_completed_members(env):
    ledger, store, src, *_ = env
    stamp = now()
    old = stamp - timedelta(days=3)
    day = old.date().isoformat()
    store.put("ledger_catalog", {"_id": "suggestion-scan", "running": True, "through": old,
                                 "day": day, "job": "gone"})
    store.put(s.COLLECTION, {"_id": MEMBER, "paragraph": "Saved."})
    src.data["tool_checkouts"] = [checkout(501, 311, stamp)]
    store.put("ledger_outbox", {"_id": f"suggestion_generate:{MEMBER}:{day}", "status": "done"})
    s.schedule(ledger, stamp)
    assert one(worker(env), "suggestion_scan")["payload"] == {"since": old, "until": stamp}
    assert "pending_ids" not in store.get(s.COLLECTION, MEMBER)
    assert not store.get("ledger_catalog", "suggestion-scan")["running"]


def test_schedule_respects_pending_and_live_leases_and_rejects_stale_commit(env):
    ledger, store, *_ = env
    s.schedule(ledger, now())
    w = worker(env)
    job = store.claim("ledger_outbox", kinds=["suggestion_scan"])
    s.schedule(ledger, now())
    assert store.get("ledger_outbox", job["_id"]) == job
    reclaimed = store.claim("ledger_outbox", clock=job["available_at"], kinds=["suggestion_scan"])
    w.outbox(job)
    assert store.get("ledger_catalog", "suggestion-scan")["running"]
    w.outbox(reclaimed)
    assert not store.get("ledger_catalog", "suggestion-scan")["running"]


def test_gate_survives_restart_without_blocking_requests_delivery_or_rechecks(env, monkeypatch):
    ledger, store, src, _, api, _ = env
    src.data["members"] = src.data["members"][:3]
    stamp = now()
    monkeypatch.setattr(s, "now", lambda: stamp)
    w = worker(env)
    for i in (1, 2):
        store.put(s.COLLECTION, {"_id": str(oid(i))})
        s.queue(store, "suggestion_generate", str(oid(i)), "night")
    lane = cli.outbox_filters("suggestions")
    assert w.step("ledger_outbox", **lane)
    w = worker(env)
    assert w.step("ledger_outbox", **lane)
    queued, = store.select("ledger_outbox", {"kind": "suggestion_render"})
    assert queued["available_at"] == stamp + timedelta(minutes=5)
    assert queued["attempts"] == 0 and "lease" not in queued
    assert "generation_lock" not in store.get(s.COLLECTION, str(oid(2)))
    s.queue(store, "suggestion_generate", MEMBER, "unchanged")
    s.request(ledger, str(oid(3)), "U3", "manual")
    assert w.step("ledger_outbox", **lane)
    assert store.get(s.COLLECTION, str(oid(3)))["revision"] == 1
    assert w.step("ledger_outbox", **lane)
    assert store.get(s.COLLECTION, str(oid(3)))["dm"]["ts"]
    assert w.step("ledger_outbox", **lane)
    assert store.get(s.COLLECTION, MEMBER)["revision"] == 1 and api.complete.call_count == 2
    assert not store.claim("ledger_outbox", clock=stamp + timedelta(seconds=299), **lane)
    stamp += timedelta(minutes=5)
    job = store.claim("ledger_outbox", clock=stamp, **lane)
    w.outbox(job)
    assert api.complete.call_count == 3 and store.get(s.COLLECTION, str(oid(2)))["revision"] == 1


class StopAfter:
    def __init__(self, count):
        self.count = count
        self.waits = []

    def is_set(self):
        return len(self.waits) >= self.count

    def wait(self, delay):
        self.waits.append(delay)


@pytest.mark.parametrize(("value", "expected"), [(None, 30), ("8", 8), ("0", 30), ("bad", 30)])
def test_suggestion_loop_backs_off_resets_and_uses_idle_setting(env, monkeypatch, value, expected):
    key = "LEDGER_SUGGESTIONS_IDLE_POLL_SECONDS"
    monkeypatch.delenv(key, raising=False)
    if value is not None:
        monkeypatch.setenv(key, value)
    w = worker(env)
    w.next_suggestion_at = now() + timedelta(minutes=5)
    w.step = Mock(side_effect=[NetworkTimeout()] * 6 + [False, ServerSelectionTimeoutError()])
    stop = StopAfter(8)
    cli.run_suggestions(w, stop)
    assert stop.waits == [60, 120, 240, 480, 900, 900, expected, 60]
    assert w.step.call_args.kwargs["exclude"] == ["suggestion_render"]


def test_startup_retries_only_mongo_connectivity_in_dedicated_worker(env, monkeypatch):
    ledger, store, src, composer, _, slack = env
    monkeypatch.setattr(cli, "dependencies", lambda: (ledger, composer, slack))
    monkeypatch.setattr("sys.argv", ["ledger", "worker", "--queue", "suggestions"])
    monkeypatch.setattr(store, "ready", Mock(side_effect=[ServerSelectionTimeoutError(), None, None]), raising=False)
    monkeypatch.setattr(src, "ready", Mock(side_effect=[NetworkTimeout(), RuntimeError("invalid topology")]))
    waits = []
    monkeypatch.setattr(cli.time, "sleep", waits.append)
    with pytest.raises(RuntimeError, match="invalid topology"):
        cli.main()
    assert waits == [60, 120]


def test_transient_source_read_failures_do_not_replace_recommendations(env, monkeypatch):
    monkeypatch.setattr(suggestion_candidates, "attendance", Mock(side_effect=NetworkTimeout()))
    with pytest.raises(NetworkTimeout):
        suggestion_candidates.class_choice(env[2], MEMBER, [{}], now(), set(), True, {})
    monkeypatch.setattr(s.history, "_excerpts", Mock(side_effect=NetworkTimeout()))
    with pytest.raises(NetworkTimeout):
        s.history.excerpts(worker(env), MEMBER, now(), set())


def test_connection_loss_inside_claimed_scan_releases_job_and_backs_off(env, monkeypatch):
    ledger, store, src, *_ = env
    monkeypatch.setattr(src, "suggestion_page", Mock(side_effect=NetworkTimeout()))
    stop = StopAfter(1)
    cli.run_suggestions(worker(env), stop)
    job, = store.select("ledger_outbox", {"kind": "suggestion_scan"})
    assert stop.waits == [60] and job["attempts"] == 0 and job["status"] == "pending"
    assert job["last_error"] == "NetworkTimeout"
    assert store.get("ledger_catalog", "suggestion-scan")["running"]
