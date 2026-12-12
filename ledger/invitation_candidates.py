"""Read-only selection for scheduled invitations. Never use channel text or inference."""
from collections import Counter
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from slack_sdk.errors import SlackApiError

from . import invitation_history as history, invitation_notices as notices, suggestion_history as refs
from .engagement import enabled
from .ineligible import is_ineligible_slack_id
from .sources import object_id, sid

PAGE = 100


def _source_rows(src, name, query, fields):
    cursor = None
    while True:
        condition = {"$and": [query, {"_id": {"$gt": cursor}}]} if cursor is not None else query
        page = src.bounded(name, condition, fields, PAGE)
        yield from page
        if len(page) < PAGE:
            return
        cursor = page[-1]["_id"]


def _positive(value):
    try:
        amount = Decimal(str(value))
        return amount.is_finite() and amount > 0
    except InvalidOperation:
        return False


def volunteer_dates(src, members, at):
    """An offset anywhere in the ledger invalidates its original credit."""
    query = {"member_id": {"$in": members}, "status": "approved", "reversed": {"$ne": True},
             "created_at": {"$gt": at - timedelta(days=90), "$lte": at}}
    fields = ["member_id", "task_id", "credit_value", "created_at", "reversal_of_id"]
    credits = [r for r in _source_rows(src, "volunteer_credits", query, fields)
               if not r.get("reversal_of_id") and _positive(r.get("credit_value"))]
    dates = {}
    for offset in range(0, len(credits), PAGE):
        batch = credits[offset:offset + PAGE]
        # Reversals are indexed by member, independently of the original credit date.
        reversed_ids = {r.get("reversal_of_id") for r in _source_rows(src, "volunteer_credits",
            {"member_id": {"$in": members}, "status": "reversal", "reversal_of_id": {"$in": [r["_id"] for r in batch]}},
            ["reversal_of_id"])}
        tasks = src.by_ids("volunteer_tasks", [r["task_id"] for r in batch if r.get("task_id")],
                           ["status", "claimed_by_id", "verified_by_id"])
        for r in batch:
            if r["_id"] in reversed_ids:
                continue
            if r.get("task_id"):
                task = tasks.get(sid(r["task_id"]), {})
                if (task.get("status") != "completed" or task.get("claimed_by_id") != r["member_id"]
                        or not task.get("verified_by_id")):
                    continue
            member = sid(r["member_id"])
            dates[member] = max(dates.get(member, r["created_at"]), r["created_at"])
    return dates


def _still_visible(slack, row, at):
    channel, ts = row["channel"], row["ts"]
    args = dict(channel=channel, oldest=ts, latest=ts, inclusive=True, limit=2)
    try:
        response = (slack.conversations_replies(ts=row["thread"], **args)
                    if row.get("thread") and row["thread"] != ts else slack.conversations_history(**args))
    except SlackApiError as exc:
        if exc.response.get("error") in refs.UNREADABLE | {"message_not_found", "missing_scope"}:
            return False
        raise
    return any(msg.get("ts") == ts and msg.get("user") == row["slack_id"] and refs.ref(channel, msg, at)
               for msg in response.get("messages", []))


def conversation(worker, member, uid, at, channels, *, verify):
    if not channels:
        return False
    query = {"kind": "suggestion_ref", "slack_id": uid, "channel": {"$in": list(channels)},
             "expires_at": {"$gt": at}, "at": {"$gt": at - timedelta(days=30), "$lte": at}}
    changes = None
    for row in history.pages(worker.store, "ledger_context", query, ["at", "ts", "slack_id", "channel", "thread"]):
        if not notices.disclosed(worker.store, row["channel"], row["at"]):
            continue
        if changes is None:
            changes = refs.preference_history(worker.store, member, at)
        if refs.allowed_at(changes, row["at"]) and (not verify or _still_visible(worker.slack, row, at)):
            return True
    return False


def human(slack, uid):
    try:
        user = slack.users_info(user=uid)["user"]
    except SlackApiError as exc:
        if exc.response.get("error") == "user_not_found":
            return False
        raise
    return (user.get("id") == uid and uid != "USLACKBOT" and user.get("is_bot") is False
            and user.get("deleted") is False and not user.get("is_app_user"))


def priority(candidate, evening):
    months, spoke = -candidate["months"], -int(candidate["spoke"])
    first = (spoke, months) if evening else (months, spoke)
    return (*first, -candidate["credit"], candidate["member"])


def _exclude(ledger, person, uid, at, *, own=False):
    member = sid(person["_id"])
    expiry = person.get("expirationTime")
    if (person.get("status") != "activeMember" or not isinstance(expiry, (int, float))
            or not expiry > at.timestamp() * 1000):
        return "inactive"
    if person.get("role") != "member":
        return "role"
    if not uid or uid == "USLACKBOT" or is_ineligible_slack_id(uid):
        return "identity"
    if not ledger.preference_profile(member).get("preferences", {}).get("observation", True):
        return "observation_disabled"
    return history.exclusion(ledger.store, member, uid, own=own)


def available_channels(worker):
    if not enabled("OBSERVATION"):
        return set()
    return {channel for channel in notices.approved()
            if (worker.store.get("ledger_catalog", notices.key(channel)) or {}).get("state") == "sent"
            and notices.joined(worker.slack, channel)}


def scan(worker, at, *, verify=False):
    """Rank possible references cheaply. Check message existence and human identity at dispatch."""
    result, counts, after = [], Counter(), None
    src = worker.ledger.sources
    channels = available_channels(worker)
    while True:
        people = src.invitation_members({"_id": {"$gt": after}} if after is not None else {}, PAGE)
        links = src.slack_ids([r["_id"] for r in people])
        eligible = []
        for person in people:
            uid = links.get(sid(person["_id"]))
            reason = _exclude(worker.ledger, person, uid, at)
            if reason:
                counts[reason] += 1
            else:
                eligible.append((person, uid))
        dates = volunteer_dates(src, [person["_id"] for person, _ in eligible], at) if eligible else {}
        for person, uid in eligible:
            member = sid(person["_id"])
            spoke = conversation(worker, member, uid, at, channels, verify=verify)
            credit = dates.get(member)
            if not spoke and not credit:
                counts["no_activity"] += 1
                continue
            if verify and not human(worker.slack, uid):
                counts["identity"] += 1
                continue
            months = person.get("continuous_paid_membership_months")
            result.append({"member": member, "uid": uid, "spoke": spoke,
                           "months": months if type(months) is int and months >= 0 else 0,
                           "credit": credit.timestamp() if credit else 0})
        if len(people) < PAGE:
            return result, counts
        after = people[-1]["_id"]


def refresh(worker, candidate, at, *, own=False):
    member, uid = candidate["member"], candidate["uid"]
    src = worker.ledger.sources
    current = src.invitation_members({"_id": object_id(member)}, 1)
    if not current or src.slack_id(member) != uid or _exclude(worker.ledger, current[0], uid, at, own=own):
        return None
    if not human(worker.slack, uid):
        return None
    credit = volunteer_dates(src, [object_id(member)], at).get(member)
    spoke = (candidate["spoke"] and conversation(worker, member, uid, at, available_channels(worker), verify=True))
    if spoke or credit:
        months = current[0].get("continuous_paid_membership_months")
        return {**candidate, "spoke": spoke, "credit": credit.timestamp() if credit else 0,
                "months": months if type(months) is int and months >= 0 else 0}


def dry_run(worker, at):
    candidates, exclusions = scan(worker, at, verify=True)
    available = {}
    remaining = list(candidates)
    for label, evening in (("10:24", False), ("18:06", True)):
        available[label] = bool(remaining)
        if remaining:
            remaining.remove(min(remaining, key=lambda c: priority(c, evening)))
    return {"eligible": len(candidates), "exclusions": dict(exclusions),
            "with_slack_activity": sum(c["spoke"] for c in candidates),
            "with_volunteering": sum(bool(c["credit"]) for c in candidates),
            "projected_slots": available, "time_zone": "America/New_York"}
