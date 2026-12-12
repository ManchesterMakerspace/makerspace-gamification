"""Per-channel disclosure receipts. Only the bot's confirmed post starts eligibility."""
import logging
import os
import re
from uuid import NAMESPACE_URL, uuid5

from slack_sdk.errors import SlackApiError

from . import introductions as intro
from .engagement import enabled
from .storage import enqueue
from .suggestion_history import UNREADABLE, stamp

VERSION = 1
TEXT = ("The Ledger is an optional Slack feature that recognizes learning and volunteering. "
        "Starting with this notice, The Ledger may use the fact that you post or reply in this channel "
        "to help prioritize a one-time invitation. It does not analyze what you say for this purpose. "
        "You can disable observation through `/ledger preferences`.")
CATALOG = "ledger_catalog"


def approved():
    return {value.strip() for value in os.getenv("LEDGER_INVITATION_NOTICE_CHANNEL_IDS", "").split(",")
            if re.fullmatch(r"[CG][A-Z0-9]+", value.strip())}


def key(channel):
    return "invitation-notice:" + channel


def active():
    return intro.scheduled_enabled() and enabled("OBSERVATION")


def schedule(store, at):
    if not active() or (store.get(CATALOG, "control") or {}).get("paused"):
        return
    for channel in approved():
        row = store.get(CATALOG, key(channel))
        if not row or row["state"] == "rejected":
            job = f"{key(channel)}:{int(at.timestamp()) // 3600}"
            store.atomic(lambda s: enqueue(s, "ledger_outbox", job, "invitation_notice", {"channel": channel}))


def joined(slack, channel):
    try:
        info = slack.conversations_info(channel=channel)["channel"]
    except SlackApiError as exc:
        if exc.response.get("error") in UNREADABLE | {"missing_scope"}:
            return False
        raise
    return (info.get("is_member") is True and info.get("id", channel) == channel
            and not any(info.get(field) for field in ("is_im", "is_mpim", "is_archived")))


def confirm(store, channel, client_id, ts):
    at = stamp(ts)
    if not at or not isinstance(ts, str):
        return
    def commit(s):
        row = s.get(CATALOG, key(channel))
        if row and row["client_msg_id"] == client_id and not row.get("ts"):
            row.update(state="sent", ts=ts, delivered_at=at)
            s.put(CATALOG, row)
    store.atomic(commit)


def event(worker, msg):
    channel = msg.get("channel")
    if not channel or msg.get("user") != worker.bot_id:
        return
    if msg.get("type") == "message" and msg.get("client_msg_id"):
        if msg["client_msg_id"] == str(uuid5(NAMESPACE_URL, key(channel))):
            confirm(worker.store, channel, msg["client_msg_id"], msg.get("ts"))
    if msg.get("type") in ("member_left_channel", "member_joined_channel"):
        def update(s):
            row = s.get(CATALOG, key(channel))
            at = stamp(msg.get("event_ts") or msg.get("ts")) or intro.now()
            if row and (not row.get("membership_at") or row["membership_at"] < at):
                row.update(membership_at=at, left=msg["type"] == "member_left_channel")
                s.put(CATALOG, row)
        worker.store.atomic(update)


def deliver(worker, job):
    channel = job["payload"]["channel"]
    if not active() or channel not in approved() or not joined(worker.slack, channel):
        return
    client_id = str(uuid5(NAMESPACE_URL, key(channel)))
    def reserve(s):
        previous = s.get(CATALOG, key(channel))
        if (previous and previous["state"] != "rejected") or (s.get(CATALOG, "control") or {}).get("paused"):
            return False
        s.put(CATALOG, {"_id": key(channel), "kind": "invitation_notice", "channel": channel,
                        "version": VERSION, "state": "posting", "client_msg_id": client_id, "at": intro.now()})
        return True
    if not worker.store.atomic(reserve):
        return
    try:
        response = worker.slack.chat_postMessage(channel=channel, text=TEXT, client_msg_id=client_id,
                                                 unfurl_links=False, unfurl_media=False)
        if not stamp(response.get("ts")):
            raise ValueError("No disclosure receipt")
        confirm(worker.store, channel, client_id, response["ts"])
    except Exception as exc:
        rejected = intro.rejected(exc)
        def failed(s):
            row = s.get(CATALOG, key(channel))
            if not row.get("ts"):
                row["state"] = "rejected" if rejected else "unknown"
                s.put(CATALOG, row)
        worker.store.atomic(failed)
        if rejected:
            raise
        logging.warning("Invitation disclosure unconfirmed, no automatic repost")


def disclosed(store, channel, at):
    row = store.get(CATALOG, key(channel))
    return bool(row and row["state"] == "sent" and not row.get("left") and at > row["delivered_at"]
                and (not row.get("membership_at") or at > row["membership_at"]))
