"""Index short-lived message addresses, never channel bodies. Fetch the author's current text at use."""
from datetime import datetime, timedelta, timezone
from html import unescape
import hashlib
import logging
import re
import time

from pymongo.errors import ConnectionFailure, PyMongoError
from slack_sdk.errors import SlackApiError, SlackRequestError

from .engagement import enabled
from .quest_generation import SlackHistory, QuestGenerationError
from .quest_policy import CONTROL, sanitize
from .storage import enqueue, now
from .suggestion_candidates import profile, terms

LOG = logging.getLogger(__name__)
ERRORS = (PyMongoError, SlackApiError, SlackRequestError, QuestGenerationError, OSError, ValueError, TypeError, KeyError)
UNREADABLE = {"thread_not_found", "channel_not_found", "not_in_channel", "no_permission", "access_denied"}
UTC = timezone.utc
PRIVATE_DETAIL = re.compile(r"\b(?:diagnos\w*|medical|prescription|home address|lives? at|date of birth|"
                            r"social security|salary|paycheck|debit card|phone number)\b", re.I)


def key(*parts):
    return hashlib.sha256("\n".join(map(str, parts)).encode()).hexdigest()


def stamp(ts):
    try:
        return datetime.fromtimestamp(float(ts), UTC)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def enqueue_page(store, run, method="channels", channel="", thread="", cursor=""):
    payload = dict(run=run, method=method, channel=channel, thread=thread, cursor=cursor)
    job_id = "suggestion-history:" + key(*payload.values())
    if store.get("ledger_outbox", job_id):
        return 0
    enqueue(store, "ledger_outbox", job_id, "suggestion_history", payload)
    return 1


def ref(channel, msg, clock):
    ts, uid = msg.get("ts"), msg.get("user")
    at = stamp(ts)
    if (msg.get("type", "message") != "message" or msg.get("subtype") or msg.get("bot_id") or msg.get("app_id") or msg.get("bot_profile")
            or not isinstance(uid, str) or not re.fullmatch(r"[UW][A-Z0-9]+", uid) or uid == "USLACKBOT"
            or not at or not clock - timedelta(days=30) < at <= clock):
        return None
    return {"_id": "suggestion-ref:" + key(channel, ts), "kind": "suggestion_ref", "slack_id": uid,
            "channel": channel, "ts": ts, "thread": msg.get("thread_ts"), "at": at, "expires_at": at + timedelta(days=30)}


def live_event(ledger, event):
    # Bounds for old-parent threads are supplemented by incoming channel replies.
    if (enabled("OBSERVATION") and event.get("type") == "message" and event.get("channel_type") in ("channel", "group")
            and event.get("channel") and not event["channel"].startswith("D")):
        row = ref(event["channel"], event, now())
        if row and not (ledger.store.get("ledger_catalog", "control") or {}).get("paused"):
            try:
                if eligible_refs(ledger, [row], now()):
                    ledger.store.put("ledger_context", row)
            except PyMongoError:
                LOG.warning("Suggestion reply index unavailable")


def index_page(worker, job):
    if job.get("indexed") or not enabled("OBSERVATION"):
        return
    p, clock = job["payload"], now()
    method, channel, thread = p["method"], p["channel"], p["thread"]
    args = {"limit": 100, "cursor": p["cursor"]}
    next_pages, docs = [], []
    readable = True
    try:
        if method == "channels":
            response = worker.slack.conversations_list(types="public_channel,private_channel", **args)
            for item in response["channels"]:
                if item.get("is_member") is True and not (item.get("is_im") or item.get("is_mpim")):
                    next_pages.append(("history", item["id"], "", ""))
        else:
            oldest = (clock - timedelta(days=30)).timestamp()
            if method == "thread":
                response = worker.slack.conversations_replies(channel=channel, ts=thread, oldest=str(oldest), **args)
            else:
                # On the first sweep of a channel, older roots may have recent replies.
                # Later sweeps recover new roots; incoming replies also record their parent.
                baseline = worker.store.get("ledger_catalog", "suggestion-indexed:" + channel)
                response = worker.slack.conversations_history(channel=channel, oldest=str(oldest) if baseline else "0", **args)
            for msg in response["messages"]:
                row = ref(channel, msg, clock)
                if row:
                    docs.append(row)
                if method == "history" and msg.get("reply_count") and float(msg.get("latest_reply") or msg["ts"]) >= oldest:
                    next_pages.append(("thread", channel, msg["ts"], ""))
        cursor = response.get("response_metadata", {}).get("next_cursor", "")
        if cursor:
            if cursor == p["cursor"]:
                raise ValueError("Repeated Slack cursor")
            next_pages.append((method, channel, thread, cursor))
        elif response.get("has_more") or response.get("is_limited"):
            raise ValueError("Incomplete Slack history")
    except SlackApiError as exc:
        if method == "channels" or exc.response.get("error") not in UNREADABLE:
            raise
        # A deleted thread or departed channel must not strand the rest of the sweep.
        readable, cursor = False, ""
    except ERRORS as exc:
        LOG.warning("suggestion_history incomplete method=%s error=%s", method, type(exc).__name__)
        raise

    docs = eligible_refs(worker.ledger, docs, clock)
    def commit(s):
        job_row = s.get("ledger_outbox", job["_id"])
        if job_row.get("indexed") or job_row.get("lease") != job.get("lease"):
            return
        job_row.update(indexed=True, payload={"run": p["run"]})
        s.put("ledger_outbox", job_row)
        s.put_many("ledger_context", docs)
        tracker = s.get("ledger_catalog", "suggestion-history:" + p["run"])
        added = sum(enqueue_page(s, p["run"], *page) for page in next_pages)
        if tracker:
            tracker["remaining"] += added - 1
            s.put("ledger_catalog", tracker)
            if not tracker["remaining"]:
                # The first history sweep may finish after the nightly checkout scan.
                enqueue(s, "ledger_outbox", "suggestion-recheck:" + p["run"],
                        "suggestion_recheck", {"run": p["run"]})
        if readable and method == "history" and not cursor:
            s.put("ledger_catalog", {"_id": "suggestion-indexed:" + channel, "at": clock})
    worker.store.atomic(commit)


def allowed_at(changes, at):
    return next((r.get("preferences", {}).get("observation", True) for r in changes if r["at"] <= at), True)


def history_allowed(ledger, member):
    return (enabled("OBSERVATION") and ledger.preference_profile(member).get("preferences", {}).get("observation", True)
            and not ledger.is_ineligible(member))


def preference_history(store, member, clock):
    start = clock - timedelta(days=30)
    filters = {"kind": "preferences", "member_id": member}
    order = [("at", -1), ("_id", -1)]
    return (store.select("ledger_evidence", {**filters, "at": {"$gte": start}}, sort=order)
            + store.select("ledger_evidence", {**filters, "at": {"$lt": start}}, sort=order, limit=1))


def eligible_refs(ledger, rows, clock):
    # Only retain an address for a uniquely linked, eligible member and an
    # observation-enabled period. Recheck both conditions when reading the body.
    authors, result = {}, []
    for row in rows:
        uid = row["slack_id"]
        if uid not in authors:
            identity = ledger.sources.identity(uid)
            member = str(identity["_id"]) if identity else None
            authors[uid] = (preference_history(ledger.store, member, clock) if member and
                            profile(ledger.sources, member, clock) and history_allowed(ledger, member) else None)
        changes = authors[uid]
        if changes is not None and allowed_at(changes, row["at"]):
            result.append(row)
    return result


def names_for_redaction(worker):
    cached = getattr(worker, "_suggestion_names", None)
    if cached and time.monotonic() < cached[0]:
        return cached[1]
    names = SlackHistory(worker.slack).directory()
    rows = worker.ledger.sources.bounded("members", {"merged_at": None}, ["firstname", "lastname"], 5001)
    if len(rows) > 5000:
        raise ValueError("Incomplete redaction directory")
    for row in rows:
        names.update(str(row.get(k) or "").strip() for k in ("firstname", "lastname"))
    names.update(part for name in list(names) for part in name.split())
    worker._suggestion_names = (time.monotonic() + 300, names)
    return names


def _excerpts(worker, member, clock, relevant):
    ledger = worker.ledger
    if not history_allowed(ledger, member):
        return []
    uid = ledger.sources.slack_id(member)
    if not uid:
        return []
    refs = worker.store.select("ledger_context", {"kind": "suggestion_ref", "slack_id": uid,
        "expires_at": {"$gt": clock}}, sort=[("at", -1)], limit=32)
    if not refs:
        return []
    changes = preference_history(worker.store, member, clock)
    channels, result = {}, []
    user = worker.slack.users_info(user=uid)["user"]
    if user.get("id") != uid or user.get("is_bot") or user.get("deleted") or user.get("is_app_user"):
        return []
    for row in refs:
        if not allowed_at(changes, row["at"]):
            continue
        channel, ts = row["channel"], row["ts"]
        if channel not in channels:
            try:
                info = worker.slack.conversations_info(channel=channel)["channel"]
            except SlackApiError as exc:
                if exc.response.get("error") not in UNREADABLE:
                    raise
                info = {}
            channels[channel] = info.get("is_member") is True and not (info.get("is_im") or info.get("is_mpim") or channel.startswith("D"))
        if not channels[channel]:
            continue
        kwargs = dict(channel=channel, oldest=ts, latest=ts, inclusive=True, limit=2)
        try:
            response = (worker.slack.conversations_replies(ts=row["thread"], **kwargs)
                        if row.get("thread") and row["thread"] != ts else worker.slack.conversations_history(**kwargs))
        except SlackApiError as exc:
            if exc.response.get("error") not in UNREADABLE:
                raise
            continue
        for msg in response.get("messages", []):
            if msg.get("ts") != ts or msg.get("user") != uid or msg.get("subtype") or msg.get("bot_id") or msg.get("app_id"):
                continue
            text = unescape(msg.get("text", "")).strip()
            edit = msg.get("edited") or {}
            edited = stamp(edit.get("ts"))
            if edit and (edit.get("user", uid) != uid or not edited or not allowed_at(changes, edited)):
                continue
            if not sanitize(text) or CONTROL.search(text) or PRIVATE_DETAIL.search(text) or not terms(text) & relevant:
                continue
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
                if not sentence.lstrip().startswith((">", "```")) and terms(sentence) & relevant:
                    cleaned = sanitize(sentence, names_for_redaction(worker))
                    if cleaned and terms(cleaned[:240]) & relevant:
                        result.append(cleaned[:240])
                        break
        if len(result) >= 5:
            break
    return result


def excerpts(worker, member, clock, relevant):
    try:
        return _excerpts(worker, member, clock, relevant)
    except ConnectionFailure:
        raise  # Let the suggestions worker back off before doing more source reads.
    except ERRORS as exc:
        LOG.warning("suggestion_excerpts incomplete error=%s", type(exc).__name__)
        return []
