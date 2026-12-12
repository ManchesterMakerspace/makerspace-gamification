"""Dedicated invitation receipts, authorization and independent Slack updates."""
from datetime import timedelta

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from ledger import admin_access, introductions as intro
from ledger.domain import Denied
from ledger.slack_app import SlackUI
from test_scheduled_invitations import credit, mid, queue, rig, send
from test_slack import form
from test_worker import claim

OUTBOX = "ledger_outbox"


@pytest.fixture
def audit(rig, monkeypatch):
    monkeypatch.setenv("SLACK_CHANNEL_ANOMALY", "CAUDIT")
    rig.slack.conversations_info.return_value = {"channel": {
        "id": "CAUDIT", "is_member": True, "is_archived": False, "is_ext_shared": False}}
    return rig


def scheduled(w):
    credit(w)
    queue(w)
    send(w)
    w.clock[0] += timedelta(seconds=2)


def process(w):
    assert w.step(OUTBOX, kinds=["invitation_audit"])


def receipt(w):
    return intro.record(w.store, mid())["invitation"]


def decline(w):
    intro.respond(w.ledger, mid(), "U1", intro.key(mid()), "no")


def error(code):
    return SlackApiError(code, SlackResponse(client=None, http_verb="POST", api_url="", req_args={},
                                              data={"ok": False, "error": code}, headers={}, status_code=200))


def test_confirmed_scheduled_audit_in_place_after_consent(audit):
    w = audit
    scheduled(w)
    process(w)
    msg = w.slack.chat_postMessage.call_args.kwargs
    assert msg["channel"] == "CAUDIT" and "U1" in msg["text"]
    assert "2026-12-12 10:24:00 EST" in msg["text"] and "Awaiting response" in msg["text"]
    assert "volunteer" not in msg["text"] and mid() not in msg["text"]
    saved = receipt(w)
    assert saved["audit_channel_id"] == "CAUDIT"
    assert saved["audit_message_ts"] == str(w.clock[0].timestamp()) != saved["dm_ts"]
    ui = SlackUI(w.ledger, w.composer)
    ui.action({"user": {"id": "U1"}, "trigger_id": "t", "channel": {"id": "DU1"},
               "message": {"ts": saved["dm_ts"]},
               "actions": [{"action_id": "intro_yes", "value": intro.key(mid())}]}, w.slack)
    assert not w.step(OUTBOX, kinds=["invitation_audit"])
    ui.submission(form(w.slack.views_open.call_args.kwargs["view"], {"agree": True}), w.slack)
    process(w)
    update = w.slack.chat_update.call_args.kwargs
    assert update["ts"] == saved["audit_message_ts"] and update["channel"] == "CAUDIT"
    assert "Accepted" in update["text"] and "10:24:00 EST" in update["text"]
    assert receipt(w)["audit_outcome"] == "accepted"
    intro.receipt(w.ledger, mid(), "question", "DU1", saved["dm_ts"])
    assert not w.step(OUTBOX, kinds=["invitation_audit"])
    assert w.slack.chat_postMessage.call_count == 2


@pytest.mark.parametrize("code", ["message_not_found", "missing_scope", "timeout"])
def test_replace_only_when_original_is_gone(audit, code):
    w = audit
    scheduled(w)
    process(w)
    previous = receipt(w)["audit_message_ts"]
    w.clock[0] += timedelta(seconds=10)
    decline(w)
    w.slack.chat_update.side_effect = TimeoutError() if code == "timeout" else error(code)
    process(w)
    if code == "message_not_found":
        post = w.slack.chat_postMessage.call_args.kwargs
        assert post["channel"] == "CAUDIT" and "Declined" in post["text"] and "U1" in post["text"]
        assert "10:24:00 EST" in post["text"] and w.slack.chat_postMessage.call_count == 3
        assert receipt(w)["audit_message_ts"] == str(w.clock[0].timestamp()) != previous
    else:
        assert w.slack.chat_postMessage.call_count == 2
        assert receipt(w)["audit_message_ts"] == previous
        w.clock[0] += timedelta(seconds=10)
        w.slack.chat_update.side_effect = None
        process(w)
        assert w.slack.chat_update.call_args.kwargs["ts"] == previous
    assert receipt(w)["audit_outcome"] == "declined"


def test_response_during_audit_delivery_is_not_overwritten(audit):
    w = audit
    scheduled(w)
    def race(**kwargs):
        decline(w)
        assert not w.step(OUTBOX, kinds=["invitation_audit"])
        return {"ts": "111.123456"}
    w.slack.chat_postMessage.side_effect = race
    process(w)
    assert receipt(w)["outcome"] == "declined"
    process(w)
    assert w.slack.chat_update.call_args.kwargs["ts"] == "111.123456"
    assert receipt(w)["audit_outcome"] == "declined"
    assert w.slack.chat_postMessage.call_count == 2


def test_unverified_channel_does_not_disclose_or_resend_dm(audit):
    w = audit
    scheduled(w)
    w.slack.conversations_info.return_value["channel"]["is_ext_shared"] = True
    process(w)
    assert "audit_message_ts" not in receipt(w)
    assert w.slack.chat_postMessage.call_count == 1
    assert w.store.select(OUTBOX, {"kind": "invitation_audit"})[0]["status"] == "pending"


def test_uncertain_dm_is_audited_only_after_recovery(audit):
    w = audit
    w.slack.chat_postMessage.side_effect = TimeoutError()
    scheduled(w)
    assert not w.store.select(OUTBOX, {"kind": "invitation_audit"})
    intro.receipt(w.ledger, mid(), "question", "DU1", str(w.clock[0].timestamp()))
    w.slack.chat_postMessage.side_effect = lambda **kwargs: {"ts": "122.33"}
    process(w)
    assert receipt(w)["audit_message_ts"] == "122.33"


def test_lost_audit_response_is_recovered_and_updated_without_another_post(audit):
    w = audit
    scheduled(w)
    w.slack.chat_postMessage.side_effect = TimeoutError()
    process(w)
    client_id = w.slack.chat_postMessage.call_args.kwargs["client_msg_id"]
    assert "audit_message_ts" not in receipt(w)
    w.slack.conversations_history.return_value = {"messages": [
        {"user": "U1", "client_msg_id": client_id, "ts": "1.1"},
        {"user": "UBOT", "client_msg_id": client_id, "ts": "12.345"}]}
    decline(w)
    process(w)
    assert w.slack.chat_postMessage.call_count == 2
    assert w.slack.chat_update.call_args.kwargs["ts"] == "12.345"
    assert receipt(w)["audit_message_ts"] == "12.345"
    assert receipt(w)["audit_outcome"] == "declined"


def peer(w, kind):
    if kind == "admin":
        w.ledger.join(mid(10))
        admin_access.invite(w.ledger, mid(10), mid(), "Guest", "private note", "test")
        key = "admin-invitation:test"
    else:
        w.ledger.join(mid(3))
        if kind == "sponsor":
            w.ledger.sponsor(mid(3), mid())
            key = f"dm:sponsor-invite:{mid(3)}:{mid()}"
        else:
            w.ledger.kudos(mid(3), mid(), "private note", key="peer", invite=kind == "kudos",
                           expected_participation=False)
            key = "kudos:peer:recipient"
    job = claim(w.store, key)
    w.outbox(job)
    w.finish(OUTBOX, job, "done")
    return key


@pytest.mark.parametrize("kind", ["sponsor", "admin", "kudos"])
@pytest.mark.parametrize("accept", [True, False])
def test_human_invitation_response_is_bound_to_the_delivered_dm(audit, kind, accept):
    w, ui = audit, SlackUI(audit.ledger, audit.composer)
    key = peer(w, kind)
    sent = w.store.get(OUTBOX, key)["invitation"]
    buttons = w.slack.chat_postMessage.call_args.kwargs["blocks"][-1]
    action = dict(buttons["elements"][0 if accept else 1], block_id=buttons["block_id"])
    request = {"user": {"id": "U1"}, "trigger_id": "t", "channel": {"id": "DU1"},
               "message": {"ts": sent["dm_ts"]}, "actions": [action]}
    process(w)
    text = w.slack.chat_postMessage.call_args.kwargs["text"]
    assert "U1" in text and "private note" not in text and "Guest" not in text
    with pytest.raises(Denied):
        ui.action({**request, "user": {"id": "U2"}}, w.slack)
    with pytest.raises(Denied):
        ui.action({**request, "message": {"ts": "1.23"}}, w.slack)
    ui.action(request, w.slack)
    if accept:
        modal = w.slack.views_open.call_args.kwargs["view"]
        with pytest.raises(ValueError):
            ui.submission(form(modal, {"agree": False}), w.slack)
        assert not w.step(OUTBOX, kinds=["invitation_audit"])
        ui.submission(form(modal, {"agree": True}), w.slack)
        assert w.ledger.active(mid())
    else:
        w.slack.views_open.assert_not_called()
        assert not w.ledger.participant(mid())
    process(w)
    saved = w.store.get(OUTBOX, key)["invitation"]
    assert saved["audit_outcome"] == ("accepted" if accept else "declined")
    assert saved["audit_message_ts"] == w.slack.chat_update.call_args.kwargs["ts"]
    assert w.slack.chat_postMessage.call_count == 2


def test_plain_kudos_has_no_invitation_receipt(audit):
    key = peer(audit, "plain")
    assert "invitation" not in audit.store.get(OUTBOX, key)
    assert not audit.store.select(OUTBOX, {"kind": "invitation_audit"})


def test_join_before_sponsor_dm_cancels_delivery_and_audit(audit):
    w = audit
    w.ledger.join(mid(3))
    w.ledger.sponsor(mid(3), mid())
    w.ledger.join(mid())
    with pytest.raises(Denied):
        w.outbox(claim(w.store, f"dm:sponsor-invite:{mid(3)}:{mid()}"))
    w.slack.chat_postMessage.assert_not_called()
    assert not w.store.select(OUTBOX, {"kind": "invitation_audit"})


def test_decline_invalidates_only_that_consent_form(audit):
    w, ui = audit, SlackUI(audit.ledger, audit.composer)
    key = peer(w, "admin")
    buttons = w.slack.chat_postMessage.call_args.kwargs["blocks"][-1]
    request = {"user": {"id": "U1"}, "trigger_id": "t", "channel": {"id": "DU1"},
               "message": {"ts": w.store.get(OUTBOX, key)["invitation"]["dm_ts"]}}
    for button in buttons["elements"]:
        ui.action({**request, "actions": [dict(button, block_id=buttons["block_id"])]}, w.slack)
    modal = w.slack.views_open.call_args.kwargs["view"]
    with pytest.raises(Denied):
        ui.submission(form(modal, {"agree": True}), w.slack)
    assert not w.ledger.participant(mid())
    process(w)
    assert "Declined" in w.slack.chat_postMessage.call_args.kwargs["text"]
    w.ledger.join(mid())
    assert w.store.get(OUTBOX, key)["invitation"]["outcome"] == "declined"
