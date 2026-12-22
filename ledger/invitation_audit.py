"""Delivery receipts and response tracking for dedicated Ledger invitation DMs."""
from datetime import timedelta
import re
from uuid import NAMESPACE_URL, uuid5

from slack_sdk.errors import SlackApiError

from .domain import Denied, Ledger
from .messages import button
from .storage import enqueue, now
from .suggestion_candidates import EASTERN
from .suggestion_history import stamp

OUTBOX = "ledger_outbox"
REL = "ledger_relationships"
BLOCK = "ledger-invitation:"


def _queue(store, collection, row, kind="invitation_audit"):
    # One lease per invitation. An outcome can arrive before the first Slack
    # receipt or while a worker is posting. finish() checks for a newer outcome.
    key = kind.replace("_", "-") + ":" + row["_id"]
    state = row.get("invitation") or row["invitation_request"]
    payload = {"collection": collection, "source": row["_id"], "outcome": state["outcome"]}
    job = store.get(OUTBOX, key)
    if not job:
        enqueue(store, OUTBOX, key, kind, payload)
    elif job["payload"] != payload:
        job["payload"] = payload
        if job["status"] != "working":
            job.update(status="pending", attempts=0, available_at=now())
        store.put(OUTBOX, job)


def request(ledger, key, actor, *, sponsor=False):
    """Reserve the inviter's private acknowledgement, never a delivery or sponsor credit."""
    store = ledger.store
    row = store.get(OUTBOX, key)
    if not row or row.get("invitation"):
        return
    target = row["payload"]["member_id"]
    if row["kind"] == "message" and row["status"] in ("failed", "cancelled"):
        # /ledger sponsor uses a stable per-pair job. A new command can retry it
        # without replacing the inviter's message or creating a second live job.
        intent = row.get("invitation_request")
        if intent and (intent["inviter"] != actor or intent["inviter_slack_id"] != ledger.sources.slack_id(actor)
                       or intent["slack_id"] != ledger.sources.slack_id(target)
                       or intent["generation"] != (ledger.participant(actor) or {}).get("consent_generation", 0)):
            raise Denied("Invitation identity changed.")
        row.update(status="pending", attempts=0, available_at=now(), last_error=None)
        store.put(OUTBOX, row)
    if row["status"] not in ("pending", "working"):
        return
    if row.get("invitation_request"):
        return row["invitation_request"]
    row["invitation_request"] = {
        "member_id": target, "slack_id": ledger.sources.slack_id(target),
        "inviter": actor, "inviter_slack_id": ledger.sources.slack_id(actor),
        "generation": (ledger.participant(actor) or {}).get("consent_generation", 0),
        "sponsor": actor if sponsor else None, "outcome": "queued"}
    store.put(OUTBOX, row)
    _queue(store, OUTBOX, row, "invitation_status")
    return row["invitation_request"]


def unconfirmed(store, collection, row, result, *, attempted=False):
    state = row.get("invitation_request")
    if not state or row.get("invitation"):
        return
    state["outcome"] = result
    if attempted:
        state["attempted_at"] = now()
    if state.get("attempted_at") or result == "failed":
        state.setdefault("attempted_at", now())
        _queue(store, collection, row)
    if state.get("inviter"):
        _queue(store, collection, row, "invitation_status")
    store.put(collection, row)


class SendRejected(RuntimeError):
    """Slack explicitly rejected a post, as distinct from losing the response."""


def confirmed_dm(response, channel):
    if response.get("ok") is False:
        raise SendRejected("Slack rejected the invitation DM")
    ts = response.get("ts")
    if (response.get("ok") is not True or response.get("error") or not channel.startswith("D")
            or response.get("channel", channel) != channel
            or not isinstance(ts, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", ts)
            or not stamp(ts) or float(ts) <= 0):
        raise RuntimeError("Slack did not confirm the invitation DM")
    return ts


def post(worker, job, uid, channel, *, inviter, **kwargs):
    intent = job.get("invitation_request")
    if not intent and inviter:
        # Jobs queued before the upgrade still carry the original actor in their payload or evidence.
        sponsor = job["kind"] != "admin_invitation" and worker.ledger.active(inviter)
        intent = worker.store.atomic(lambda s: request(
            Ledger(s, worker.ledger.sources), job["_id"], inviter, sponsor=sponsor))
    if (not intent or not channel.startswith("D") or intent["slack_id"] != uid
            or intent["inviter"] != inviter or not intent["inviter_slack_id"]
            or worker.ledger.sources.slack_id(inviter) != intent["inviter_slack_id"]):
        raise Denied("Invitation identity changed.")
    worker.assert_live_job(job)
    try:
        response = worker.slack.chat_postMessage(channel=channel, **kwargs)
        return confirmed_dm(response, channel)
    except Exception as exc:
        rejected = isinstance(exc, SendRejected) or (
            isinstance(exc, SlackApiError) and exc.response.get("ok") is False)
        result = "failed" if rejected else "unconfirmed"
        worker.store.atomic(lambda s: unconfirmed(s, OUTBOX, s.get(OUTBOX, job["_id"]), result, attempted=True))
        raise


def receipt(store, collection, row, member, uid, channel, ts, sponsor=None):
    """Called inside the DM receipt transaction. Keep Slack timestamps as strings."""
    if row.get("invitation"):
        return
    sent_at = stamp(ts)
    if not isinstance(ts, str) or not sent_at or not channel.startswith("D"):
        raise RuntimeError("Invitation delivery has no confirmed timestamp")
    request = row.pop("invitation_request", {})
    if collection == REL:
        request["automatic"] = True
    row["invitation"] = {**request, "member_id": member, "slack_id": uid, "dm_channel": channel, "dm_ts": ts,
                         "sent_at": sent_at,
                         "sponsor": sponsor, "outcome": "sent"}
    _queue(store, collection, row)
    if request.get("inviter"):
        _queue(store, collection, row, "invitation_status")


def peer_receipt(store, job, uid, channel, ts, sponsor=None):
    row = store.get(OUTBOX, job["_id"])
    if row.get("invitation"):
        return
    sponsor = row.get("invitation_request", {}).get("sponsor", sponsor)
    target = row["payload"]["member_id"]
    receipt(store, OUTBOX, row, target, uid, channel, ts, sponsor)
    if job["kind"] in ("message", "kudos"):
        store.put("ledger_context", {"_id": f"thread:{channel}:{ts}", "kind": "thread",
                                     "expires_at": now() + timedelta(days=30)})
    if sponsor:
        from .sponsorships import delivered
        delivered(store, sponsor, target, row["invitation"]["sent_at"], job)
    store.put(OUTBOX, row)


def outcome(store, collection, row, result):
    invitation = row.get("invitation")
    if invitation and invitation["outcome"] == "sent":
        invitation.update(outcome=result, responded_at=now())
        _queue(store, collection, row)
        if invitation.get("inviter"):
            _queue(store, collection, row, "invitation_status")


def controls(job, label):
    return {"type": "actions", "block_id": BLOCK + job["_id"],
            "elements": [button(label, "invitation_join", ""), button("No thanks", "invitation_decline", "")]}


def _peer(store, key, member, uid):
    row = store.get(OUTBOX, key) if isinstance(key, str) else None
    invitation = (row or {}).get("invitation", {})
    if (invitation.get("member_id") != member or invitation.get("slack_id") != uid
            or invitation.get("outcome") != "sent"):
        raise Denied("This invitation is no longer available.")
    return row


def action(ui, body, client, actor):
    item, uid = body["actions"][0], body["user"]["id"]
    block = item.get("block_id", "")
    if not block.startswith(BLOCK):
        return
    key = block[len(BLOCK):]
    decline = item["action_id"] == "invitation_decline"

    def check(store):
        row = _peer(store, key, actor, uid)
        sent = row["invitation"]
        if (sent["dm_channel"] != (body.get("channel") or {}).get("id")
                or sent["dm_ts"] != (body.get("message") or {}).get("ts")):
            raise Denied("The invitation does not match this message.")
        if decline:
            outcome(store, OUTBOX, row, "declined")
            store.put(OUTBOX, row)

    ui.ledger.store.atomic(check)
    if not decline:
        return ui.open(client, body, ui.join_view(actor, invitation=key))


def accept(ledger, key, member):
    """Bind sponsor and outcome to the confirmed DM, in the enrollment transaction."""
    row = _peer(ledger.store, key, member, ledger.sources.slack_id(member))
    outcome(ledger.store, OUTBOX, row, "accepted")
    ledger.store.put(OUTBOX, row)
    return row["invitation"]["sponsor"]


def _recover(worker, attempt):
    """Check for a successful post whose HTTP response or Mongo write was lost."""
    cursor = ""
    for _ in range(10):
        response = worker.slack.conversations_history(
            channel=attempt["channel"], oldest=str(attempt["at"].timestamp() - 1),
            limit=100, cursor=cursor)
        for message in response.get("messages", []):
            if (worker.bot_id and message.get("user") == worker.bot_id
                    and message.get("client_msg_id") == attempt["client_msg_id"]):
                return message["ts"]
        cursor = (response.get("response_metadata") or {}).get("next_cursor")
        if not cursor and not response.get("has_more"):
            return None
        if not cursor:
            break
    raise RuntimeError("Incomplete invitation audit history")


def _post(worker, job, channel, text, result, previous):
    client_id = str(uuid5(NAMESPACE_URL, f"{job['_id']}:{previous or 'initial'}"))
    attempt = job.get("audit_attempt")
    if attempt and attempt["client_msg_id"] == client_id:
        if attempt["channel"] != channel:
            raise RuntimeError("Invitation audit channel changed during recovery")
        recovered = _recover(worker, attempt)
        if recovered:
            if attempt["outcome"] != result:
                _edit(worker, channel, recovered, text)
            return recovered

    def reserve(store):
        live = store.get(OUTBOX, job["_id"])
        if live.get("lease") != job["lease"] or live["status"] != "working":
            raise Denied("The audit worker lost its lease.")
        live["audit_attempt"] = {"channel": channel, "client_msg_id": client_id,
                                 "outcome": result, "at": now()}
        store.put(OUTBOX, live)
    worker.store.atomic(reserve)
    response = worker.slack.chat_postMessage(channel=channel, text=text, client_msg_id=client_id,
                                              unfurl_links=False, unfurl_media=False)
    ts = response.get("ts")
    if response.get("ok") is False or response.get("channel", channel) != channel or not isinstance(ts, str) or not ts:
        raise RuntimeError("Invitation audit delivery has no timestamp")
    return ts


def _edit(worker, channel, ts, text):
    response = worker.slack.chat_update(channel=channel, ts=ts, text=text)
    if response.get("ok") is False:
        raise RuntimeError("Slack did not confirm the invitation status update")


def _status(worker, source, invitation):
    actor = invitation["inviter"]
    uid = invitation["inviter_slack_id"]
    if not uid or worker.valid_identity(actor) != uid:
        raise Denied("Inviter identity changed.")
    channel = worker.slack.conversations_open(users=uid)["channel"]["id"]
    ledger = worker.ledger
    if (not channel.startswith("D") or not ledger.member_eligible(actor) or ledger.sources.slack_id(actor) != uid
            or ledger.sources.slack_id(invitation["member_id"]) != invitation["slack_id"]
            or (ledger.participant(actor) or {}).get("consent_generation", 0) != invitation["generation"]):
        raise Denied("Invitation status access changed.")
    if source["kind"] != "kudos":
        ledger.require(actor)
    if source["kind"] == "admin_invitation":
        ledger.admin(actor)
    person = f"<@{invitation['slack_id']}>"
    state = invitation["outcome"]
    text = {
        "queued": f"Your invitation to {person} is queued for delivery.",
        "unconfirmed": f"Slack has not confirmed delivery of your invitation to {person}.",
        "failed": f"Your invitation to {person} could not be sent.",
        "cancelled": f"Your invitation to {person} was cancelled.",
        "sent": f"Your invitation to {person} was sent successfully. Awaiting response.",
        "accepted": f"{person} accepted your invitation to The Ledger.",
        "declined": f"{person} declined your invitation to The Ledger.",
    }[state]
    if source["kind"] == "kudos" and state == "queued":
        text = "Your kudos were saved and queued for delivery. " + text
    return channel, text


def _audit_text(invitation):
    result = invitation["outcome"]
    confirmed = bool(invitation.get("dm_ts"))
    timestamp = (invitation["sent_at"] if confirmed else invitation["attempted_at"]).astimezone(EASTERN)
    inviter = invitation.get("inviter_slack_id")
    origin = f"`{inviter}`" if inviter else "The Ledger" if invitation.get("automatic") else "unknown"
    state = {"sent": "Awaiting response", "accepted": "Accepted", "declined": "Declined",
             "unconfirmed": "Delivery unconfirmed", "failed": "Send failed",
             "cancelled": "Cancelled"}[result]
    # Plain Slack IDs avoid pinging either party. Never include the personal note.
    delivery = "DM sent successfully" if confirmed else "DM attempted"
    return (f"The Ledger invitation · Inviter {origin} · Invitee `{invitation['slack_id']}` · "
            f"{delivery} {timestamp:%Y-%m-%d %H:%M:%S %Z} · {state}")


def deliver(worker, job):
    from .anomaly.slack import AnomalyAccess
    payload = job["payload"]
    collection, key = payload["collection"], payload["source"]
    source = worker.store.get(collection, key, ["kind", "invitation", "invitation_request"])
    invitation = source.get("invitation") or source["invitation_request"]
    result = invitation["outcome"]
    private = job["kind"] == "invitation_status"
    prefix = "inviter" if private else "audit"
    if invitation.get(prefix + "_outcome") == result:
        return
    if private:
        channel, text = _status(worker, source, invitation)
    else:
        try:
            channel = AnomalyAccess(worker.ledger, worker.slack).channel_id()
        except Denied as exc:
            raise RuntimeError("Unable to verify the invitation audit channel") from exc
        text = _audit_text(invitation)
    if invitation.get(prefix + "_channel_id", channel) != channel:
        raise RuntimeError("Invitation receipt destination changed")
    previous = ts = invitation.get(prefix + "_message_ts")
    worker.assert_live_job(job)
    if ts:
        try:
            _edit(worker, channel, ts, text)
        except SlackApiError as exc:
            if exc.response.get("error") != "message_not_found":
                raise
            ts = None
    if not ts:
        ts = _post(worker, job, channel, text, result, previous)

    def save(store):
        row = store.get(collection, key)
        current = row.get("invitation") or row["invitation_request"]
        if current.get(prefix + "_message_ts") == previous:
            current[prefix + "_channel_id"] = channel
            current[prefix + "_message_ts"] = ts
            current[prefix + "_outcome"] = result
            store.put(collection, row)
    worker.store.atomic(save)
