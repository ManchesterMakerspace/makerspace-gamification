"""Task dependencies on the current paragraph, including the paged nightly scan."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from pymongo.errors import NetworkTimeout

from conftest import oid
from ledger import suggestion_candidates as c, suggestions as s
from ledger.storage import now
from test_suggestion_beginner import AT, task
from test_suggestions import MEMBER, checkout, one
from test_worker import worker


TASK = str(oid(601))
SECOND = str(oid(2))
END = AT + timedelta(days=4)


@pytest.fixture(autouse=True)
def isolate(env, monkeypatch):
    monkeypatch.setenv("LEDGER_OBSERVATION", "false")
    monkeypatch.setenv("LEDGER_SUGGESTIONS_ENABLED", "true")
    monkeypatch.setenv("LEDGER_SUGGESTIONS_TIME", "00:00")
    monkeypatch.setattr(c, "feed", lambda *_: [])
    monkeypatch.setattr(s, "now", lambda: AT)
    for member in env[2].data["members"]:
        member["expirationTime"] = int((AT + timedelta(days=60)).timestamp() * 1000)
    env[2].data["volunteer_tasks"] = [task(601, "Sort bolts")]


def saved(member=MEMBER, **changes):
    return {"_id": member, "revision": 5, "expiration": END, "generated_at": AT - timedelta(days=3),
            "paragraph": "Explore a checkout for Tool1-1. Consider claiming Sort bolts.",
            "recommendations": [{"kind": "tool", "id": str(oid(311)), "name": "Tool1-1"},
                                {"kind": "task", "id": TASK, "name": "Sort bolts"}],
            "generation": {"outcome": "fallback", "variation": "previous"},
            "dm": {"enabled": True, "binding": "request", "slack_id": "U1", "ts": "123.456"}} | changes


def scan(env, at=AT):
    s.schedule(env[0], at)
    one(worker(env), "suggestion_scan")
    return env[1].get("ledger_catalog", "suggestion-scan")


@pytest.mark.parametrize("valid_output", [False, True])
def test_generation_tracks_only_current_task_and_preserves_seven_days(env, valid_output):
    ledger, store, src, _, api, _ = env
    if valid_output:
        api.complete.return_value = '["You could [[1]].", "You could also [[2]]."]'
    w = worker(env)
    s.request(ledger, MEMBER, "U1", "first")
    one(w, "suggestion_generate")
    row = store.get(s.COLLECTION, MEMBER)
    assert row["generation"]["outcome"] == ("generated" if valid_output else "fallback")
    assert row["volunteer_task_id"] == TASK and "Sort bolts" in row["paragraph"]
    assert row["expiration"] == AT + timedelta(days=7)

    src.data["volunteer_tasks"] = [task(602, "Clean benches")]
    s.request(ledger, MEMBER, "U1", "second")
    one(w, "suggestion_generate")
    assert store.get(s.COLLECTION, MEMBER)["volunteer_task_id"] == str(oid(602))
    src.data["volunteer_tasks"] = []
    src.data["volunteer_events"] = [dict(_id=oid(601), title="Spring cleaning", status="open",
                                         event_date=AT + timedelta(days=2))]
    s.request(ledger, MEMBER, "U1", "third")
    one(w, "suggestion_generate")
    row = store.get(s.COLLECTION, MEMBER)
    assert any(o["kind"] == "volunteer" for o in row["recommendations"])
    assert "volunteer_task_id" not in row


def test_legacy_backfill_does_not_change_saved_expiration_or_spend_a_slot(env):
    ledger, store, _, _, api, _ = env
    s.request(ledger, MEMBER, "U1", "first")
    one(worker(env), "suggestion_generate")
    old = store.get(s.COLLECTION, MEMBER)
    old.pop("volunteer_task_id")
    old["expiration"] = AT + timedelta(hours=5)
    store.put(s.COLLECTION, old)
    store.put(s.COLLECTION, saved(SECOND, recommendations=[{"kind": "volunteer", "id": TASK}]))
    store.put(s.COLLECTION, saved(str(oid(3)), expiration=AT - timedelta(hours=1)))
    scan(env)
    assert store.get(s.COLLECTION, MEMBER) == dict(old, volunteer_task_id=TASK)
    assert "volunteer_task_id" not in store.get(s.COLLECTION, SECOND)
    expired = store.get(s.COLLECTION, str(oid(3)))
    assert expired["volunteer_task_id"] == TASK and expired["expiration"] < AT
    one(worker(env), "suggestion_generate")
    assert store.get(s.COLLECTION, MEMBER)["revision"] == old["revision"]
    assert not store.get("ledger_catalog", "suggestion-generation")
    assert api.complete.call_count == 1


def two_pages(env):
    _, store, src, *_ = env
    src.data["members"] = [dict(src.data["members"][0], _id=oid(i)) for i in range(1, 42)]
    src.data["volunteer_tasks"][0]["status"] = "claimed"
    for i in (1, 2, 41):
        store.put(s.COLLECTION, saved(str(oid(i))))


def test_one_lookup_across_pages_and_workers_even_with_deferred_render(env, monkeypatch):
    _, store, src, _, api, _ = env
    two_pages(env)
    s.queue(store, "suggestion_generate", MEMBER, "older")
    earlier = store.get("ledger_outbox", f"suggestion_generate:{MEMBER}:older")
    earlier.update(kind="suggestion_render", available_at=AT + timedelta(minutes=5))
    store.put("ledger_outbox", earlier)
    spy = Mock(wraps=src.suggestion_page)
    monkeypatch.setattr(src, "suggestion_page", spy)
    state = scan(env)
    assert state["unavailable_tasks"] == [{"id": TASK, "checked_at": AT}]
    one(worker(env), "suggestion_scan")
    assert "unavailable_tasks" not in store.get("ledger_catalog", "suggestion-scan")
    reads = [call for call in spy.call_args_list if call.args[0] == "volunteer_tasks"]
    assert len(reads) == 1 and reads[0].args[1]["_id"]["$in"] == [oid(601)]
    jobs = store.select("ledger_outbox", {"status": "pending"})
    assert len(jobs) == 3
    for member in (MEMBER, SECOND, str(oid(41))):
        assert store.get(s.COLLECTION, member) == saved(member, volunteer_task_id=TASK, expiration=AT)
        assert sum(j["payload"]["member_id"] == member for j in jobs) == 1
    assert store.get("ledger_outbox", earlier["_id"])["kind"] == "suggestion_render"
    api.complete.assert_not_called()


@pytest.mark.parametrize("reason", ["missing", "failed", "retry", "age", "midnight"])
def test_reopened_task_seen_after_interruption_or_delay(env, monkeypatch, reason):
    ledger, store, src, *_ = env
    two_pages(env)
    stamp = AT.replace(hour=4, minute=59) if reason == "midnight" else AT
    monkeypatch.setattr(s, "now", lambda: stamp)
    state = scan(env, stamp)
    assert state["unavailable_tasks"]
    src.data["volunteer_tasks"][0]["status"] = "available"
    if reason == "missing":
        store.delete("ledger_outbox", state["job"])
    elif reason in ("failed", "retry"):
        job = store.get("ledger_outbox", state["job"])
        job.update(status="failed" if reason == "failed" else "pending", last_error="NetworkTimeout")
        store.put("ledger_outbox", job)
    elif reason == "age":
        stamp += s.TASK_CACHE_AGE
    else:
        stamp += timedelta(minutes=2)
    s.schedule(ledger, stamp)
    resumed = store.claim("ledger_outbox", clock=max(stamp, now()), kinds=["suggestion_scan"])
    worker(env).outbox(resumed)
    assert store.get(s.COLLECTION, str(oid(41)))["expiration"] == END


@pytest.mark.parametrize("cause", ["reusable", "prerequisite", "reporter", "repeatable"])
def test_personal_restriction_cannot_invalidate_another_member(env, cause):
    _, store, src, *_ = env
    parent = src.data["volunteer_tasks"][0]
    if cause in ("reusable", "repeatable"):
        parent["status"] = cause
        src.data["volunteer_tasks"].append(task(602, "Claim", status="completed",
                                                 claimed_by_id=oid(1), parent_task_id=oid(601)))
    elif cause == "prerequisite":
        parent["prerequisite_tool_ids"] = [str(oid(311))]
        src.data["tool_checkouts"] = [checkout(501, 311, AT, revoked_at=AT),
                                      checkout(502, 311, AT, member_id=oid(2))]
    else:
        parent["ticket_id"] = 999
        src.data["fix_tickets"] = [dict(_id=999, status="open", reporter_id=oid(1))]
    for member in (MEMBER, SECOND):
        store.put(s.COLLECTION, saved(member, volunteer_task_id=TASK))
    scan(env)
    assert store.get(s.COLLECTION, MEMBER)["expiration"] == (END if cause == "repeatable" else AT)
    assert store.get(s.COLLECTION, SECOND)["expiration"] == END


@pytest.mark.parametrize("changes", [None, {"status": "cancelled"}, {"status": "completed"},
                                    {"parent_task_id": oid(800)}, {"shop_id": oid(201)},
                                    {"status": "recurring", "next_available": AT + timedelta(days=1)},
                                    {"status": "repeatable", "day_of_week": 3}, {"ticket_id": 999}])
def test_task_wide_removal_expires_whole_paragraph_and_queues_replacement(env, changes):
    _, store, src, *_ = env
    src.data["shops"][0]["disabled"] = True
    src.data["volunteer_tasks"] = [] if changes is None else [task(601, "Sort bolts", **changes)]
    store.put(s.COLLECTION, saved(volunteer_task_id=TASK, recommendations=[]))
    scan(env)
    assert store.get(s.COLLECTION, MEMBER)["expiration"] == AT
    one(worker(env), "suggestion_generate")
    replacement = store.get(s.COLLECTION, MEMBER)
    assert replacement["revision"] == 6 and "volunteer_task_id" not in replacement
    assert "Sort bolts" not in replacement["paragraph"]


def test_deadlines_include_overlapping_checkouts_and_earlier_class(env):
    src = env[2]
    src.data["volunteer_tasks"] = [task(601, "Sort bolts", [311, 321])]
    rows = [checkout(501, 311, AT, expires_on=AT), checkout(502, 311, AT, expires_on=AT + timedelta(days=2)),
            checkout(503, 321, AT, expires_on=AT), checkout(504, 321, AT)]
    options, _ = c.choices(src, MEMBER, rows, [], [], AT)
    assert c.expiration(options, AT) == datetime(2026, 12, 17, 5, tzinfo=timezone.utc)
    course = {"kind": "class", "starts_at": (AT + timedelta(days=2)).isoformat()}
    assert c.expiration(options + [course], AT) == AT + timedelta(hours=40)
    rows.append(checkout(505, 311, AT))
    options, _ = c.choices(src, MEMBER, rows, [], [], AT)
    assert c.expiration(options, AT) == AT + timedelta(days=7)


def test_weekday_seven_stays_open_through_monday_across_dst(env):
    src = env[2]
    sunday = datetime(2026, 3, 8, 6, tzinfo=timezone.utc)
    src.data["volunteer_tasks"] = [task(601, "Sort bolts", status="repeatable", day_of_week=7)]
    options, _ = c.choices(src, MEMBER, [], [], [], sunday)
    assert c.expiration(options, sunday) == datetime(2026, 3, 10, 4, tzinfo=timezone.utc)


def test_source_failure_does_not_publish_cache_or_advance_page(env, monkeypatch):
    ledger, store, src, *_ = env
    two_pages(env)
    read = src.suggestion_page

    def interrupt(name, *args, **kwargs):
        if name == "volunteer_tasks":
            raise NetworkTimeout()
        return read(name, *args, **kwargs)

    monkeypatch.setattr(src, "suggestion_page", interrupt)
    s.schedule(ledger, AT)
    before = store.get("ledger_catalog", "suggestion-scan")
    with pytest.raises(NetworkTimeout):
        worker(env).step("ledger_outbox", kinds=["suggestion_scan"])
    assert store.get("ledger_catalog", "suggestion-scan") == before
    assert store.get(s.COLLECTION, MEMBER) == saved()
    assert not store.select("ledger_outbox", {"kind": "suggestion_generate"})


def test_claim_during_inference_defers_stale_output(env):
    ledger, store, src, _, api, _ = env
    s.request(ledger, MEMBER, "U1", "first")

    def claim(*args, **kwargs):
        src.data["volunteer_tasks"][0]["status"] = "claimed"
        return '["You could [[1]].", "You could [[2]]."]'

    api.complete.side_effect = claim
    w = worker(env)
    assert w.step("ledger_outbox", kinds=["suggestion_generate"])
    job, = store.select("ledger_outbox", {"kind": "suggestion_generate"})
    assert job["status"] == "pending" and job["attempts"] == 0
    assert "paragraph" not in store.get(s.COLLECTION, MEMBER)
    retried = store.claim("ledger_outbox", clock=job["available_at"], kinds=["suggestion_generate"])
    w.outbox(retried)
    assert "Sort bolts" not in store.get(s.COLLECTION, MEMBER)["paragraph"]


def test_scan_cannot_expire_a_newer_revision(env, monkeypatch):
    _, store, src, *_ = env
    store.put(s.COLLECTION, saved())
    src.data["volunteer_tasks"] = []
    updated = saved(revision=6, volunteer_task_id=str(oid(602)), recommendations=[])
    check = c.check_tasks

    def replace(*args):
        result = check(*args)
        store.put(s.COLLECTION, updated)
        return result

    monkeypatch.setattr(c, "check_tasks", replace)
    scan(env)
    assert store.get(s.COLLECTION, MEMBER) == updated


def test_old_scan_lease_cannot_publish_cache_or_expire_members(env):
    ledger, store, src, *_ = env
    two_pages(env)
    s.schedule(ledger, AT)
    old = store.claim("ledger_outbox", kinds=["suggestion_scan"])
    current = store.claim("ledger_outbox", clock=old["available_at"], kinds=["suggestion_scan"])
    worker(env).outbox(old)
    assert store.get(s.COLLECTION, MEMBER) == saved()
    assert "unavailable_tasks" not in store.get("ledger_catalog", "suggestion-scan")
    src.data["volunteer_tasks"][0]["status"] = "available"
    worker(env).outbox(current)
    assert store.get(s.COLLECTION, MEMBER) == saved(volunteer_task_id=TASK)


def test_in_flight_generation_cannot_undo_scan_invalidation(env):
    ledger, store, src, _, api, _ = env
    store.put(s.COLLECTION, saved(volunteer_task_id=TASK))
    s.request(ledger, MEMBER, "U1", "manual")

    def invalidate(*args, **kwargs):
        src.data["volunteer_tasks"][0]["status"] = "claimed"
        scan(env)
        # Even a release before the final source read must not overwrite the scan's update.
        src.data["volunteer_tasks"][0]["status"] = "available"
        return '["You could [[1]].", "You could [[2]]."]'

    api.complete.side_effect = invalidate
    assert worker(env).step("ledger_outbox", kinds=["suggestion_generate"])
    row = store.get(s.COLLECTION, MEMBER)
    assert row["expiration"] == AT and row["revision"] == 5
    assert store.get("ledger_outbox", f"suggestion_generate:{MEMBER}:manual")["status"] == "pending"


def test_replayed_daily_scan_still_rebuilds_newly_invalid_task(env):
    _, store, src, *_ = env
    store.put(s.COLLECTION, saved())
    src.data["volunteer_tasks"] = []
    day = AT.date().isoformat()
    store.put("ledger_catalog", {"_id": "suggestion-scan", "running": True, "through": AT - timedelta(days=1),
                                 "day": day, "job": "gone"})
    store.put("ledger_outbox", {"_id": f"suggestion_generate:{MEMBER}:{day}", "status": "done"})
    scan(env)
    assert store.get(s.COLLECTION, MEMBER)["expiration"] == AT
    job, = store.select("ledger_outbox", {"status": "pending"})
    assert job["kind"] == "suggestion_generate" and job["payload"]["member_id"] == MEMBER


def test_new_earlier_cutoff_does_not_change_prompt_or_consume_generation(env):
    ledger, store, src, _, api, _ = env
    src.data["tool_checkouts"] = [checkout(501, 311, AT - timedelta(days=3))]
    src.data["volunteer_tasks"] = [task(601, "Sort bolts", [311])]
    s.request(ledger, MEMBER, "U1", "first")
    one(worker(env), "suggestion_generate")
    original = store.get(s.COLLECTION, MEMBER)
    assert original["expiration"] == AT + timedelta(days=7)
    src.data["tool_checkouts"][0]["expires_on"] = AT
    scan(env)
    cutoff = datetime(2026, 12, 15, 5, tzinfo=timezone.utc)
    assert store.get(s.COLLECTION, MEMBER)["expiration"] == cutoff
    one(worker(env), "suggestion_generate")
    row = store.get(s.COLLECTION, MEMBER)
    assert row["expiration"] == cutoff and row["generation"] == original["generation"]
    assert not store.get("ledger_catalog", "suggestion-generation")
    assert api.complete.call_count == 1
