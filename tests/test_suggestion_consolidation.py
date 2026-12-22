from datetime import timedelta
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from conftest import oid
from ledger import suggestion_queue as q, suggestions as s
from ledger.storage import enqueue, now
from test_suggestions import MEMBER, checkout, one
from test_worker import worker


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is needed to run the report with a mock db")
def test_report_counts_members_across_a_partial_upgrade(env, monkeypatch):
    store = env[1]
    clock = now()
    gate = clock + timedelta(minutes=2)
    # The last member has two triggers, one with a retry after the second slot.
    for member, key, kind, delay, fields in [
        ("a", "2026-12-09", "suggestion_generate", 0, {}),
        ("a", "forced", "suggestion_generate", 0, {"backfill": True}),
        ("b", "prior", "suggestion_render", 0, {}),
        ("b", "again", "suggestion_render", 15, {}),
        ("c", "check", "suggestion_generate", 0, {}),
        ("d", "dm", "suggestion_generate", 0, {"priority": True}),
    ]:
        store.put(q.OUTBOX, {"_id": f"suggestion_generate:{member}:{key}", "kind": kind, "status": "pending",
                             "available_at": clock + timedelta(minutes=delay), "payload": {"member_id": member, **fields}})
    script = """
        const fs = require('node:fs'), vm = require('node:vm');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        const aggregate = () => ({toArray: () => []});
        const db = {
          getName: () => 'test',
          ledger_catalog: {findOne: query => input[query._id]},
          ledger_outbox: {
            find: query => ({sort: () => ({toArray: () => input.jobs.filter(j => query.status.$in.includes(j.status))})}),
            countDocuments: () => 0, aggregate
          },
          ledger_checkout_suggestions: {aggregate}
        };
        vm.runInNewContext(fs.readFileSync('scripts/suggestion-progress.mongosh.js','utf8'), {db, print:console.log});
    """
    def report():
        data = {"suggestion-scan": {"day": "2026-12-09"}, "suggestion-generation": {"next_at": gate},
                "jobs": store.select(q.OUTBOX)}
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=Path(__file__).parents[1],
                                input=json.dumps(data, default=lambda d: int(d.timestamp()*1000)),
                                text=True, capture_output=True, check=True)
        return {key: val.strip() for line in result.stdout.splitlines() if ":" in line
                for key, val in [line.split(":", 1)]}

    before = report()
    atomic = store.atomic
    def observe(fn):
        count = atomic(fn)
        if count:
            during = report()
            for key in ("Background requests", "Unique members queued", "Awaiting evaluation",
                        "Queued regeneration", "From current scan", "Priority requests", "Last scheduled start"):
                assert during[key] == before[key]
        return count

    monkeypatch.setattr(store, "atomic", observe)
    assert q.consolidate(store, clock, batch_size=2) == 5
    assert before["Background requests"] == "5" and before["Unique members queued"] == "3"
    assert before["Queued regeneration"] == "2" and before["From current scan"] == "1"
    assert before["Awaiting evaluation"] == before["Priority requests"] == "1"
    assert before["Last scheduled start"] == (clock + timedelta(minutes=15)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def test_legacy_queue_resumes_and_keeps_every_trigger(env, monkeypatch):
    _, store, *_ = env
    clock = now()
    for i in range(315):
        enqueue(store, q.OUTBOX, str(i), "suggestion_render", {"member_id": str(i % 122)})
    priority = {"member_id": "0", "priority": True}
    for kind in ("suggestion_delivery", "suggestion_generate"):
        enqueue(store, q.OUTBOX, kind, kind, priority)
    active = store.claim(q.OUTBOX, kinds=["suggestion_generate"], prioritize=True)
    enqueue(store, q.OUTBOX, "lease", "suggestion_generate", {"member_id": "0"})
    lease = store.claim(q.OUTBOX, kinds=["suggestion_generate"])
    atomic = store.atomic
    calls = 0

    def interrupted(fn):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ConnectionError()
        return atomic(fn)

    with monkeypatch.context() as patch:
        patch.setattr(store, "atomic", interrupted)
        with pytest.raises(ConnectionError):
            q.consolidate(store, clock)
    assert q.consolidate(store, clock) == 315 - 80
    assert q.consolidate(store, clock) == 0
    runnable = store.select(q.OUTBOX, {"kind": "suggestion_render", "status": "pending"})
    assert len(runnable) == len({j["payload"]["member_id"] for j in runnable}) == 122
    assert {key for j in runnable for key in [j["_id"], *j["covered_jobs"]]} == {str(i) for i in range(315)}
    assert store.get(q.OUTBOX, active["_id"]) == active
    assert store.get(q.OUTBOX, lease["_id"]) == lease
    assert store.get(q.OUTBOX, "suggestion_delivery")["status"] == "pending"
    assert q.consolidate(store, lease["available_at"]) == 1
    assert store.get(q.OUTBOX, "lease")["status"] == "merged"


def test_shared_forced_refresh_survives_lost_ack_and_later_run_forces_again(env, monkeypatch):
    ledger, store, src, _, api, _ = env
    src.data["members"] = src.data["members"][:1]
    monkeypatch.setattr(s.candidates, "feed", lambda *_: [])
    w = worker(env)
    s.queue(store, "suggestion_generate", MEMBER, "day")
    for run in ("one", "two", "two"):
        assert s.backfill(ledger, run)["queued"] == 1
    assert store.count(q.OUTBOX, {"status": "pending", "kind": "suggestion_generate"}) == 1
    job = store.claim(q.OUTBOX, kinds=["suggestion_generate"])
    w.outbox(job)
    assert store.get(s.COLLECTION, MEMBER)["revision"] == 1
    recovered = store.claim(q.OUTBOX, job["available_at"], kinds=["suggestion_generate"])
    w.outbox(recovered)
    w.finish(q.OUTBOX, recovered, "done")
    assert api.complete.call_count == 1
    for run in ("one", "two"):
        receipt = store.get(q.OUTBOX, f"suggestion_generate:{MEMBER}:backfill:{run}")
        assert receipt["status"] == "done" and receipt["backfill_applied"] and receipt["applied_revision"] == 1
    s.backfill(ledger, "three")
    one(w, "suggestion_generate")
    deferred = store.get(q.OUTBOX, f"suggestion_generate:{MEMBER}:backfill:three")
    assert deferred["kind"] == "suggestion_render" and deferred["status"] == "pending"
    monkeypatch.setattr(s, "now", lambda: deferred["available_at"])
    job = store.claim(q.OUTBOX, s.now(), kinds=["suggestion_render"])
    w.outbox(job)
    w.finish(q.OUTBOX, job, "done")
    assert store.get(s.COLLECTION, MEMBER)["revision"] == 2
    assert api.complete.call_count == 2


def test_request_arrives_during_inference_and_is_checked_afterward(env, monkeypatch):
    _, store, src, _, api, _ = env
    w = worker(env)
    monkeypatch.setattr(s.candidates, "feed", lambda *_: [])
    stamp = now()
    src.data["tool_checkouts"] = [checkout(500, 311, stamp)]
    store.put(s.COLLECTION, {"_id": MEMBER, "pending_ids": [str(oid(500))]})
    s.queue(store, "suggestion_generate", MEMBER, "a")

    def arrive(*args, **kwargs):
        src.data["tool_checkouts"].append(checkout(501, 321, stamp))
        row = store.get(s.COLLECTION, MEMBER)
        row["pending_ids"].append(str(oid(501)))
        store.put(s.COLLECTION, row)
        s.queue(store, "suggestion_generate", MEMBER, "b")
        s.queue(store, "suggestion_generate", MEMBER, "history:b")
        return "fallback"

    api.complete.side_effect = arrive
    one(w, "suggestion_generate")
    assert store.get(s.COLLECTION, MEMBER)["pending_ids"] == [str(oid(501))]
    assert store.count(q.OUTBOX, {"status": "pending", "kind": "suggestion_generate"}) == 1
    api.complete.side_effect = None
    monkeypatch.setattr(s, "now", lambda: stamp + timedelta(minutes=6))
    one(w, "suggestion_generate")
    row = store.get(s.COLLECTION, MEMBER)
    assert row["revision"] == 2 and row["pending_ids"] == [] and row["checkout_ids"] == [str(oid(501))]


def test_retry_merges_into_pending_followup_without_shortening_backoff(env):
    store = env[1]
    w = worker(env)
    s.queue(store, "suggestion_generate", MEMBER, "a", backfill=True, run_id="a")
    live = store.claim(q.OUTBOX, kinds=["suggestion_generate"])
    s.queue(store, "suggestion_generate", MEMBER, "b")
    start = now()
    w.finish(q.OUTBOX, live, "pending", 250, "TimeoutError")
    s.queue(store, "suggestion_generate", MEMBER, "c")
    assert not store.claim(q.OUTBOX, start + timedelta(seconds=249), kinds=q.KINDS)
    retry = store.claim(q.OUTBOX, start + timedelta(seconds=251), kinds=q.KINDS)
    assert q.forced(retry) and retry["attempts"] == 2
    w.finish(q.OUTBOX, retry, "failed", error="TimeoutError")
    assert store.count(q.OUTBOX, {"status": "failed", "last_error": "TimeoutError"}) == 3
    assert "job" not in store.get("ledger_catalog", "suggestion-pending:" + MEMBER)
