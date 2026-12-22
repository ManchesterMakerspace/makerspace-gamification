from datetime import datetime, timedelta, timezone
import json

import pytest

from conftest import oid
from ledger import suggestion_candidates as c, suggestions as s
from ledger.storage import now
from ledger.suggestion_text import compose, sentences
from test_suggestions import MEMBER, checkout, one
from test_worker import worker


def listing(name, start, tickets):
    return {"name": name, "eventbrite_id": name, "starts_at": start.isoformat(), "source": "Eventbrite",
            "status": "live", "tickets_remaining": tickets}


def event(number, title, day, **fields):
    return {"_id": oid(number), "title": title, "event_date": datetime.combine(day, datetime.min.time(), timezone.utc),
            "status": "open", **fields}


def test_invite_for_highest_demand_within_the_members_approval_scope(env):
    _, _, src, *_ = env
    at = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
    person = src.data["members"][0]
    person.update(role="resource_manager", resource_manager_shop_ids=[str(oid(203))])
    src.data["checkout_approvers"] = [dict(_id=oid(810), member_id=oid(1), shop_ids=[str(oid(205))],
                                            tool_ids=[str(oid(t)) for t in (311, 321, 331, 351)])]
    rows = [checkout(500+i, t, at) for i, t in enumerate((311, 312, 313, 322, 332, 342, 352))]
    rows.extend([checkout(520, 314, at, superseded_by_id=oid(500)), checkout(521, 323, at, expires_on=at-timedelta(days=1)),
                 checkout(522, 324, at, revoked_at=at)])
    demand = {312: 2, 322: 3, 313: 4, 332: 5, 342: 6, 352: 7, 311: 8, 314: 9, 323: 9, 324: 9, 353: 9}
    requests = [dict(_id=oid(10000 + t*10 + i), status="open", tool_id=oid(t), member_id=oid(2+i))
                for t, count in demand.items() for i in range(count)]
    requests.extend(dict(_id=oid(900+i), status="approved", tool_id=oid(312)) for i in range(5))
    src.data["tool_groups"] = [dict(_id=oid(880), included_tool_ids=[str(oid(312))])]
    requests.extend(dict(_id=oid(910+i), status="open", tool_group_id=oid(880)) for i in range(5))
    src.data["tool_checkout_requests"] = requests
    src.data["checkout_approver_requests"] = [dict(_id=oid(820), member_id=oid(1), tool_id=oid(313), status="open")]

    def invites():
        options, _ = c.choices(src, MEMBER, rows, [], [], at)
        return [o for o in options if o["kind"] == "approver"]

    assert invites() == [{"kind": "approver", "id": str(oid(322)), "name": "Tool2-2"}]
    assert all("checkout approver for Tool2-2" in text for text in sentences(invites())[0])
    next(r for r in requests if r.get("tool_id") == oid(322))["status"] = "approved"
    assert invites()[0]["id"] == str(oid(312))  # two pending requests each
    src.data["checkout_approver_requests"][0]["status"] = "declined"
    assert invites()[0]["id"] == str(oid(313))
    for role in ("admin", "board_member"):
        person["role"] = role
        assert invites() == []
    person["role"] = "member"
    assert invites()[0]["id"] == str(oid(332))  # a stale RM tag alone conveys no authority
    src.data["tool_checkout_requests"] = []
    assert invites() == []


def test_nightly_facilities_suggestion_rechecks_attendance_tickets_and_the_next_event(env, monkeypatch, class_feed_clock):
    ledger, store, src, _, api, _ = env
    w = worker(env)
    at = now()
    today = at.astimezone(c.EASTERN).date()
    monkeypatch.setenv("LEDGER_OBSERVATION", "false")
    monkeypatch.setenv("LEDGER_FACILITIES_SHOP_ID", str(oid(201)))  # this shop was renamed
    src.data["tool_checkouts"] = [checkout(500, 311, at-timedelta(hours=1)),
                                  checkout(501, 321, at, expires_on=at-timedelta(days=2))]
    start = at + timedelta(days=45)
    intro = listing("Introductory Sewing", start, 3)
    listings = [listing("Wood 101", at+timedelta(days=3), 4), listing("Intro to Metal", at+timedelta(days=4), 2),
                listing("Wood 201", at+timedelta(days=3), 8), listing("Laser 101", at+timedelta(days=4), 0),
                listing("Intro to Glass", at+timedelta(days=5), None), intro]
    listings[2]["summary"] = "Intro to a new technique"
    src.data["eventbrite_attendees"] = [dict(_id=oid(600+i), member_id=oid(1), organization_id="org", event_id=str(i))
                                        for i in range(2)]
    src.data["eventbrite_events"] = [dict(_id=oid(610+i), organization_id="org", eventbrite_id=str(i),
                                          name=name, starts_at=when)
                                     for i, (name, when) in enumerate([("Wood 101", at-timedelta(days=3)),
                                                                        ("Intro to Metal", at+timedelta(days=2))])]
    next_event = today + timedelta(days=38)
    src.data["volunteer_events"] = [
        event(700, "Setup today", today), event(701, "Registered already", today+timedelta(days=1), attendee_ids=[oid(1)]),
        event(702, "Trained helpers", today+timedelta(days=2), prerequisite_tool_ids=[str(oid(322))]),
        event(703, "Cancelled cleanup", today+timedelta(days=3), status="closed"),
        event(704, "Donation sorting", next_event),
        event(705, "Orientation cleanup", next_event+timedelta(days=1), shop_id=oid(201))]
    queries = []
    def public(params):
        queries.append(params)
        return listings
    monkeypatch.setattr(c, "public_events", public)
    s.schedule(ledger, at)
    one(w, "suggestion_scan")
    one(w, "suggestion_generate")
    def saved():
        return store.get(s.COLLECTION, MEMBER)
    def refresh(key):
        class_feed_clock.return_value += 15 * 60
        monkeypatch.setattr(s, "now", lambda: at + timedelta(seconds=class_feed_clock.return_value))
        s.queue(store, "suggestion_generate", MEMBER, key)
        one(w, "suggestion_generate")
        return saved()
    assert saved()["generation"]["outcome"] == "fallback"
    assert "Introductory Sewing" in saved()["paragraph"] and "selling out fast" not in saved()["paragraph"]
    assert "Donation sorting" not in saved()["paragraph"]
    assert {q["name"] for q in queries} == {"101", "intro"}
    assert all(q["max_days"] > 45 and q["min_tickets_remaining"] == 2 for q in queries)

    # Python inserts the scarcity notice even with model-authored invitations.
    def choose(messages, *args, **kwargs):
        slots = json.loads(messages[1]["content"].splitlines()[-1])["actions"]
        return json.dumps([f"You could {key}." for key in slots])
    api.complete.side_effect = choose
    intro["tickets_remaining"] = 2
    scarce = refresh("two")
    assert scarce["generation"]["outcome"] == "generated"
    assert "Introductory Sewing" in scarce["paragraph"] and "selling out fast" in scarce["paragraph"]
    intro["tickets_remaining"] = 1
    api.complete.side_effect = None
    fallback = refresh("one")
    assert fallback["revision"] == scarce["revision"] + 1
    assert fallback["generation"]["outcome"] == "fallback" and "Introductory Sewing" not in fallback["paragraph"]
    assert f"Donation sorting on {next_event:%B} {next_event.day}, {next_event.year}" in fallback["paragraph"]
    assert "volunteer" in fallback["paragraph"].lower() and "selling out fast" not in fallback["paragraph"]
    assert not store.select("ledger_outbox", {"kind": "suggestion_delivery"})


@pytest.mark.parametrize(("held_tool", "introductory"), [(None, True), (311, True), (321, False), (999, False)])
def test_current_checkout_scope_uses_the_shop_even_when_a_tool_is_out_of_service(env, monkeypatch, held_tool, introductory):
    _, _, src, *_ = env
    monkeypatch.delenv("LEDGER_FACILITIES_SHOP_ID", raising=False)
    src.data["shops"][0]["name"] = " Facilities "
    src.data["tools"][4]["out_of_service"] = True
    at = now()
    seen = []
    rows = [] if held_tool is None else [checkout(500, held_tool, at)]
    c.choices(src, MEMBER, rows, [], lambda intro: seen.append(intro) or [], at)
    assert seen == [introductory]


@pytest.mark.parametrize("introductory", [False, True])
def test_generation_rechecks_the_48_hour_cutoff_with_cached_inventory(env, monkeypatch, introductory, class_feed_clock):
    ledger, store, src, *_ = env
    w = worker(env)
    at = now()
    starts = at + timedelta(hours=48)
    listings = [listing("Intro to Wood 101", starts, 2), listing("Wood 201", starts + timedelta(days=1), 6),
                listing("Wood 1010", starts + timedelta(days=2), 4) | {"summary": "Woodworking class"}]
    if not introductory:
        src.data["tool_checkouts"] = [checkout(500+i, k, at) for i, k in enumerate((321, 331, 341))]
    monkeypatch.setattr(s, "now", lambda: at)
    calls = []
    def public(params):
        calls.append(params)
        return listings
    monkeypatch.setattr(c, "public_events", public)
    s.request(ledger, MEMBER, "U1", "eligible")
    one(w, "suggestion_generate")
    saved = store.get(s.COLLECTION, MEMBER)
    assert "Intro to Wood 101" in saved["paragraph"]
    selected = next(o for o in saved["recommendations"] if o["kind"] == "class")
    assert selected["starts_at"] == starts.isoformat()
    assert saved["expiration"] == starts - timedelta(hours=8)
    if introductory:
        assert all("selling out fast" in sentence for sentence in sentences(saved["recommendations"])[0])
    else:
        assert calls[0]["max_days"] == 31

    at += timedelta(seconds=1)
    class_feed_clock.return_value += 1
    s.request(ledger, MEMBER, "U1", "inside-cutoff")
    one(w, "suggestion_generate")
    refreshed = store.get(s.COLLECTION, MEMBER)
    assert refreshed["revision"] == saved["revision"] + 1
    assert "Intro to Wood 101" not in refreshed["paragraph"]
    assert "Wood 1010" not in refreshed["paragraph"]
    assert ("Wood 201" in refreshed["paragraph"]) == (not introductory)
    assert len(calls) == (2 if introductory else 1)


def test_class_expiration_respects_default_other_deadlines_and_daylight_saving():
    at = datetime(2026, 3, 5, 15, tzinfo=timezone.utc)
    default = at + timedelta(days=7)
    # Spring forward in Manchester. Eight elapsed hours crosses the offset change.
    course = {"kind": "class", "date": "2026-03-08", "starts_at": "2026-03-08T09:30:00-04:00"}
    cutoff = datetime(2026, 3, 8, 5, 30, tzinfo=timezone.utc)
    assert c.expiration([course], at) == cutoff
    event = {"kind": "volunteer", "date": "2026-03-08"}
    assert c.expiration([course, event], at) == cutoff - timedelta(minutes=30)
    for delta in (timedelta(), timedelta(hours=1), timedelta(days=1)):
        later = default + delta
        assert c.expiration([dict(course, date=later.date().isoformat(), starts_at=later.isoformat())], at) == default


def test_recheck_shortens_existing_class_expiration_without_regenerating(env, monkeypatch):
    ledger, store, _, _, api, _ = env
    w = worker(env)
    at = now()
    start = at + timedelta(days=4)
    monkeypatch.setattr(c, "public_events", lambda params: [listing("Sewing 101", start, 5)])
    s.request(ledger, MEMBER, "U1", "first")
    one(w, "suggestion_generate")
    original = store.get(s.COLLECTION, MEMBER)
    store.put(s.COLLECTION, dict(original, expiration=start))
    s.request(ledger, MEMBER, "U1", "check")
    one(w, "suggestion_generate")
    checked = store.get(s.COLLECTION, MEMBER)
    assert checked["expiration"] == start - timedelta(hours=8)
    assert checked["revision"] == original["revision"] and api.complete.call_count == 1
    # A recheck a day later does not move the original seven-day boundary.
    later = at + timedelta(days=7, hours=1)
    row = {"generated_at": at, "expiration": at + timedelta(days=7)}
    options = [{"kind": "class", "starts_at": later.isoformat()}]
    assert s.paragraph_expiration(row, options, at + timedelta(days=1), False) == row["expiration"]


@pytest.mark.parametrize("working_title", ["101", "intro"])
def test_an_available_class_survives_a_partial_calendar_outage(monkeypatch, working_title):
    at = now()
    def public(params):
        if params["name"] != working_title:
            raise ValueError("Class feed unavailable")
        return [listing("Laser 101" if working_title == "101" else "Introducing the Laser Cutter", at + timedelta(days=2), 2)]
    monkeypatch.setattr(c, "public_events", public)
    assert len(c.feed(at, introductory=True)) == 1


def test_fallback_fits_four_opportunities_with_maximum_length_names(env):
    _, store, _, composer, *_ = env
    options = [dict(kind=k, name=k.ljust(85, "x"), date="2027-09-30", followup=True)
               for k in ("approver", "tool", "class", "volunteer")]
    selection = composer.reserve(store, "checkout_suggestion", "member", "long-names", profile="checkout_suggestion")
    text, info = compose(composer, selection, {"first_name": "A"*40}, options, [])
    assert info["outcome"] == "fallback" and len(text) <= 500
    assert all(o["name"] in text for o in options)
