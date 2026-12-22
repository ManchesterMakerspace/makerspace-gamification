"""Read-only candidate selection for checkout suggestions. All dates use the shop's local calendar."""
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
import re
from zoneinfo import ZoneInfo

import requests
from pymongo.errors import ConnectionFailure, PyMongoError

from .quest_policy import CONTROL, PERSONAL, SENSITIVE
from .sources import facilities_shop_id, object_id, sid

EASTERN = ZoneInfo("America/New_York")
UTC = timezone.utc
FEED = "https://members.manchestermakerspace.org/eventbrite/events.json"
MIN_CLASS_TICKETS = 2
MIN_CLASS_NOTICE = timedelta(hours=48)
PAGE = 100
LOG = logging.getLogger(__name__)
INTRO_TITLE = re.compile(r"(?<!\d)101(?!\d)|intro", re.I)
CLASS_WORDS = re.compile(r"\b(class|course|workshop|training|beginner|learn|basics|fundamentals|[1-9]\d{2})\b", re.I)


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


def public_events(params):
    # The portal allows longer HTTP caching than the worker's 15-minute inventory window.
    with requests.get(FEED, params=params, headers={"Cache-Control": "no-cache"},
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
    return rows


def introductory_listings(params):
    for name in ("101", "intro"):
        try:
            yield from public_events({**params, "name": name})
        except (requests.RequestException, OSError, ValueError) as exc:
            LOG.warning("suggestion_class_search unavailable filter=%s error=%s", name, type(exc).__name__)


def eligible_class_start(row, at):
    tickets = row.get("tickets_remaining")
    if type(tickets) is not int or tickets < MIN_CLASS_TICKETS:
        return None
    try:
        start = datetime.fromisoformat(row["starts_at"])
        if start.tzinfo is None:
            return None
        start = start.astimezone(UTC)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return start if start - at.astimezone(UTC) >= MIN_CLASS_NOTICE else None


def feed(at, introductory=False):
    params = {"max_days": 31, "min_tickets_remaining": MIN_CLASS_TICKETS, "notname": "Open House"}
    if introductory:
        # The portal requires a day count. Restrict the all-future queries by title on the server.
        params["max_days"] = (date.max - at.date()).days
        rows = introductory_listings(params)
    else:
        rows = public_events(params)
    classes = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = label(row.get("name"))
        if (row.get("source") != "Eventbrite" or row.get("status") != "live" or not name or not row.get("eventbrite_id")
                or "open house" in name.casefold()):
            continue
        if introductory and not INTRO_TITLE.search(name):
            continue
        description = name + " " + str(row.get("summary") or "")[:400]
        if not INTRO_TITLE.search(description) and not CLASS_WORDS.search(description):
            continue
        start = eligible_class_start(row, at)
        if start is None or (not introductory and start > at + timedelta(days=31)):
            continue
        key = str(row["eventbrite_id"])
        classes[key] = {"kind": "class", "id": key, "name": name, "exact_title": row["name"],
                        "date": start.astimezone(EASTERN).date().isoformat(), "starts_at": start.isoformat(),
                        "tickets_remaining": row["tickets_remaining"]}
    return list(classes.values())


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


def approver_choice(src, member, held, tools, catalog):
    eligible = {key for key in held & tools.keys() if not tools[key].get("open")}
    if not eligible:
        return None
    assignments = list(pages(src, "checkout_approvers", {"member_id": object_id(member)}))
    approved = {sid(tool) for row in assignments for tool in row.get("tool_ids") or []}
    assigned_shops = {sid(catalog[key]["shop_id"]) for key in approved & catalog.keys()
                      if not catalog[key].get("disabled") and catalog[key].get("shop_id")}
    eligible -= approved
    if not assigned_shops or not eligible:
        return None
    person = src.members_by_id([member], ["role", "resource_manager_shop_ids"]).get(sid(member))
    if not person or person.get("role") in ("admin", "board_member"):
        return None
    covered = {sid(shop) for row in assignments for shop in row.get("shop_ids") or []}
    if person.get("role") == "resource_manager":
        covered.update(map(str, person.get("resource_manager_shop_ids") or []))
    eligible_shops = assigned_shops - covered
    targets = [tools[key]["_id"] for key in eligible if sid(tools[key]["shop_id"]) in eligible_shops]
    if not targets:
        return None
    request_filter = {"status": "open", "tool_id": {"$in": targets}, "tool_group_id": None}
    demand = Counter(sid(row["tool_id"]) for row in pages(src, "tool_checkout_requests", request_filter))
    if not demand:
        return None
    for row in pages(src, "checkout_approver_requests", {**request_filter, "member_id": object_id(member)}):
        demand.pop(sid(row["tool_id"]), None)
    if not demand:
        return None
    key = min(demand, key=lambda k: (-demand[k], tools[k]["name"].casefold(), k))
    return {"kind": "approver", "id": key, "name": label(tools[key]["name"])}


def class_choice(src, member, classes, at, words, introductory, stats):
    if not classes:
        return None
    try:
        past, booked = attendance(src, member, at)
    except ConnectionFailure:
        raise  # Back off instead of treating an outage as a change in recommendations.
    except (PyMongoError, ValueError, TypeError):
        stats["class_history_unavailable"] = 1
        return None
    eligible = []
    for c in classes:
        # A cached listing can cross the 48-hour cutoff between paragraph generations.
        start = eligible_class_start(c, at)
        if start is None or (introductory and not INTRO_TITLE.search(c["name"])):
            continue
        if c["exact_title"] in past or c["exact_title"] in booked:
            stats["repeat_or_booked"] += 1
            continue
        option = {k: c[k] for k in ("kind", "id", "name", "date")}
        if introductory:
            option["starts_at"] = c["starts_at"]
            if c["tickets_remaining"] == 2:
                option["selling_fast"] = True
            rank = (start, c["id"])
        else:
            score = progression(past, c["name"])
            stats["progressions"] += bool(score)
            option["followup"] = score > 0
            rank = (-score, -len(terms(c["name"]) & words), c["date"], c["id"])
        eligible.append((rank, option))
    return min(eligible, key=lambda item: item[0])[1] if eligible else None


def choices(src, member, rows, anchor_ids, classes, at, interests=()):
    """Rank verified options. A class loader can defer the public feed query until checkout scope is known."""
    today = at.astimezone(EASTERN).date()
    shop_rows = list(pages(src, "shops", {}))
    shops = {sid(r["_id"]): label(r.get("name")) for r in shop_rows if not r.get("disabled") and not r.get("out_of_service")}
    catalog = {sid(r["_id"]): r for r in pages(src, "tools", {})}
    tools = {key: r for key, r in catalog.items() if not r.get("disabled") and not r.get("out_of_service")
             and sid(r.get("shop_id")) in shops and label(r.get("name"))}
    held = {sid(r.get("tool_id")) for r in rows if valid(r, today)}
    facilities = facilities_shop_id(shop_rows)
    introductory = not held or (facilities is not None and
                                all(sid(catalog.get(key, {}).get("shop_id")) == facilities for key in held))
    if callable(classes):
        classes = classes(introductory)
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
    stats = {"eligible_tools": 0, "repeat_or_booked": 0, "progressions": 0, "class_history_unavailable": 0}
    chosen_class = class_choice(src, member, classes, at, words, True, stats) if introductory else None
    dates = {"$gt": datetime.combine(today, time.min, UTC)}
    if not introductory:
        dates["$lte"] = datetime.combine(today + timedelta(days=31), time.min, UTC)
    events_open = [] if chosen_class else list(pages(src, "volunteer_events", {"status": "open",
        "attendee_ids": {"$nin": [object_id(member), member]}, "event_date": dates}))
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
    approver = approver_choice(src, member, held, tools, catalog)
    priority = [approver] if approver else []
    tool_options = [v for _, v in sorted(ranked)[:2 - len(priority)]]
    stats["eligible_tools"] = len(ranked)
    if not introductory:
        chosen_class = class_choice(src, member, classes, at, words, False, stats)
    opportunities = [chosen_class] if chosen_class else []
    events = []
    for r in events_open:
        day, shop, name = local_day(r.get("event_date")), sid(r.get("shop_id")), label(r.get("title"))
        prerequisites = set(map(str, r.get("prerequisite_tool_ids") or []))
        if not name or not day or day <= today or (shop and shop not in shops) or not prerequisites <= held:
            continue
        if prerequisites and not prerequisites <= {sid(c.get("tool_id")) for c in rows if valid(c, day)}:
            continue
        rank = (day, sid(r["_id"])) if introductory else (
            -(shop in anchor_shops), -(shop in volunteer_shops), -len(terms(name) & words), day, sid(r["_id"]))
        events.append((rank,
                       {"kind": "volunteer", "id": sid(r["_id"]), "name": name, "date": day.isoformat()}))
    if events:
        opportunities.append(min(events, key=lambda x: x[0])[1])
    return priority + (opportunities + tool_options if introductory else tool_options + opportunities), stats


def expiration(options, at):
    deadlines = [at + timedelta(days=7)]
    for opt in options:
        if "starts_at" in opt:
            deadlines.append(datetime.fromisoformat(opt["starts_at"]))
        elif "date" in opt:
            deadlines.append(datetime.combine(date.fromisoformat(opt["date"]), time.min, EASTERN).astimezone(UTC))
    return min(deadlines)
