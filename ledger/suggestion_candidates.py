"""Read-only candidate selection for checkout suggestions. All dates use the shop's local calendar."""
from datetime import date, datetime, time, timedelta, timezone
import json
import re
from zoneinfo import ZoneInfo

import requests
from pymongo.errors import PyMongoError

from .quest_policy import CONTROL, PERSONAL, SENSITIVE
from .sources import object_id, sid

EASTERN = ZoneInfo("America/New_York")
UTC = timezone.utc
FEED = "https://members.manchestermakerspace.org/eventbrite/events.json"
PAGE = 100
CLASS_WORDS = re.compile(r"\b(class|course|workshop|training|intro(?:duction)?|beginner|learn|basics|fundamentals|[1-9]\d{2})\b", re.I)


def pages(src, name, query):
    cursor = None
    while True:
        rows = src.suggestion_page(name, query, cursor, PAGE)
        yield from rows
        if len(rows) < PAGE:
            break
        cursor = rows[-1]["_id"]


def active_query(at):
    return {"merged_at": None, "status": "activeMember", "expirationTime": {"$gt": int(at.timestamp() * 1000)}}


def profile(src, member, at):
    rows = src.suggestion_page("members", {**active_query(at), "_id": object_id(member)}, limit=1)
    return rows[0] if rows else None


def label(value, limit=85):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        return ""
    if CONTROL.search(value) or PERSONAL.search(value) or SENSITIVE.search(value) or re.search(r"[<>{}\r\n]|https?://|@(?:here|channel|everyone)", value, re.I):
        return ""
    return value.strip()


def local_day(value):
    # Mongoid stores its Date type as the calendar label at midnight UTC.
    return value.date() if isinstance(value, datetime) else value if isinstance(value, date) else None


def valid(row, today):
    expiry = local_day(row.get("expires_on"))
    return (not row.get("revoked_at") and not row.get("superseded_by_id") and
            (row.get("expires_on") is None or (expiry and expiry >= today)))


def checkouts(src, member, at):
    return list(pages(src, "tool_checkouts", {"member_id": object_id(member)}))


def triggers(rows, since, at):
    return [sid(r["_id"]) for r in rows if valid(r, at.astimezone(EASTERN).date()) and
            isinstance(r.get("checked_out_at"), datetime) and since < r["checked_out_at"] <= at
            and not r.get("reinstated_from_id")]


def feed(at):
    with requests.get(FEED, params={"max_days": 31, "min_tickets_remaining": 1, "notname": "Open House"},
                      timeout=(2, 5), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError("Class feed unavailable")
        data = bytearray()
        for chunk in response.iter_content(16384):
            data.extend(chunk)
            if len(data) > 2_000_000:
                raise ValueError("Class feed exceeds size limit")
    rows = json.loads(data)
    if not isinstance(rows, list):
        raise ValueError("Invalid class feed")
    classes = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = label(row.get("name"))
        if (row.get("source") != "Eventbrite" or row.get("status") != "live" or not name or not row.get("eventbrite_id")
                or type(row.get("tickets_remaining")) is not int or row["tickets_remaining"] < 1
                or "open house" in name.casefold() or not CLASS_WORDS.search(name + " " + str(row.get("summary") or "")[:400])):
            continue
        try:
            start = datetime.fromisoformat(row["starts_at"])
            if not start.tzinfo or not at < start <= at + timedelta(days=31):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        classes.append({"kind": "class", "id": str(row["eventbrite_id"]), "name": name,
                        "exact_title": row["name"], "date": start.astimezone(EASTERN).date().isoformat()})
    return classes


def attendance(src, member, at):
    from os import environ
    orgs = [o.strip() for o in environ.get("EVENTBRITE_ORGANIZATION_IDS", "").split(",") if o.strip()]
    query = {"member_id": object_id(member), "refunded": {"$ne": True},
             "link_conflict": {"$ne": True}, "invalidated_at": None}
    if orgs:
        query["organization_id"] = {"$in": orgs}
    ids = {}
    for row in pages(src, "eventbrite_attendees", query):
        status = str(row.get("status") or "").casefold()
        if re.search(r"cancel|refund|not attending|deleted|void|unpaid", status):
            continue
        if not row.get("event_id") or not row.get("organization_id"):
            raise ValueError("Unresolved attendee record")
        ids.setdefault(row["organization_id"], set()).add(row["event_id"])
    past, booked = set(), set()
    for org, event_ids in ids.items():
        keys = sorted(event_ids)
        for offset in range(0, len(keys), PAGE):
            batch = keys[offset:offset + PAGE]
            found = set()
            for event in pages(src, "eventbrite_events", {"organization_id": org, "eventbrite_id": {"$in": batch}}):
                found.add(event["eventbrite_id"])
                if event.get("invalidated_at") or event.get("status") in ("canceled", "cancelled", "deleted", "draft"):
                    continue
                if not isinstance(event.get("starts_at"), datetime) or not event.get("name"):
                    raise ValueError("Incomplete class history")
                (past if (event.get("ends_at") or event["starts_at"]) <= at else booked).add(event["name"])
            if set(batch) != found:
                raise ValueError("Missing class history")
    return past, booked


def progression(past, title):
    def series(value):
        first = re.search(r"\w+", value.casefold())
        level = re.search(r"\b([1-9]\d{2})\b", value)
        return (first[0], int(level[0])) if first and level else ("", 0)
    word, level = series(title)
    scores = [2 if level == n + 1 else 1 if level == (n // 100 + 1) * 100 + 1 else 0
              for previous in past for w, n in [series(previous)] if w and w == word]
    return max(scores, default=0)


def terms(value):
    return {w for w in re.findall(r"[^\W\d_]{3,}", value.casefold()) if w not in
            {"the", "with", "for", "and", "shop", "class", "workshop", "your", "tools", "tool"}}


def choices(src, member, rows, anchor_ids, classes, at, interests=()):
    today = at.astimezone(EASTERN).date()
    enabled = {"disabled": {"$ne": True}, "out_of_service": {"$ne": True}}
    shops = {sid(r["_id"]): label(r.get("name")) for r in pages(src, "shops", enabled)}
    tools = {sid(r["_id"]): r for r in pages(src, "tools", enabled) if sid(r.get("shop_id")) in shops and label(r.get("name"))}
    held = {sid(r.get("tool_id")) for r in rows if valid(r, today)}
    current = {sid(r.get("tool_id")) for r in rows if not r.get("revoked_at") and not r.get("superseded_by_id")}
    revoked = {sid(r.get("tool_id")) for r in rows if r.get("revoked_at") and not r.get("superseded_by_id")} - current
    requests_open = list(pages(src, "tool_checkout_requests", {"member_id": object_id(member), "status": "open"}))
    requested = {sid(r["tool_id"]) for r in requests_open if r.get("tool_id")}
    groups = [r["tool_group_id"] for r in requests_open if r.get("tool_group_id")]
    for i in range(0, len(groups), PAGE):
        for group in pages(src, "tool_groups", {"_id": {"$in": groups[i:i + PAGE]}}):
            requested.update(map(str, group.get("included_tool_ids") or []))
    anchors = {sid(r.get("tool_id")) for r in rows if sid(r["_id"]) in anchor_ids} & held
    anchor_shops = {sid(tools[t].get("shop_id")) for t in anchors if t in tools}
    credits = list(pages(src, "volunteer_credits", {"member_id": object_id(member)}))
    reversed_ids = {sid(r.get("reversal_of_id")) for r in credits if r.get("status") == "reversal"}
    tasks = {r["task_id"] for r in credits if r.get("task_id") and r.get("status") == "approved"
             and not r.get("reversed") and sid(r["_id"]) not in reversed_ids}
    volunteer_shops, words = set(), set()
    keys = sorted(tasks, key=str)
    for i in range(0, len(keys), PAGE):
        for task in pages(src, "volunteer_tasks", {"_id": {"$in": keys[i:i + PAGE]}, "status": "completed",
                                                   "claimed_by_id": object_id(member), "verified_by_id": {"$ne": None}}):
            volunteer_shops.add(sid(task.get("shop_id")))
            words.update(terms(label(task.get("title"))))
    for t in held & tools.keys():
        words.update(terms(tools[t]["name"]))
        words.update(terms(shops[sid(tools[t]["shop_id"])]))
    events_open = list(pages(src, "volunteer_events", {"status": "open",
        "attendee_ids": {"$nin": [object_id(member), member]}, "event_date": {
        "$gt": datetime.combine(today, time.min, UTC), "$lte": datetime.combine(today + timedelta(days=31), time.min, UTC)}}))
    if callable(interests):
        relevant = terms("woodworking welding electronics sewing pottery metalworking printing laser cutting carving sanding lathe CNC")
        for name in list(shops.values()) + [t["name"] for t in tools.values()] + [r["name"] for r in classes] + [label(r.get("title")) for r in events_open]:
            relevant.update(terms(name))
        interests = interests(relevant | words)
    for excerpt in interests:
        words.update(terms(excerpt))
    ranked = []
    for key, tool in tools.items():
        prereq = set(map(str, tool.get("prerequisite_ids") or []))
        if key in held | revoked | requested or tool.get("open") or not prereq <= held:
            continue
        shop = sid(tool["shop_id"])
        ranked.append(((-bool(prereq & anchors), -(shop in anchor_shops), -(shop in volunteer_shops),
                        -len(terms(tool["name"] + " " + shops[shop]) & words), tool["name"].casefold(), key),
                       {"kind": "tool", "id": key, "name": label(tool["name"])}))
    result = [v for _, v in sorted(ranked)[:2]]
    stats = {"eligible_tools": len(ranked), "repeat_or_booked": 0, "progressions": 0, "class_history_unavailable": 0}
    if classes:
        try:
            past, booked = attendance(src, member, at)
            eligible = []
            for c in classes:
                if c["date"] <= today.isoformat():
                    continue
                if c["exact_title"] in past | booked:
                    stats["repeat_or_booked"] += 1
                    continue
                score = progression(past, c["name"])
                stats["progressions"] += bool(score)
                eligible.append(((-score, -len(terms(c["name"]) & words), c["date"], c["id"]), c))
            if eligible:
                rank, chosen = min(eligible, key=lambda x: x[0])
                result.append({**{k: v for k, v in chosen.items() if k != "exact_title"}, "followup": rank[0] < 0})
        except (PyMongoError, ValueError, TypeError):
            stats["class_history_unavailable"] = 1
    events = []
    for r in events_open:
        day, shop, name = local_day(r.get("event_date")), sid(r.get("shop_id")), label(r.get("title"))
        prerequisites = set(map(str, r.get("prerequisite_tool_ids") or []))
        if not name or not day or day <= today or (shop and shop not in shops) or not prerequisites <= held:
            continue
        if any(local_day(c.get("expires_on")) and local_day(c["expires_on"]) < day for c in rows
               if valid(c, today) and sid(c.get("tool_id")) in prerequisites):
            continue
        events.append(((-(shop in anchor_shops), -(shop in volunteer_shops), -len(terms(name) & words), day, sid(r["_id"])),
                       {"kind": "volunteer", "id": sid(r["_id"]), "name": name, "date": day.isoformat()}))
    if events:
        result.append(min(events, key=lambda x: x[0])[1])
    return result, stats


def expiration(options, at):
    return min([at + timedelta(days=7)] + [datetime.combine(date.fromisoformat(o["date"]), time.min, EASTERN).astimezone(UTC)
                                           for o in options if "date" in o])
