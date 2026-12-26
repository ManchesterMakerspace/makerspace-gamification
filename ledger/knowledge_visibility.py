"""One exclusion policy for public thread import, collection, retrieval and delivery."""
import os
import re


def excluded(channel_id):
    return (not isinstance(channel_id, str) or not re.fullmatch(r"C[A-Z0-9]+", channel_id)
            or channel_id in {s.strip() for s in os.getenv("LEDGER_KNOWLEDGE_EXCLUDED_CHANNELS", "").split(",")})


def public_channel(info, *, joined=False):
    return (info.get("is_channel") is True and info.get("is_private") is False
            and (not joined or info.get("is_member") is True)
            and not any(info.get(k) for k in ("is_ext_shared", "is_shared", "is_pending_ext_shared",
                                             "is_im", "is_mpim", "is_group")))


def allowed(worker, source):
    channel = source.get("channel_id")
    team = os.getenv("SLACK_TEAM_ID", "").strip()
    if not team or excluded(channel):
        return False
    record = worker.store.get("ledger_knowledge", source["thread_id"],
        projection={"workspace_id": 1, "channel_id": 1, "thread_ts": 1, "live": 1, "generation": 1})
    if (not record or record.get("workspace_id") != team or record.get("channel_id") != channel
            or record.get("thread_ts") != source.get("thread_ts") or record.get("generation") != source.get("generation")):
        return False
    info = worker.slack.conversations_info(channel=channel)["channel"]
    from .slack_knowledge_import import local_source
    return (info.get("id", channel) == channel and local_source(info, team)
            and public_channel(info, joined=bool(record.get("live"))))
