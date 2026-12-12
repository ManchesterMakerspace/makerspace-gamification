"""Delivery receipts and response tracking for dedicated Ledger invitation DMs."""
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from slack_sdk.errors import SlackApiError

from .domain import Denied
from .messages import button
from .storage import enqueue, now
from .suggestion_candidates import EASTERN

OUTBOX = "ledger_outbox"
REL = "ledger_relationships"
BLOCK = "ledger-invitation:"


def _queue(store, collection, row):
    # One lease per invitation. An outcome can arrive before the first Slack
    # receipt or while a worker is posting. finish() checks for a newer outcome.
    key = "invitation-audit:" + row["_id"]
    payload = {"collection": collection, "source": row["_id"], "outcome": row["invitation"]["outcome"]}
    job = store.get(OUTBOX, key)
    if not job:
        enqueue(store, OUTBOX, key, "invitation_audit", payload)
    elif job["payload"] != payload:
        job["payload"] = payload
        if job["status"] != "working":
            job.update(status="pending", attempts=0, available_at=now())
        store.put(OUTBOX, job)


def receipt(store, collection, row, member, uid, channel, ts, sponsor=None):
    """Called inside the DM receipt transaction. Keep Slack timestamps as strings."""
    if row.get("invitation"):
        return
    if not isinstance(ts, str) or not ts:
        raise RuntimeError("Invitation delivery has no confirmed timestamp")
    row["invitation"] = {"member_id": member, "slack_id": uid, "dm_channel": channel, "dm_ts": ts,
                         "sent_at": datetime.fromtimestamp(float(ts), timezone.utc),
                         "sponsor": sponsor, "outcome": "sent"}
    _queue(store, collection, row)


def peer_receipt(store, job, uid, channel, ts, sponsor=None):
    row = store.get(OUTBOX, job["_id"])
    receipt(store, OUTBOX, row, row["payload"]["member_id"], uid, channel, ts, sponsor)
    store.put(OUTBOX, row)


def outcome(store, collection, row, result):
    invitation = row.get("invitation")
    if invitation and invitation["outcome"] == "sent":
        invitation.update(outcome=result, responded_at=now())
        _queue(store, collection, row)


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
                worker.slack.chat_update(channel=channel, ts=recovered, text=text)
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
    if not isinstance(ts, str) or not ts:
        raise RuntimeError("Invitation audit delivery has no timestamp")
    return ts


def deliver(worker, job):
    from .anomaly.slack import AnomalyAccess
    payload = job["payload"]
    collection, key = payload["collection"], payload["source"]
    invitation = worker.store.get(collection, key, ["invitation"])["invitation"]
    result = invitation["outcome"]
    if invitation.get("audit_outcome") == result:
        return
    try:
        channel = AnomalyAccess(worker.ledger, worker.slack).channel_id()
    except Denied as exc:
        raise RuntimeError("Unable to verify the invitation audit channel") from exc
    if invitation.get("audit_channel_id", channel) != channel:
        raise RuntimeError("Invitation audit channel changed")
    sent = invitation["sent_at"].astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S %Z")
    state = {"sent": "Awaiting response", "accepted": "Accepted", "declined": "Declined"}[result]
    # Plain Slack ID avoids notifying a recipient who can see the audit channel.
    text = f"The Ledger invitation sent to Slack member `{invitation['slack_id']}` at {sent} · {state}"
    previous = ts = invitation.get("audit_message_ts")
    worker.assert_live_job(job)
    if ts:
        try:
            worker.slack.chat_update(channel=channel, ts=ts, text=text)
        except SlackApiError as exc:
            if exc.response.get("error") != "message_not_found":
                raise
            ts = None
    if not ts:
        ts = _post(worker, job, channel, text, result, previous)

    def save(store):
        row = store.get(collection, key)
        current = row["invitation"]
        if current.get("audit_message_ts") == previous and current["dm_ts"] == invitation["dm_ts"]:
            current.update(audit_channel_id=channel, audit_message_ts=ts, audit_outcome=result)
            store.put(collection, row)
    worker.store.atomic(save)
