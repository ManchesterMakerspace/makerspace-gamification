"""Frozen local calendar, real queue leases, synthetic source and Slack."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import patch

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from conftest import oid
from ledger import (admin_access, introductions as intro, invitation_candidates as candidates,
                    invitation_history as history, invitation_notices as notices,
                    scheduled_invitations as scheduled, storage)
from ledger.cli import main, outbox_filters
from ledger.slack_app import SlackUI
from ledger.slack_client import SlackCallDebugClient
from ledger.worker import Worker
from test_slack import form


def mid(n=1):
    return str(oid(n))


@pytest.fixture
def rig(env, monkeypatch):
    ledger, store, source, composer, api, slack = env
    monkeypatch.setenv("LEDGER_SCHEDULED_INVITATIONS_ENABLED", "true")
    monkeypatch.setenv("LEDGER_INVITATION_NOTICE_CHANNEL_IDS", "COTHER")
    monkeypatch.setenv("LEDGER_AUTO_INTRODUCTIONS_ENABLED", "false")
    monkeypatch.setenv("LEDGER_SUGGESTIONS_ENABLED", "false")
    clock = [datetime(2026, 12, 12, 15, 19, tzinfo=timezone.utc)]
    for mod in (intro, storage):
        monkeypatch.setattr(mod, "now", lambda: clock[0])
    monkeypatch.setattr("ledger.domain.now", lambda: clock[0])
    monkeypatch.setattr("ledger.invitation_audit.now", lambda: clock[0])
    monkeypatch.setattr("ledger.worker.now", lambda: clock[0])
    monkeypatch.setattr("ledger.suggestion_history.now", lambda: clock[0])
    for person in source.data["members"]:
        person["expirationTime"] = int((clock[0] + timedelta(days=60)).timestamp() * 1000)
    slack.chat_postMessage.side_effect = lambda **_: {"ok": True, "ts": str(clock[0].timestamp())}
    slack.conversations_history.return_value = {"messages": []}
    worker = Worker(ledger, composer, slack, bot_id="UBOT")
    worker.clock = clock
    return worker


def credit(w, n=1, days=1, **values):
    rows = w.ledger.sources.data["volunteer_credits"]
    row = {"_id": oid(750 + len(rows)), "member_id": oid(n), "status": "approved", "credit_value": 1,
           "created_at": w.clock[0] - timedelta(days=days), **values}
    rows.append(row)
    return row


def queue(w, *, advance=True):
    scheduled.schedule(w.ledger, w.clock[0])
    assert w.step("ledger_outbox", kinds=["invitation_prepare"])
    if advance:
        w.clock[0] += timedelta(minutes=5)


def send(w):
    assert w.step("ledger_outbox", **outbox_filters("invitations"))


def disclose(w):
    notices.schedule(w.store, w.clock[0])
    assert w.step("ledger_outbox", kinds=["invitation_notice"])
    w.clock[0] += timedelta(seconds=1)


def chat(w, n=1, **fields):
    msg = {"type": "message", "channel_type": "channel", "channel": "COTHER", "user": f"U{n}",
           "text": "This text is never selection evidence", "ts": str(w.clock[0].timestamp()), **fields}
    w.event(msg, "test:" + str(n))
    w.slack.conversations_history.return_value = w.slack.conversations_replies.return_value = {"messages": [msg]}
    return msg


def test_two_slots_take_different_members_and_share_lifetime(rig, monkeypatch):
    w = rig
    for n, months in enumerate((48, 30, 24), 1):
        w.ledger.sources.data["members"][n-1]["continuous_paid_membership_months"] = months
    w.ledger.sources.data["checkout_approvers"] = [{"_id": oid(666), "member_id": oid(1)}]
    credit(w, 1)
    credit(w, 2)
    disclose(w)
    chat(w, 3, thread_ts="100", channel_type="group")
    w.slack.chat_postMessage.reset_mock()
    storage.enqueue(w.store, "ledger_outbox", "slow", "message", {})
    queue(w)
    send(w)
    assert w.store.get("ledger_outbox", "slow")["status"] == "pending"
    w.clock[0] = w.clock[0].replace(hour=23, minute=1)
    queue(w)
    send(w)
    assert [post.kwargs["channel"] for post in w.slack.chat_postMessage.call_args_list] == ["DU1", "DU3"]
    assert "This text" not in str(w.store.data)
    assert not w.store.select("ledger_participants")
    assert not w.store.select("ledger_awards")
    assert not w.store.select("ledger_relationships", {"kind": "sponsor"})
    assert intro.diagnostics(w.store)["scheduled_slots"] == {"sent": 2}
    monkeypatch.setenv("LEDGER_AUTO_INTRODUCTIONS_ENABLED", "true")
    w.store.put("ledger_catalog", {"_id": intro.CONTROL, "phase": "active", "generation": "1"})
    intro.observe(w.ledger, mid())
    assert not w.store.select("ledger_outbox", {"kind": "intro_send"})


@pytest.mark.parametrize("local_day,hour", [(8, 14), (1, 15)])
def test_dst_calendar_and_duplicate_ticks(rig, local_day, hour):
    w = rig
    w.clock[0] = datetime(2026, 3 if local_day == 8 else 11, local_day, hour, 19, tzinfo=timezone.utc)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: scheduled.schedule(w.ledger, w.clock[0]), range(10)))
    slots = w.store.select("ledger_outbox", {"kind": "invitation_slot"})
    assert len(slots) == 1
    assert slots[0]["available_at"] == w.clock[0].replace(minute=24)
    assert slots[0]["_id"].endswith(":1024")
    assert not w.step("ledger_outbox", kinds=["invitation_slot"])


def test_role_history_window_and_preference_filters(rig):
    w = rig
    src = w.ledger.sources.data
    for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11):
        credit(w, n)
    src["members"][1]["role"] = "resource_manager"
    src["members"][2]["expirationTime"] = int(w.clock[0].timestamp() * 1000)
    src["members"][3].pop("role")
    src["members"][4]["merged_at"] = w.clock[0]
    src["members"][5]["status"] = "pending"
    w.ledger.preferences(mid(7), False, False)
    w.ledger.join(mid(8))
    w.ledger.leave(mid(8))
    w.ledger.leave(mid(9))
    assert not w.ledger.participant(mid(9))
    assert [r["member"] for r in candidates.scan(w, w.clock[0])[0]] == [mid()]


def test_volunteer_evidence_task_and_offsets(rig):
    w = rig
    credit(w, 1, 90)
    credit(w, 2, 89, reversed=True)
    credit(w, 3, 1, status="pending")
    credit(w, 4, 1, credit_value=-1)
    reversed_row = credit(w, 5)
    credit(w, 5, 150, status="reversal", reversal_of_id=reversed_row["_id"])
    credit(w, 6, -1)
    for n in (7, 8, 9):
        credit(w, n, task_id=oid(900+n))
        w.ledger.sources.data["volunteer_tasks"].append({"_id": oid(900+n), "status": "completed",
            "claimed_by_id": oid(1 if n == 7 else n), "verified_by_id": None if n == 8 else oid(10)})
    assert [r["member"] for r in candidates.scan(w, w.clock[0])[0]] == [mid(9)]


def test_ties_and_read_only_cli(rig, capsys):
    w = rig
    for n in range(1, 5):
        credit(w, n, 2 if n == 1 else 1)
    w.ledger.sources.data["members"][3]["continuous_paid_membership_months"] = "invalid"
    before = deepcopy(w.store.data)
    with patch.object(w.store, "ready", create=True), patch.object(w.ledger.sources, "ready"), \
         patch("ledger.cli.dependencies", return_value=(w.ledger, w.composer, w.slack)), \
         patch("ledger.cli.now", lambda: w.clock[0]), patch("sys.argv", ["ledger", "invitations-dry-run"]):
        main()
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["eligible"] == 4 and result["exclusions"]["role"] == 2
    assert result["projected_slots"] == {"10:24": True, "18:06": True}
    assert mid() not in output and "U1" not in output
    assert w.store.data == before
    w.slack.chat_postMessage.assert_not_called()
    queue(w)
    send(w)
    assert w.slack.chat_postMessage.call_args.kwargs["channel"] == "DU2"


def test_accepted_history_and_aliases(rig):
    w = rig
    for n in range(1, 10):
        credit(w, n)
    def add(collection, kind, **values):
        w.store.put(collection, {"_id": kind, "kind": kind, **values})
    for n, kind in enumerate(("sponsor", "sponsor_invitation"), 1):
        add(history.REL, kind, recipient=mid(n))
    add("ledger_outbox", "admin_invitation", payload={"member_id": mid(3)})
    add("ledger_evidence", "kudos", recipient=mid(4), invite=True)
    add("ledger_inbox", "slack_event", payload={"channel": "DU5", "user": "U5", "text": "  OPT OUT ", "type": "message"})
    add("ledger_evidence", "consent", member_id=mid(6), opted_in=False)
    add("ledger_outbox", "conversation", payload={"member_id": mid(7), "participating": False})
    add("ledger_outbox", "message", payload={"type": "invitation", "member_id": mid(8)})
    w.store.put("ledger_evidence", {"_id": "thanks", "kind": "kudos", "recipient": mid(9), "invite": False})
    history.reconcile(w.ledger)
    history.reconcile(w.ledger)
    assert [r["member"] for r in candidates.scan(w, w.clock[0])[0]] == [mid(7), mid(9)]
    assert "OPT OUT" not in str(w.store.select(history.REL))
    history.record(w.store, mid(22), "U5")
    history.record(w.store, mid(22), "UNEW")
    assert history.exclusion(w.store, mid(23), "UNEW") == "withdrawn"


@pytest.mark.parametrize("change", ["withdraw", "role", "link", "credit", "sponsor", "admin", "kudos", "pending", "app"])
def test_prepared_candidates_are_only_hints(rig, change, monkeypatch):
    w = rig
    monkeypatch.setattr(candidates, "PAGE", 1)
    item = credit(w, 1)
    credit(w, 2, 2)
    queue(w)
    if change == "role":
        w.ledger.sources.data["members"][0]["role"] = "admin"
    elif change == "link":
        w.ledger.sources.data["slack_users"][0]["slack_id"] = "UDIFF"
    elif change == "withdraw":
        w.ledger.leave(mid())
    elif change == "credit":
        item["reversed"] = True
    elif change == "admin":
        w.ledger.join(mid(10))
        admin_access.invite(w.ledger, mid(10), mid(), "", "", "test")
    elif change == "sponsor":
        w.ledger.join(mid(3))
        w.ledger.sponsor(mid(3), mid())
    elif change == "kudos":
        w.ledger.kudos(mid(3), mid(), "thanks", key="test", invite=True, expected_participation=False)
    elif change == "pending":
        SlackUI(w.ledger, w.composer).queue(mid(3), "/ledger sponsor <@U1>", "pending")
    elif change == "app":
        w.slack.users_info.side_effect = lambda user: {"user": {
            "id": user, "deleted": False, "is_bot": False, "is_app_user": user == "U1"}}
    send(w)
    assert w.slack.chat_postMessage.call_args.kwargs["channel"] == "DU2"


def test_confirmed_channel_notice_and_reference_privacy(rig, monkeypatch):
    w = rig
    chat(w)
    assert not w.store.select("ledger_context", {"kind": "suggestion_ref"})
    disclose(w)
    assert notices.TEXT in w.slack.chat_postMessage.call_args.kwargs["text"]
    notices.schedule(w.store, w.clock[0] + timedelta(hours=3))
    assert not w.step("ledger_outbox", kinds=["invitation_notice"])
    chat(w, 2, channel="CNOTAPPROVED")
    chat(w, 3, bot_id="B1")
    chat(w, 4, channel="D4", channel_type="im")
    chat(w)
    assert len(w.store.select("ledger_context", {"kind": "suggestion_ref"})) == 1
    assert candidates.dry_run(w, w.clock[0])["eligible"] == 1
    w.slack.conversations_history.return_value = {"messages": []}
    assert candidates.dry_run(w, w.clock[0])["eligible"] == 0
    chat(w)
    w.slack.conversations_info.return_value = {"channel": {"is_member": False}}
    assert candidates.dry_run(w, w.clock[0])["eligible"] == 0
    w.slack.conversations_info.return_value = {"channel": {"is_member": True}}
    w.ledger.preferences(mid(), False, False)
    assert candidates.dry_run(w, w.clock[0])["eligible"] == 0
    w.clock[0] += timedelta(seconds=1)
    chat(w)
    w.clock[0] += timedelta(seconds=1)
    w.ledger.preferences(mid(), True, False)
    w.clock[0] += timedelta(days=30)
    assert candidates.dry_run(w, w.clock[0])["eligible"] == 0


def test_unknown_notice_waits_for_authenticated_bot_receipt(rig):
    w = rig
    w.slack.chat_postMessage.side_effect = TimeoutError()
    disclose(w)
    row = w.store.get("ledger_catalog", notices.key("COTHER"))
    assert row["state"] == "unknown"
    notices.schedule(w.store, w.clock[0] + timedelta(hours=3))
    assert not w.step("ledger_outbox", kinds=["invitation_notice"])
    w.slack.chat_postMessage.assert_called_once()
    event = {"type": "message", "channel": "COTHER", "client_msg_id": row["client_msg_id"],
             "ts": str(w.clock[0].timestamp()), "user": "UBOT"}
    w.event(event, "receipt")
    assert w.store.get("ledger_catalog", notices.key("COTHER"))["state"] == "sent"


@pytest.mark.parametrize("case", ["missed", "paused", "empty", "disabled"])
def test_no_catch_up_or_early_claims(rig, case, monkeypatch):
    w = rig
    if case != "empty":
        credit(w)
    queue(w)
    assert not intro.record(w.store, mid())
    if case == "missed":
        w.clock[0] += timedelta(minutes=1)
    elif case == "paused":
        w.store.put("ledger_catalog", {"_id": "control", "paused": True})
    elif case == "disabled":
        monkeypatch.setenv("LEDGER_SCHEDULED_INVITATIONS_ENABLED", "false")
    send(w)
    assert not intro.record(w.store, mid())
    w.slack.chat_postMessage.assert_not_called()


def test_rejection_releases_lifetime_but_unknown_does_not(rig):
    w = rig
    credit(w)
    queue(w)
    w.slack.chat_postMessage.side_effect = SlackApiError("denied", SlackResponse(client=None, http_verb="POST",
        api_url="test", req_args={}, data={"error": "missing_scope"}, headers={}, status_code=200))
    send(w)
    assert not history.exclusion(w.store, mid(), "U1")
    w.clock[0] += timedelta(minutes=1)
    send(w)
    intro.maintain(w, mid())
    assert not history.exclusion(w.store, mid(), "U1")
    w.clock[0] = w.clock[0].replace(hour=23, minute=1)
    queue(w)
    w.slack.chat_postMessage.side_effect = TimeoutError()
    send(w)
    assert history.exclusion(w.store, mid(), "U1")
    assert intro.diagnostics(w.store)["scheduled_slots"] == {"rejected": 1, "unknown": 1}
    question = intro.record(w.store, mid())["messages"]["question"]
    w.slack.conversations_history.return_value = {"messages": [{"user": "UBOT",
        "ts": str(w.clock[0].timestamp()), "client_msg_id": question["client_msg_id"]}]}
    intro.maintain(w, mid())
    assert intro.diagnostics(w.store)["scheduled_slots"]["sent"] == 1
    assert w.slack.chat_postMessage.call_count == 2


def test_rate_limit_wait_rechecks_deadline_before_transport(rig, monkeypatch):
    w = rig
    credit(w)
    queue(w)
    real = SlackCallDebugClient(token="test", retry_handlers=[])
    w.slack.chat_postMessage.side_effect = real.chat_postMessage
    def wait():
        w.clock[0] += timedelta(seconds=60)
    monkeypatch.setattr(real, "_wait_for_rate_limit", wait)
    with patch("slack_sdk.web.client.WebClient.api_call") as api:
        send(w)
    api.assert_not_called()
    assert not history.exclusion(w.store, mid(), "U1")
    assert intro.diagnostics(w.store)["scheduled_slots"] == {"skipped": 1}


def test_definite_rejection_can_retry_same_recipient_in_the_minute(rig):
    w = rig
    credit(w)
    credit(w, 2)
    queue(w)
    w.slack.chat_postMessage.side_effect = [
        SlackApiError("denied", SlackResponse(client=None, http_verb="POST", api_url="test",
            req_args={}, data={"error": "ratelimited"}, headers={"Retry-After": "10"}, status_code=429)),
        {"ok": True, "ts": str(w.clock[0].timestamp() + 10)}]
    send(w)
    assert w.store.select("ledger_outbox", {"kind": "invitation_audit"})[0]["payload"]["outcome"] == "failed"
    w.clock[0] += timedelta(seconds=10)
    send(w)
    calls = [c.kwargs for c in w.slack.chat_postMessage.call_args_list]
    assert [c["channel"] for c in calls] == ["DU1", "DU1"]
    assert calls[0]["client_msg_id"] == calls[1]["client_msg_id"]
    assert len(w.store.select("ledger_outbox", {"kind": "invitation_audit"})) == 1
    assert intro.diagnostics(w.store)["scheduled_slots"] == {"sent": 1}


def test_rate_limit_wait_rechecks_activity_even_inside_the_slot(rig, monkeypatch):
    w = rig
    evidence = credit(w)
    queue(w)
    real = SlackCallDebugClient(token="test", retry_handlers=[])
    w.slack.chat_postMessage.side_effect = real.chat_postMessage
    def wait():
        w.clock[0] += timedelta(seconds=10)
        evidence["reversed"] = True
    monkeypatch.setattr(real, "_wait_for_rate_limit", wait)
    with patch("slack_sdk.web.client.WebClient.api_call") as api:
        send(w)
    api.assert_not_called()
    assert not history.exclusion(w.store, mid(), "U1")


def test_worker_lost_after_claim_never_replaces_or_reposts(rig):
    w = rig
    credit(w)
    credit(w, 2)
    queue(w)
    w.slack.chat_postMessage.side_effect = SystemExit()
    with pytest.raises(SystemExit):
        send(w)
    w.clock[0] += timedelta(seconds=121)
    send(w)
    intro.maintain(w, mid())
    assert w.slack.chat_postMessage.call_count == 1
    assert intro.diagnostics(w.store)["uncertain_deliveries"] == 1
    assert not w.store.select("ledger_outbox", {"kind": "invitation_audit"})
    assert history.exclusion(w.store, mid(), "U1")
    assert not history.exclusion(w.store, mid(2), "U2")


def test_direct_review_button_requires_consent_and_never_queues_a_second_dm(rig):
    w = rig
    credit(w)
    queue(w)
    send(w)
    row = intro.record(w.store, mid())
    assert row["status"] == "question"
    ui = SlackUI(w.ledger, w.composer)
    ui.action({"user": {"id": "U1"}, "trigger_id": "t", "channel": {"id": "DU1"},
               "message": {"ts": row["messages"]["question"]["ts"]},
               "actions": [{"action_id": "intro_yes", "value": row["_id"]}]}, w.slack)
    w.slack.views_open.assert_called_once()
    assert not w.step("ledger_outbox", kinds=["intro_send"])
    w.slack.chat_postMessage.assert_called_once()
    assert not w.ledger.participant(mid())
    modal = w.slack.views_open.call_args.kwargs["view"]
    ui.submission(form(modal, {"agree": True}), w.slack)
    assert w.ledger.participant(mid())["opted_in"]
    assert not w.store.select(history.REL, {"kind": "sponsor"})
    intro.maintain(w, mid())
    assert w.slack.chat_update.call_args.kwargs["text"] == intro.INVITATION
