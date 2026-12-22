import os
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import patch

import pytest
from pymongo.errors import OperationFailure

from conftest import oid
from ledger import suggestion_candidates as c, suggestion_history as h, suggestions as s
from ledger.domain import Denied
from ledger.prompt_library import library_template, validate_template, variables_for
from ledger.storage import now
from ledger.suggestion_text import compose, member_context
from test_worker import worker

MEMBER = str(oid(1))
UTC = timezone.utc


def checkout(i, tool, at, **extra):
    return dict(_id=oid(i), member_id=oid(1), tool_id=oid(tool), checked_out_at=at) | extra


def one(w, kind):
    job = w.store.claim("ledger_outbox", kinds=[kind])
    assert job
    w.outbox(job)
    w.finish("ledger_outbox", job, "done")
    return job


def test_nightly_coalesces_real_grants_without_game_subscription_or_slack(env, monkeypatch):
    ledger, store, src, _, api, slack = env
    monkeypatch.setenv("LEDGER_OBSERVATION", "false")
    monkeypatch.setattr(c, "feed", lambda *_: [])
    stamp = now()
    src.data["slack_users"] = []
    member = src.data["members"][0]
    member.update(subscription=False, firstname="Robin", startDate=stamp - timedelta(days=500),
                  continuous_paid_membership_months=14, continuous_paid_membership_estimated=False)
    old = stamp - timedelta(days=4)
    recent = stamp - timedelta(hours=6)
    src.data["tool_checkouts"] = [
        checkout(500, 311, recent), checkout(501, 321, recent, renewed_from_id=oid(490)),
        checkout(502, 331, recent, reinstated_from_id=oid(480)), checkout(503, 341, old, updated_at=recent),
        checkout(504, 351, recent, revoked_at=stamp), checkout(505, 312, recent, superseded_by_id=oid(501)),
        checkout(506, 322, recent, expires_on=old), checkout(507, 332, recent, member_id=oid(2))]
    src.data["members"][1]["expirationTime"] = int(stamp.timestamp() * 1000)
    w = worker(env)
    s.schedule(ledger, stamp)
    s.schedule(ledger, stamp)
    assert len(store.select("ledger_outbox", {"kind": "suggestion_scan"})) == 1
    one(w, "suggestion_scan")
    assert [r["_id"] for r in store.select(s.COLLECTION)] == [MEMBER]
    assert store.get(s.COLLECTION, MEMBER)["pending_ids"] == [str(oid(500)), str(oid(501))]
    one(w, "suggestion_generate")
    saved = store.get(s.COLLECTION, MEMBER)
    assert saved["revision"] == 1 and saved["generation"]["outcome"] == "fallback"
    assert saved["checkout_ids"] == [str(oid(500)), str(oid(501))] and saved["pending_ids"] == []
    assert saved["paragraph"].startswith("Robin, ") and 30 < len(saved["paragraph"]) <= 500
    assert saved["expiration"] == saved["generated_at"] + timedelta(days=7)
    assert not store.select("ledger_outbox", {"kind": "suggestion_delivery"})
    prompt = api.complete.call_args.args[0][1]["content"]
    assert "14" not in saved["paragraph"] and "continuous_membership_months" not in prompt and "Robin" not in prompt
    slack.chat_postMessage.assert_not_called()
    assert not ledger.participant(MEMBER)
    # The next successful window starts at the previous watermark even after downtime.
    s.schedule(ledger, stamp + timedelta(days=3))
    scan = one(w, "suggestion_scan")
    assert scan["payload"]["since"] == stamp
    one(w, "suggestion_generate")
    assert store.get(s.COLLECTION, MEMBER)["revision"] == 1 and api.complete.call_count == 1


def test_class_history_tool_and_volunteer_selection(env):
    _, _, src, *_ = env
    at = datetime(2026, 3, 7, 15, tzinfo=UTC)
    tomorrow = at + timedelta(days=1)
    member = oid(1)
    src.data["tool_checkout_requests"] = [dict(_id=oid(700), tool_id=oid(312), member_id=member, status="open")]
    src.data["tool_groups"] = [{"_id":oid(730), "included_tool_ids":[oid(321)]}]
    src.data["tool_checkout_requests"].append(dict(_id=oid(701), tool_group_id=oid(730), member_id=member, status="open"))
    src.data["tools"][2]["open"] = True
    rows = [checkout(500, 311, at), checkout(501, 314, at, revoked_at=at)]
    src.data["eventbrite_attendees"] = [
        dict(_id=oid(801 + i), member_id=member, event_id=str(i), organization_id="a", **state)
        for i, state in enumerate([{}, {}, {"refunded": True}, {"link_conflict": True}, {"invalidated_at": at}])]
    src.data["eventbrite_events"] = [
        dict(_id=oid(820+i), organization_id=org, eventbrite_id=str(key), name=name, starts_at=start)
        for i, (org, key, name, start) in enumerate([
            ("a", 0, "Wood 101", at-timedelta(days=7)), ("a", 1, "Metal 102", tomorrow),
            ("a", 2, "wood 102", at-timedelta(days=2)), ("other", 0, "wood 102", at-timedelta(days=2))])]
    src.data["volunteer_events"] = [
        dict(_id=oid(840+i), title=title, status=status, event_date=day, prerequisite_tool_ids=reqs)
        for i, (title, status, day, reqs) in enumerate([
            ("Shop cleanup", "open", tomorrow, [oid(311)]), ("Starts today", "open", at, []),
            ("Unavailable", "open", tomorrow, [oid(313)]), ("Closed event", "closed", tomorrow, [])])]
    def option(i, name):
        start = at + timedelta(days=2 + i)
        return {"kind":"class", "id":str(i), "name":name, "exact_title":name,
                "date":start.date().isoformat(), "starts_at":start.isoformat(), "tickets_remaining":3}
    classes = [option(i, name) for i, name in enumerate(["Wood 101", "Metal 102", "Wood 201", "wood 102", "Unrelated 102"])]
    options, stats = c.choices(src, MEMBER, rows, [str(oid(500))], classes, at)
    assert [o["name"] for o in options if o["kind"] == "class"] == ["wood 102"]
    assert stats["repeat_or_booked"] == 2 and stats["progressions"] == 2
    assert [o["name"] for o in options if o["kind"] == "volunteer"] == ["Shop cleanup"]
    assert not {str(oid(i)) for i in [311,312,313,314,321,322]} & {o["id"] for o in options}
    assert c.expiration(options, at) == datetime(2026, 3, 8, 5, tzinfo=UTC)
    assert c.expiration([{"kind": "volunteer", "date": "2026-03-09"}], at).hour == 4  # daylight time
    with patch.object(c, "attendance", side_effect=OperationFailure("unavailable")):
        remaining, stats = c.choices(src, MEMBER, rows, [], classes, at)
    assert stats["class_history_unavailable"] and all(o["kind"] != "class" for o in remaining)


@pytest.mark.parametrize("introductory", [False, True])
def test_public_feed_checks_capacity_source_class_and_time(introductory):
    at = datetime(2026, 3, 7, 15, tzinfo=UTC)
    cutoff = at + timedelta(hours=48)
    row = dict(name="Wood 101", source="Eventbrite", status="live",
               tickets_remaining=2, starts_at=cutoff.astimezone(c.EASTERN).isoformat())
    overrides = [
        {}, {"name": "Open House Workshop"}, {"name": "Dinner"}, {"source": "Google"}, {"status": "canceled"},
        {"tickets_remaining": 1}, {"tickets_remaining": 0}, {"tickets_remaining": None}, {"tickets_remaining": "2"},
        {"starts_at": (at - timedelta(seconds=1)).isoformat()}, {"starts_at": at.isoformat()},
        {"starts_at": (cutoff - timedelta(seconds=1)).astimezone(c.EASTERN).isoformat()},
        {"starts_at": cutoff.replace(tzinfo=None).isoformat()}, {"starts_at": None},
    ]
    listings = [row | override | {"eventbrite_id": str(i)} for i, override in enumerate(overrides)]
    with patch.object(c.requests, "get") as get:
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.return_value = [json.dumps(listings).encode()]
        assert [r["id"] for r in c.feed(at, introductory)] == ["0"]
        assert all(call.kwargs["params"]["min_tickets_remaining"] == 2 for call in get.call_args_list)
        assert all(call.kwargs["headers"]["Cache-Control"] == "no-cache" for call in get.call_args_list)


def test_verified_task_and_sanitized_tool_interest_change_the_selection(env):
    _, _, src, *_ = env
    at = now()
    for idx, tool in enumerate(src.data["tools"]):
        tool["name"] = "Tool " + str(idx)
    # No checkout or volunteer signal initially favors shop 5.
    src.data["tools"][-4]["name"] = "Welding station"
    def tools(interests=()):
        return {o["name"] for o in c.choices(src, MEMBER, [], [], [], at, interests)[0]}
    assert "Welding station" not in tools()
    assert "Welding station" in tools(["Interested in welding"])
    src.data["volunteer_credits"] = [dict(_id=oid(851), member_id=oid(1), task_id=oid(853), status="approved")]
    src.data["volunteer_tasks"] = [dict(_id=oid(853), shop_id=oid(205), status="completed", title="Bench cleanup",
                                        claimed_by_id=oid(1), verified_by_id=oid(2))]
    assert "Welding station" in tools()
    src.data["volunteer_credits"].append(dict(_id=oid(852), member_id=oid(1), reversal_of_id=oid(851), status="reversal"))
    assert "Welding station" not in tools()


def test_regular_class_inventory_refreshes_after_fifteen_minutes(env, monkeypatch, class_feed_clock):
    ledger, store, src, _, _, _ = env
    src.data["tool_checkouts"] = [checkout(500+i, k, now()) for i, k in enumerate((311, 321, 331))]
    w = worker(env)
    name = "Electronics 102"
    listing = dict(eventbrite_id="a", name=name, starts_at=(now()+timedelta(days=3)).isoformat(),
                   source="Eventbrite", status="live", tickets_remaining=2)
    calls = []
    def public(params):
        calls.append(params)
        class_feed_clock.return_value += 3  # Time spent fetching the calendar counts toward its age.
        return [listing]
    monkeypatch.setattr(c, "public_events", public)
    s.request(ledger, MEMBER, "U1", "manual")
    one(w, "suggestion_generate")
    saved = store.get(s.COLLECTION, MEMBER)
    assert name in saved["paragraph"]
    listing["tickets_remaining"] = 1
    class_feed_clock.return_value = 15 * 60 - 1
    s.queue(store, "suggestion_generate", MEMBER, "within-cache")
    one(w, "suggestion_generate")
    assert store.get(s.COLLECTION, MEMBER)["revision"] == saved["revision"]
    assert len(calls) == 1

    class_feed_clock.return_value = 15 * 60
    s.queue(store, "suggestion_generate", MEMBER, "expired-cache")
    one(w, "suggestion_generate")
    updated = store.get(s.COLLECTION, MEMBER)
    assert updated["revision"] == 2 and name not in updated["paragraph"]
    assert len(calls) == 2
    assert store.count(s.COLLECTION) == 1


def test_request_without_checkouts_is_idempotent_and_updates_one_dm(env, monkeypatch):
    ledger, store, src, _, _, slack = env
    monkeypatch.setattr(c, "feed", lambda *_: [])
    w = worker(env)
    s.request(ledger, MEMBER, "U1", "a")
    s.request(ledger, MEMBER, "U1", "a")
    one(w, "suggestion_generate")
    one(w, "suggestion_delivery")
    saved = store.get(s.COLLECTION, MEMBER)
    assert saved["dm"]["ts"] == "123.456" and saved["dm"]["channel"] == "DU1"
    assert saved["checkout_ids"] == [] and slack.chat_postMessage.call_count == 1
    src.data["members"][0]["firstname"] = "Robin"
    s.request(ledger, MEMBER, "U1", "b")
    one(w, "suggestion_generate")
    one(w, "suggestion_delivery")
    assert slack.chat_update.call_args.kwargs["ts"] == "123.456" and slack.chat_postMessage.call_count == 1
    src.data["members"][0]["firstname"] = "Sage"
    s.request(ledger, MEMBER, "U1", "c")
    one(w, "suggestion_generate")
    s.request(ledger, MEMBER, "U1", "d", stop=True)
    with pytest.raises(Denied):
        one(w, "suggestion_delivery")
    assert store.get(s.COLLECTION, MEMBER)["dm"]["ts"] == "123.456"
    assert slack.chat_update.call_count == 1 and slack.chat_postMessage.call_count == 1


def test_prompt_file_supports_25_and_model_cannot_copy_private_text(env):
    ledger, store, _, composer, api, _ = env
    template = library_template("checkout_suggestion", "nonparticipant")
    private = dict(first_name="Jo", join_date="2022-05-13", continuous_membership_months=7)
    assert variables_for(private, "checkout_suggestion", "member")["join_date"] == "2022-05-13"
    assert not private.keys() & variables_for(private, "rank_up", "shared")["facts"].keys()
    pairs = template["variations"]
    assert len(pairs) == 16
    for count in (25, 32, 33):
        t = deepcopy(template)
        t["variations"] = [dict(pairs[i % 8], id=f"option_{i}") for i in range(count)]
        if count == 33:
            with pytest.raises(ValueError):
                validate_template(t)
        else:
            validate_template(t)
    reserve = lambda: composer.reserve(store, "checkout_suggestion", "nonparticipant", "member:" + MEMBER, profile="checkout_suggestion")
    selections = [reserve() for _ in range(3)]
    assert len({x["template"]["variations"][0]["id"] for x in selections}) == 3
    opts = [dict(kind="tool", id="1", name="Lathe")]
    profile = member_context(dict(firstname="Jo", startDate="2022-05-13", continuous_paid_membership_months=7))
    api.complete.return_value = json.dumps(["For a woodworking project, you might [[1]].", "You could also [[2]]."])
    text, origin = compose(composer, selections[0], profile, opts, ["woodworking"])
    assert origin["outcome"] == "generated" and text.startswith("Jo, ") and "Lathe" in text
    api.complete.return_value = '["The member shared a private woodturning project.", "Invented opportunity."]'
    text, origin = compose(composer, selections[0], profile, opts, ["woodturning project"])
    assert origin["outcome"] == "fallback" and "project" not in text and "2022" not in text
    broken = deepcopy(selections[0])
    broken["template"] = {"library_error": True}
    assert compose(composer, broken, profile, opts, [])[1]["outcome"] == "fallback"


def test_joined_history_replies_and_opt_out_intervals(env, monkeypatch):
    ledger, store, _, _, _, slack = env
    w, at = worker(env), now()
    def message(days, text, **extra):
        return dict(type="message", ts=str((at-timedelta(days=days)).timestamp()), user="U1", text=text) | extra
    root = message(33, "Old root", reply_count=1, latest_reply=str((at-timedelta(days=2)).timestamp()))
    reply = message(2, "I want to learn woodworking with Morgan.", thread_ts=root["ts"])
    excluded = message(6, "woodworking during opt out")
    wrong = message(4, "another person's woodworking", user="U2")
    slack.conversations_list.return_value = {"channels":[{"id":"GJOIN","is_member":True},{"id":"COTHER","is_member":False}]}
    slack.conversations_history.return_value = {"messages":[root, excluded, wrong]}
    slack.conversations_replies.return_value = {"messages":[reply]}
    slack.users_list.return_value = {"members":[{"id":"U9","real_name":"Morgan"}]}
    store.put("ledger_evidence", {"_id":"off", "member_id":MEMBER, "kind":"preferences","at":at-timedelta(days=7), "preferences":{"observation":False}})
    store.put("ledger_evidence", {"_id":"on", "member_id":MEMBER, "kind":"preferences","at":at-timedelta(days=3), "preferences":{"observation":True}})
    s.schedule(ledger, at)
    for _ in range(3): one(w, "suggestion_history")
    refs = store.select("ledger_context", {"kind":"suggestion_ref"})
    assert len(refs) == 2 and all("text" not in r and r["ts"] != excluded["ts"] for r in refs)
    assert len(store.select("ledger_outbox", {"kind":"suggestion_recheck"})) == 1
    assert h.excerpts(w, MEMBER, at, {"woodworking"}) == ["I want to learn woodworking with [identity removed]."]
    slack.conversations_info.return_value = {"channel":{"is_im":True,"is_member":True}}
    assert h.excerpts(w, MEMBER, at, {"woodworking"}) == []
    monkeypatch.setenv("LEDGER_OBSERVATION","false")
    assert h.excerpts(w, MEMBER, at, {"woodworking"}) == []


def test_ambiguous_slack_post_recovered_by_receipt_without_duplicate(env, monkeypatch):
    ledger, store, _, _, _, slack = env
    monkeypatch.setattr(c, "feed", lambda *_: [])
    w = worker(env)
    s.request(ledger, MEMBER, "U1", "ask")
    one(w, "suggestion_generate")
    job = store.claim("ledger_outbox", kinds=["suggestion_delivery"])
    slack.chat_postMessage.side_effect = TimeoutError("delivery uncertain")
    with pytest.raises(TimeoutError):
        w.outbox(job)
    args = slack.chat_postMessage.call_args.kwargs
    slack.conversations_history.return_value = {"messages": [
        dict(user="UBOT", client_msg_id=args["client_msg_id"], ts="84.00001", text=args["text"])]}
    w.outbox(job)
    assert slack.chat_postMessage.call_count == 1
    assert store.get(s.COLLECTION, MEMBER)["dm"]["ts"] == "84.00001"
    assert not store.get(s.COLLECTION, MEMBER).get("delivery_lock")


def test_turning_observation_off_expires_existing_slack_derived_text(env, monkeypatch):
    ledger, store, _, _, _, _ = env
    w = worker(env)
    monkeypatch.setattr(c, "feed", lambda *_: [])
    store.put(s.COLLECTION, {"_id":MEMBER, "paragraph":"Old paragraph.", "used_slack":True,
                             "expiration":now()+timedelta(days=1), "dm":{"enabled":False, "ts":"4.50"}})
    ledger.preferences(MEMBER, False, False)
    row = store.get(s.COLLECTION, MEMBER)
    assert row["expiration"] <= now() and row["paragraph"] is None
    one(w, "suggestion_generate")
    updated = store.get(s.COLLECTION, MEMBER)
    assert updated["paragraph"] and not updated["used_slack"] and updated["dm"]["ts"] == "4.50"


@pytest.mark.mongo_integration
@pytest.mark.skipif(not os.environ.get("LEDGER_TEST_MONGO_URI"), reason="Requires a disposable MongoDB replica set")
def test_real_sources_and_transactional_owner_with_parallel_requests(env, monkeypatch):
    from ledger.domain import Ledger
    from ledger.messages import Composer
    from ledger.sources import Sources
    from ledger.storage import connect
    from ledger.worker import Worker
    _, _, fixture, _, api, slack = env
    db_name = "ledger_test_" + uuid4().hex
    store = connect(os.environ["LEDGER_TEST_MONGO_URI"], db_name)
    client = store.db.client
    source_db = client[db_name + "_source"]
    try:
        store.ready()
        store.indexes()
        for name, rows in fixture.data.items():
            if rows:
                source_db[name].insert_many(deepcopy(rows))
        source_db.tool_checkouts.insert_many([checkout(901, 311, now()-timedelta(hours=1)),
                                              checkout(902, 312, now()-timedelta(days=4)),
                                              checkout(903, 313, now()-timedelta(days=4))])
        source_db.checkout_approvers.insert_one({"member_id": oid(1), "tool_ids": [str(oid(311))]})
        source_db.tool_checkout_requests.insert_many([{"member_id": oid(i+2), "tool_id": oid(tool), "status": "open"}
                                                     for i, tool in enumerate([312, 313, 313])])
        source_db.checkout_approver_requests.insert_one({"member_id": oid(1), "tool_id": oid(313), "status": "open"})
        ledger = Ledger(store, Sources(source_db))
        ledger.seed()
        w = Worker(ledger, Composer(store, api), slack, bot_id="UBOT")
        monkeypatch.setenv("LEDGER_OBSERVATION", "false")
        monkeypatch.setattr(c, "feed", lambda *_: [])
        s.schedule(ledger, now())
        state = store.get("ledger_catalog", "suggestion-scan")
        lost = store.get("ledger_outbox", state["job"])
        lost.update(status="cancelled", attempts=10)
        store.put("ledger_outbox", lost)
        s.schedule(ledger, now())
        assert w.step("ledger_outbox", kinds=s.KINDS, prioritize=True)
        assert not store.get("ledger_catalog", "suggestion-scan")["running"]
        one(w, "suggestion_generate")
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: s.request(ledger, MEMBER, "U1", "retry"), range(6)))
        one(w, "suggestion_generate")
        one(w, "suggestion_delivery")
        assert store.count(s.COLLECTION, {}) == 1
        doc = store.get(s.COLLECTION, MEMBER)
        assert doc["checkout_ids"] == [str(oid(901))] and doc["dm"]["ts"] == "123.456"
        assert doc["revision"] == 1 and slack.chat_postMessage.call_count == 1
        assert doc["recommendations"][0] == {"kind": "approver", "id": str(oid(312)), "name": "Tool1-2"}
        assert "checkout approver for Tool1-2" in doc["paragraph"]
        assert "expireAfterSeconds" not in store.db[s.COLLECTION].index_information()["expiration_1"]

        future_date = datetime.combine(now().date() + timedelta(days=45), datetime.min.time(), UTC)
        source_db.volunteer_events.insert_one({"title": "Shop cleanup", "event_date": future_date, "status": "open"})
        newcomer = str(oid(2))
        s.request(ledger, newcomer, "U2", "first")
        one(w, "suggestion_generate")
        text = store.get(s.COLLECTION, newcomer)["paragraph"]
        assert f"Shop cleanup on {future_date:%B} {future_date.day}, {future_date.year}" in text

        unseeded = str(oid(3))
        assert store.get(s.COLLECTION, unseeded) is None
        run = s.backfill(ledger, "all-members")
        assert run == {"run_id": "all-members", "queued": len(fixture.data["members"])}
        assert s.backfill(ledger, "overlap")["queued"] == run["queued"]
        assert store.count("ledger_outbox", {"payload.run_id": "overlap", "status": "merged"}) == run["queued"]
        first_slot = now() + timedelta(minutes=5)
        for i in range(run["queued"]):
            monkeypatch.setattr(s, "now", lambda: first_slot + timedelta(minutes=5 * i))
            one(w, "suggestion_generate")
        assert s.backfill(ledger, "all-members") == run
        assert not store.claim("ledger_outbox", kinds=["suggestion_generate"])
        assert store.count("ledger_outbox", {"payload.run_id": "all-members", "status": "done"}) == run["queued"]
        assert store.count("ledger_outbox", {"payload.run_id": "overlap", "status": "done",
                                            "backfill_applied": True}) == run["queued"]
        forced = store.get(s.COLLECTION, MEMBER)
        assert forced["revision"] == 2 and forced["checkout_ids"] == [str(oid(i)) for i in (901, 902, 903)]
        first = store.get(s.COLLECTION, unseeded)
        assert first["revision"] == 1 and first["paragraph"] and "dm" not in first
    finally:
        client.drop_database(source_db.name)
        client.drop_database(db_name)
        client.close()
