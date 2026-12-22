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
    assert "Inviter The Ledger" in msg["text"] and not w.store.select(OUTBOX, {"kind": "invitation_status"})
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


def test_uncertain_dm_is_audited_as_unconfirmed_until_recovery(audit):
    w = audit
    w.slack.chat_postMessage.side_effect = TimeoutError()
    scheduled(w)
    w.slack.chat_postMessage.side_effect = lambda **kwargs: {"ts": "122.33"}
    assert "invitation" not in intro.record(w.store, mid())
    process(w)
    assert "Delivery unconfirmed" in w.slack.chat_postMessage.call_args.kwargs["text"]
    intro.receipt(w.ledger, mid(), "question", "DU1", str(w.clock[0].timestamp()))
    process(w)
    assert "DM sent successfully" in w.slack.chat_update.call_args.kwargs["text"]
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


def queue_peer(w, kind, *, public=False):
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
            w.ledger.kudos(mid(3), mid(), "private note", key="peer", invite=kind == "kudos", public=public,
                           expected_participation=False)
            key = "kudos:peer:recipient"
    return key


def peer(w, kind):
    key = queue_peer(w, kind)
    job = claim(w.store, key)
    w.outbox(job)
    w.finish(OUTBOX, job, "done")
    return key


def status(w):
    assert w.step(OUTBOX, kinds=["invitation_status"])


def test_reply_during_inviter_post_edits_that_post_without_a_duplicate(audit):
    w = audit
    key = peer(w, "kudos")
    sent = w.store.get(OUTBOX, key)["invitation"]
    buttons = w.slack.chat_postMessage.call_args.kwargs["blocks"][-1]
    assert w.store.get("ledger_context", "thread:DU1:" + sent["dm_ts"])

    def respond(**kwargs):
        assert kwargs["channel"] == "DU3" and "sent successfully" in kwargs["text"]
        SlackUI(w.ledger, w.composer).action({
            "user": {"id": "U1"}, "channel": {"id": "DU1"}, "message": {"ts": sent["dm_ts"]},
            "actions": [dict(buttons["elements"][1], block_id=buttons["block_id"])]}, w.slack)
        assert not w.step(OUTBOX, kinds=["invitation_status"])
        return {"ok": True, "ts": "123.456"}

    w.slack.chat_postMessage.side_effect = respond
    status(w)
    status(w)
    update = w.slack.chat_update.call_args.kwargs
    assert update["ts"] == "123.456" and update["channel"] == "DU3" and "declined" in update["text"]
    assert w.slack.chat_postMessage.call_count == 2


def test_relinked_inviter_cannot_receive_a_private_response(audit):
    w = audit
    key = peer(w, "sponsor")
    status(w)
    w.ledger.join(mid(), invitation=key)
    for link in w.ledger.sources.data["slack_users"]:
        if link["slack_id"] == "U3":
            link["slack_id"] = "UNEW"
    status(w)
    w.slack.chat_update.assert_not_called()
    assert w.slack.chat_postMessage.call_count == 2
    process(w)
    text = w.slack.chat_postMessage.call_args.kwargs["text"]
    assert "U3" in text and "UNEW" not in text and "Accepted" in text


def test_explicit_sponsor_retry_after_terminal_failure_reuses_the_original_dm(audit):
    w = audit
    key = queue_peer(w, "sponsor")
    status(w)
    original = w.store.get(OUTBOX, key)["invitation_request"]["inviter_message_ts"]
    job = claim(w.store, key)
    w.slack.chat_postMessage.side_effect = error("channel_not_found")
    with pytest.raises(SlackApiError):
        w.outbox(job)
    w.finish(OUTBOX, job, "failed")
    status(w)
    assert "could not be sent" in w.slack.chat_update.call_args.kwargs["text"]
    assert not w.store.get("ledger_relationships", "sponsor:" + mid())
    w.clock[0] += timedelta(seconds=5)
    w.slack.chat_postMessage.side_effect = lambda **kw: {"ok": True, "ts": str(w.clock[0].timestamp())}
    process(w)
    assert "Send failed" in w.slack.chat_postMessage.call_args.kwargs["text"]
    w.ledger.sponsor(mid(3), mid())
    assert w.store.get(OUTBOX, key)["status"] == "pending"
    job = claim(w.store, key)
    w.outbox(job)
    w.finish(OUTBOX, job, "done")
    status(w)
    update = w.slack.chat_update.call_args.kwargs
    assert update["ts"] == original and "sent successfully" in update["text"]
    w.ledger.sponsor(mid(3), mid())
    assert w.store.get(OUTBOX, key)["status"] == "done"
    assert len(w.store.select(OUTBOX, {"kind": "invitation_status"})) == 1


def test_nonparticipant_giver_has_a_private_receipt_without_sponsorship_credit(audit):
    w = audit
    w.ledger.kudos(mid(3), mid(), "private note", key="peer", invite=True, expected_participation=False)
    assert w.step(OUTBOX, kinds=["kudos"])
    status(w)
    message = w.slack.chat_postMessage.call_args.kwargs
    assert message["channel"] == "DU3" and "sent successfully" in message["text"]
    assert not w.store.get("ledger_relationships", "sponsor:" + mid())
    process(w)
    assert "Inviter `U3`" in w.slack.chat_postMessage.call_args.kwargs["text"]


@pytest.mark.parametrize("kind,inviter", [("admin", "U10"), ("kudos", "U3"), ("sponsor", "U3")])
@pytest.mark.parametrize("accept", [True, False])
def test_inviter_dm_and_audit_follow_the_same_confirmed_invitation(audit, kind, inviter, accept):
    from ledger.sponsorships import build_report
    w = audit
    key = queue_peer(w, kind)
    assert not w.store.get(OUTBOX, key).get("invitation")
    assert not build_report(w.ledger, mid(3))["rows"]
    assert not w.store.get("ledger_relationships", "sponsor:" + mid())
    assert not w.store.select(OUTBOX, {"kind": "invitation_audit"})
    status(w)
    parent = w.slack.chat_postMessage.call_args.kwargs
    assert parent["channel"] == "D" + inviter and "queued" in parent["text"]
    parent_ts = str(w.clock[0].timestamp())
    w.clock[0] += timedelta(seconds=10)
    job = claim(w.store, key)
    w.outbox(job)
    w.finish(OUTBOX, job, "done")
    buttons = w.slack.chat_postMessage.call_args.kwargs["blocks"][-1]
    receipt = w.store.get(OUTBOX, key)["invitation"]
    assert receipt["sent_at"] == w.clock[0]
    assert receipt["inviter_slack_id"] == inviter
    relation = w.store.get("ledger_relationships", "sponsor:" + mid())
    if kind == "admin":
        assert not relation
    else:
        assert relation["at"] == w.clock[0]
        assert len(build_report(w.ledger, mid(3))["rows"]) == 1
    w.clock[0] += timedelta(seconds=5)
    process(w)
    audit_post = w.slack.chat_postMessage.call_args.kwargs
    assert audit_post["channel"] == "CAUDIT"
    assert f"Inviter `{inviter}`" in audit_post["text"] and "Invitee `U1`" in audit_post["text"]
    assert "DM sent successfully" in audit_post["text"] and "private note" not in audit_post["text"]
    status(w)
    sent = w.slack.chat_update.call_args.kwargs
    assert (sent["channel"], sent["ts"]) == (parent["channel"], parent_ts)
    assert "sent successfully" in sent["text"]
    ui = SlackUI(w.ledger, w.composer)
    button = dict(buttons["elements"][0 if accept else 1], block_id=buttons["block_id"])
    ui.action({"user": {"id": "U1"}, "trigger_id": "t", "channel": {"id": "DU1"},
               "message": {"ts": receipt["dm_ts"]}, "actions": [button]}, w.slack)
    if accept:
        assert not w.step(OUTBOX, kinds=["invitation_status"])
        ui.submission(form(w.slack.views_open.call_args.kwargs["view"], {"agree": True}), w.slack)
    status(w)
    updated = w.slack.chat_update.call_args.kwargs
    assert (updated["channel"], updated["ts"]) == (parent["channel"], parent_ts)
    assert ("accepted" if accept else "declined") in updated["text"]
    process(w)
    assert w.slack.chat_update.call_args.kwargs["channel"] == "CAUDIT"
    assert w.slack.chat_postMessage.call_count == 3


@pytest.mark.parametrize("response", [
    {"ok": False, "error": "denied", "ts": "123.456"}, {"ok": True}, {"ts": "123.456"},
    {"ok": True, "ts": "invalid"}, {"ok": True, "ts": "123.456", "channel": "DOTHER"}, TimeoutError()])
def test_public_kudos_and_failed_private_send_do_not_count_as_invitations(audit, response):
    w = audit
    key = queue_peer(w, "kudos", public=True)
    shared = claim(w.store, "kudos:peer:shared")
    w.outbox(shared)
    w.finish(OUTBOX, shared, "done")
    assert not w.store.select(OUTBOX, {"kind": "invitation_audit"})
    w.slack.chat_postMessage.side_effect = [response]
    assert w.step(OUTBOX, kinds=["kudos"])
    assert "invitation" not in w.store.get(OUTBOX, key)
    assert not w.store.get("ledger_relationships", "sponsor:" + mid())
    assert not w.store.select("ledger_relationships", {"kind": "sponsor_invitation"})
    assert "recipient" not in w.store.get("ledger_evidence", "kudos:peer")["deliveries"]
    assert not w.store.select(OUTBOX, {"kind": "sponsorship_reminder_followup"})
    w.slack.chat_postMessage.side_effect = lambda **kw: {"ok": True, "ts": str(w.clock[0].timestamp())}
    process(w)
    failed = w.slack.chat_postMessage.call_args.kwargs
    outcome = "Send failed" if isinstance(response, dict) and response.get("ok") is False else "Delivery unconfirmed"
    assert "U3" in failed["text"] and "U1" in failed["text"] and outcome in failed["text"]
    assert "private note" not in failed["text"]
    w.clock[0] += timedelta(seconds=5)
    assert w.step(OUTBOX, kinds=["kudos"])
    process(w)
    assert "DM sent successfully" in w.slack.chat_update.call_args.kwargs["text"]
    assert w.store.get("ledger_relationships", "sponsor:" + mid())["at"] == w.clock[0]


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
