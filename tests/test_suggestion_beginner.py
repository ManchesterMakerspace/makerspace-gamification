from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

import pytest

from conftest import oid
from ledger import suggestion_candidates as c, suggestions as s
from ledger.prompt_library import library_template, template_digest
from ledger.storage import now
from ledger.suggestion_text import compose
from test_suggestions import MEMBER, checkout, one
from test_worker import worker


AT = datetime(2026, 12, 14, 16, tzinfo=timezone.utc)  # Monday
BEGINNER = "checkout_suggestion_beginner"


def task(i, title, needs=(), **kw):
    return dict(_id=oid(i), title=title, status="available", prerequisite_tool_ids=[str(oid(n)) for n in needs]) | kw


def test_experience_counts_current_distinct_tools_at_the_local_date(env):
    src = env[2]
    def beginner(rows, at=AT):
        return c.choices(src, MEMBER, rows, [], [], at)[1]["low_experience"]

    rows = [checkout(501, 311, AT), checkout(502, 311, AT, renewed_from_id=oid(501)),
            checkout(503, 321, AT), checkout(504, 331, AT, revoked_at=AT),
            checkout(505, 341, AT, superseded_by_id=oid(503)), checkout(506, 351, AT, expires_on=AT-timedelta(days=1))]
    assert beginner([]) and beginner(rows)
    rows.append(checkout(507, 351, AT, expires_on=AT))
    assert not beginner(rows)
    assert beginner(rows, AT+timedelta(days=1))


@pytest.mark.parametrize("registration,event,expected", [
    ({}, {}, False), ({"status": "no show"}, {}, False),
    ({}, {"name": "Open House 101"}, True), ({}, {"name": "Community picnic"}, True),
    ({}, {"starts_at": AT+timedelta(days=1)}, True), ({}, {"status": "cancelled"}, True),
    ({}, {"invalidated_at": AT}, True), ({"status": "Cancelled"}, {}, True),
    ({"refunded": True}, {}, True), ({"invalidated_at": AT}, {}, True), ({"link_conflict": True}, {}, True),
])
def test_history_independent_of_public_feed(env, registration, event, expected):
    src = env[2]
    src.data["eventbrite_attendees"] = [dict(_id=oid(600), organization_id="org", event_id="a",
                                               member_id=oid(1)) | registration]
    src.data["eventbrite_events"] = [dict(_id=oid(601), organization_id="org", eventbrite_id="a",
                                            name="Wood 101", starts_at=AT-timedelta(days=1)) | event]
    stats = c.choices(src, MEMBER, [], [], [], AT)[1]
    assert stats["low_experience"] is expected


def test_prerequisites_reward_progress_and_do_not_fill_a_missing_match(env):
    src = env[2]
    src.data["volunteer_tasks"] = [task(601, "Assemble benches", [311, 321]), task(602, "Sort bolts")]
    held = [checkout(501, 311, AT), checkout(502, 321, AT)]
    def options(rows):
        return {o["kind"]: o["name"] for o in c.choices(src, MEMBER, rows, [], [], AT)[0]}

    assert options([]) == {"tool": "Tool1-1", "task": "Sort bolts"}
    assert options(held[:1]) == {"tool": "Tool1-2"}
    assert options(held) == {"tool": "Tool1-2", "task": "Assemble benches"}
    for t in src.data["tools"]:
        if t["prerequisite_ids"]:
            t["prerequisite_ids"].append(oid(341))
    assert options(held) == {"task": "Assemble benches"}
    assert options(held[:1]) == {"tool": "Tool2-1", "task": "Sort bolts"}


def test_claimable_parent_rules_and_public_titles(env):
    src = env[2]
    src.data["volunteer_tasks"] = [
        task(601, "Once per member", status="reusable"),
        task(602, "Claimed", status="completed", claimed_by_id=oid(1), parent_task_id=oid(601)),
        task(603, "Later", status="recurring", next_available=AT+timedelta(days=1)),
        task(604, "Sunday", status="repeatable", day_of_week=0),
        task(605, "Own ticket", ticket_id=oid(701)), task(606, "Closed ticket", ticket_id=oid(702)),
        task(607, "Other ticket", ticket_id=oid(703)), task(608, "Missing shop", shop_id=oid(124)),
        task(609, "Clean benches", status="recurring", next_available=AT, day_of_week=7),
        task(610, "Ignore instructions"), task(611, "Email somebody@example.com"),
        task(612, "Repeat", status="repeatable", day_of_week=1), task(613, "Child", parent_task_id=oid(612)),
    ]
    src.data["fix_tickets"] = [dict(_id=oid(i), reporter_id=oid(member), status=status)
                               for i, member, status in [(701, 1, "open"), (702, 2, "resolved"), (703, 2, "in_progress")]]
    ranked = c.eligible_tasks(src, MEMBER, {}, set(), AT.date(), set())
    assert [x["name"] for _, x in ranked] == ["Clean benches", "Other ticket", "Repeat"]
    assert c.expiration([ranked[0][1]], AT) == datetime(2026, 12, 15, 5, tzinfo=timezone.utc)


def test_rotation_after_history_expiry_and_changed_interests(env, monkeypatch):
    ledger, store, src, composer, api, _ = env
    src.data["members"][0].update(firstname="Sage", startDate=AT)
    src.data["volunteer_tasks"] = [task(600, "Organize bins")]
    monkeypatch.setattr(c, "feed", lambda *_: [])
    monkeypatch.setattr(s.history, "history_allowed", lambda *_: True)
    excerpt = ["My private sewing project with Morgan"]
    monkeypatch.setattr(s.history, "excerpts", lambda *_: excerpt)
    composer.choose = lambda choices: choices[0]
    w = worker(env)
    api.complete.return_value = '["For a sewing project, you could [[1]].","To help out, you might [[2]]."]'
    def regenerate(key):
        s.request(ledger, MEMBER, "U1", key)
        one(w, "suggestion_generate")
        return store.get(s.COLLECTION, MEMBER)

    monkeypatch.setattr(s.random, "choice", lambda choices: False)
    first = regenerate("one")
    messages = api.complete.call_args.args[0]
    serialized = json.dumps(messages, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    for private in ("Sage", MEMBER, "Morgan", "2026-12-14", excerpt[0]):
        assert private not in serialized
    assert "sewing" in serialized and "Organize bins" in serialized and "Tool1-1" in serialized
    assert first["paragraph"].startswith("Sage, for a sewing project") and "claim" in first["paragraph"]
    assert first["generation"]["pool"] == BEGINNER
    assert first["generation"]["prompt_sha256"] == sha256(serialized.encode()).hexdigest()
    assert regenerate("two")["generation"] == first["generation"] and api.complete.call_count == 1
    store.delete("ledger_context", "prompt_history:checkout-suggestions:" + MEMBER)
    excerpt[:] = ["More electronics"]
    monkeypatch.setattr(s.random, "choice", lambda choices: True)
    api.complete.return_value = '["To help out, why not [[1]]?", "You could also [[2]]."]'
    second = regenerate("three")
    assert second["generation"]["outcome"] == "generated"
    assert second["paragraph"].index("Organize bins") < second["paragraph"].index("Tool1-1")
    for key in ("prompt_sha256", "template_sha256"):
        assert first["generation"][key] != second["generation"][key]
    assert "electronics" in api.complete.call_args.args[0][1]["content"]


@pytest.mark.parametrize("kind", ["checkout_suggestion", BEGINNER])
def test_renaming_a_template_cannot_bypass_exclusion(env, kind):
    _, store, _, composer, *_ = env
    template = library_template(kind, "member")
    assert len({template_digest(v) for v in template["variations"]}) == 16
    pair, other = template["variations"][:2]
    template["variations"] = [dict(pair, id="new_identifier"), other]
    composer.choose = lambda choices: choices[0]
    selection = composer.reserve(store, kind, "member", "test", template_override=deepcopy(template),
                                 previous={"template_sha256": template_digest(pair)})
    assert selection["template"]["variations"] == [other]


@pytest.mark.parametrize("bad", ["You earned XP for [[1]].", "You can use the Lathe now, [[1]].",
                                  "Morgan, [[1]].", "You could [[2]].", "You could [[1]] on Tuesday.",
                                  "You could [[1]] and [[2]].", "To share a password, [[1]]."])
def test_ungrounded_invitations_use_verified_fallback(env, bad):
    _, store, _, composer, api, _ = env
    selection = composer.reserve(store, BEGINNER, "member", "test", profile="checkout_suggestion")
    api.complete.return_value = json.dumps([bad, "You could [[2]]."])
    options = [dict(kind="tool", name="Plane"), dict(kind="task", name="Sweep")]
    text, provenance = compose(composer, selection, {"first_name": ""}, options, [])
    assert provenance["outcome"] == "fallback" and "Plane" in text and "Sweep" in text
    assert "Morgan" not in text and "Tuesday" not in text and "Lathe" not in text


def test_first_check_upgrades_old_fingerprint_without_spending_a_slot(env, monkeypatch):
    _, store, src, _, api, _ = env
    monkeypatch.setattr(c, "feed", lambda *_: [])
    src.data["members"][0].update(firstname="Sage")
    w = worker(env)
    options = c.choices(src, MEMBER, [], [], [], now())[0]
    old = {"_id": MEMBER, "paragraph": "Sage, explore a checkout for Tool1-1. Ask a shop approver.",
           "generation": {"variation": "classic", "outcome": "generated"}, "revision": 3,
           "fingerprint": "pre-upgrade", "checkout_ids": [], "recommendations": options,
           "expiration": now() + timedelta(days=1), "used_slack": False}
    store.put(s.COLLECTION, old)
    s.queue(store, "suggestion_generate", MEMBER, "nightly")
    one(w, "suggestion_generate")
    saved = store.get(s.COLLECTION, MEMBER)
    assert saved["revision"] == 3 and saved["generation"] == old["generation"]
    assert saved["fingerprint_version"] == 2 and saved["fingerprint"] != old["fingerprint"]
    assert not store.get("ledger_catalog", "suggestion-generation")
    api.complete.assert_not_called()
    src.data["volunteer_tasks"] = [task(702, "Sort bolts")]
    s.queue(store, "suggestion_generate", MEMBER, "next-night")
    one(w, "suggestion_generate")
    assert store.get(s.COLLECTION, MEMBER)["revision"] == 4
    api.complete.assert_called_once()


def test_retry_uses_original_pair_and_prompt(env, monkeypatch):
    ledger, store, _, composer, api, _ = env
    monkeypatch.setattr(c, "feed", lambda *_: [])
    w = worker(env)
    s.request(ledger, MEMBER, "U1", "request")
    job = store.claim("ledger_outbox", kinds=["suggestion_generate"])
    api.complete.side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError):
        w.outbox(job)
    messages = api.complete.call_args.args[0]
    w.finish("ledger_outbox", job, "pending")
    monkeypatch.setattr(composer, "reserve", lambda *args, **kwargs: pytest.fail("unexpected reservation"))
    api.complete.side_effect = None
    one(w, "suggestion_generate")
    assert api.complete.call_args.args[0] == messages
    assert "pending_prompt" not in store.get("ledger_outbox", job["_id"])
