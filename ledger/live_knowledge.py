"""Collect public Slack evidence independently of replies and personal activity."""
import os
import re

from .knowledge_index import KnowledgeIndex
from .knowledge_visibility import excluded, public_channel
from .result_summaries import SummaryBusy
from .slack_knowledge_import import (
    COLLECTION, ID, TS, KnowledgeImporter, QwenDistiller, Superseded, human_text,
    local_source, locate_removal, merge_thread, schedule_update, source_message,
)


def _enabled():
    return os.getenv("LEDGER_KNOWLEDGE_LIVE_ENABLED", "").lower() in ("1", "true", "yes")


def _channel(worker, channel, team):
    info = worker.slack.conversations_info(channel=channel)["channel"]
    if (info.get("id", channel) == channel and local_source(info, team)
            and public_channel(info, joined=True)):
        return info


def _stage(store, thread):
    """Keep only screened messages in Mongo. Jobs contain no discussion text."""
    thread = locate_removal(store, thread)
    key = thread["_id"]
    old = store.get(COLLECTION, key) or {}
    if not old and not _enabled() and thread["messages"][0].get("unverified"):
        return
    record = merge_thread(store, old, thread)
    if record is old:
        return
    store.put(COLLECTION, record)
    schedule_update(store, key)


def capture(worker, event):
    """Invalidate edits and removals even when live collection is paused."""
    if event.get("type") != "message":
        return
    team = os.getenv("SLACK_TEAM_ID", "").strip()
    channel = event.get("channel")
    if (not ID.fullmatch(team) or not team.startswith("T") or not isinstance(channel, str)
            or not re.fullmatch(r"C[A-Z0-9]+", channel)
            or event.get("channel_type", "channel") != "channel" or not local_source(event, team)):
        return
    deleted = event.get("subtype") == "message_deleted"
    changed = event.get("subtype") == "message_changed"
    previous = event.get("previous_message") or {}
    row = event.get("message") if changed else previous if deleted else event
    if not isinstance(row, dict) or not isinstance(previous, dict):
        return
    ts = (event.get("deleted_ts") or previous.get("ts")) if deleted else row.get("ts")
    root = row.get("thread_ts") or previous.get("thread_ts") or event.get("thread_ts") or ts
    edited = row.get("edited") if isinstance(row.get("edited"), dict) else {}
    revision = edited.get("ts") or (event.get("event_ts") or event.get("ts") if changed else ts)
    if not all(isinstance(value, str) and TS.fullmatch(value) for value in (ts, root, revision)):
        return
    thread = {"_id": f"{team}:{channel}:{root}", "workspace_id": team, "channel_id": channel,
              "thread_ts": root, "channel_name": channel}
    if deleted or changed:
        # Never wait for Slack or trust previous_message.text to invalidate
        # an obsolete summary. A retry can fill in a verified edit later.
        marker = {"ts": ts, "revision": revision, "deleted" if deleted else "unverified": True}
        worker.store.atomic(lambda s: _stage(s, {**thread, "messages": [marker]}))
    if deleted or not _enabled() or excluded(channel):
        return
    text = human_text(row)
    if not text or not local_source(row, team) or row["user"] == worker.bot_id or worker.chat_addressed(text):
        return
    info = _channel(worker, channel, team)
    if not info:
        return
    user = worker.slack.users_info(user=row["user"])["user"]
    if (user.get("id") != row["user"] or user.get("is_bot") is not False
            or user.get("deleted") is not False or user.get("is_app_user") or not local_source(user, team)):
        return
    thread.update(channel_name=info.get("name") or channel, live=True,
                  messages=[source_message(row, text, user, revision)])
    worker.store.atomic(lambda s: _stage(s, thread))


def process(worker, job):
    """Only the background worker performs extraction and vector operations."""
    worker.assert_live_job(job)
    key = job["payload"]["thread_id"]
    record = worker.store.get(COLLECTION, key, projection={
        "workspace_id": 1, "channel_id": 1, "channel_name": 1, "thread_ts": 1, "status": 1})
    team = os.getenv("SLACK_TEAM_ID", "").strip()
    if not record or not team or not key.startswith(team + ":"):
        return
    if record["status"] in ("removed", "quarantine"):
        KnowledgeIndex.from_env(worker.store).remove(key)
        return
    channel = record["channel_id"]
    if (record["workspace_id"] != team or excluded(channel) or not _enabled()
            or not _channel(worker, channel, team)):
        return
    index = KnowledgeIndex.from_env(worker.store)
    distill = QwenDistiller(worker.composer.api, context_limit=int(os.getenv("VLLM_MAX_MODEL_LEN", "16384")))
    worker.assert_live_job(job)
    try:
        # Re-read the current staged messages under the importer's lease.
        outcome = KnowledgeImporter(worker.store, distill, index).import_thread(
            {**record, "messages": []}, verified_live=True)
    except Superseded:
        current = worker.store.get("ledger_outbox", job["_id"])
        if current and current.get("lease") != job["lease"]:
            return
        raise
    if outcome == "busy":
        raise SummaryBusy()
