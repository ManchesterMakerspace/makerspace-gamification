"""Read-only candidate selection for checkout suggestions. All dates use the shop's local calendar."""
from collections import Counter, defaultdict
from dataclasses import dataclass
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
CLASS_EXPIRATION_LEAD = timedelta(hours=8)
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
        if re.search(r"cancel|refund|not attending|deleted|void|unpaid|invalid", status):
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
                if event.get("invalidated_at") or str(event.get("status")).casefold() in ("canceled", "cancelled", "deleted", "draft"):
                    continue
                if not isinstance(event.get("starts_at"), datetime) or not event.get("name"):
                    raise ValueError("Incomplete class history")
                name = event["name"]
                description = name + " " + str(event.get("summary") or "")[:400]
                if "open house" in name.casefold() or not (INTRO_TITLE.search(description) or CLASS_WORDS.search(description)):
                    continue
                (past if (event.get("ends_at") or event["starts_at"]) <= at else booked).add(name)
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


def class_history(src, member, at, stats):
    try:
        return attendance(src, member, at)
    except ConnectionFailure:
        raise  # Back off instead of treating an outage as a change in recommendations.
    except (PyMongoError, ValueError, TypeError):
        stats["class_history_unavailable"] = 1
        return None


def class_choice(src, member, classes, at, words, introductory, stats, history=None):
    if not classes or stats.get("class_history_unavailable"):
        return None
    history = history or class_history(src, member, at, stats)
    if history is None:
        return None
    past, booked = history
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
        option["starts_at"] = start.isoformat()
        if introductory:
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


TOPICS = {
    "woodworking": "wood woodworking woodturning joinery carpentry saw bandsaw planer sanding carving",
    "electronics": "electronics electronic soldering circuits arduino robotics",
    "sewing": "sewing textiles fabric quilting embroidery stitching",
    "metalworking": "metal metalworking welding machining mill milling",
    "digital fabrication": "printing printer printers laser cnc fabrication",
    "ceramics": "pottery ceramics clay kiln",
}


def task_title(value):
    name = label(value)
    if re.search(r"[@\[\]]|\b(?:ignore|instructions?|prompt|system message|contact|email|call|www\.)\b|[.!?](?:\s|$)", name, re.I):
        return ""
    return name


def current_grants(rows, today):
    """The last valid calendar date for each held tool, including overlapping grants."""
    grants = {}
    for row in rows:
        if row.get("tool_id") and valid(row, today):
            key = sid(row["tool_id"])
            end = local_day(row.get("expires_on")) or date.max
            grants[key] = max(grants.get(key, date.min), end)
    return grants


@dataclass(frozen=True)
class Task:
    key: str
    name: str
    needs: frozenset[str]
    reusable: bool
    closes_on: date | None
    reporter: str | None

    def option(self, member, grants, claimed):
        if self.reporter == member or (self.reusable and self.key in claimed) or not self.needs.issubset(grants):
            return None
        result = {"kind": "task", "id": self.key, "name": self.name}
        end = min((grants[key] for key in self.needs), default=date.max)
        close = self.closes_on or date.max
        if end < date.max:
            close = min(close, end + timedelta(days=1))
        if close < date.max:
            result["closes_on"] = close.isoformat()
        return result


def open_tasks(src, today, *, shops=None, ids=None):
    """Check only task-wide restrictions. A member's claim or grants cannot close a task for others."""
    weekday = today.isoweekday() % 7
    weekdays = {None, weekday}
    if weekday in (0, 1):
        weekdays.add(7)
    query = {"parent_task_id": None, "status": {"$in": ["available", "reusable", "repeatable", "recurring"]}}
    if ids is not None:
        query["_id"] = {"$in": [object_id(key) for key in ids]}
    candidates = []
    tickets = set()
    for row in pages(src, "volunteer_tasks", query):
        name, shop, key = task_title(row.get("title")), sid(row.get("shop_id")), sid(row["_id"])
        if not name:
            continue
        if shop and shops is None:
            shops = {sid(r["_id"]) for r in pages(src, "shops", {}) if not r.get("disabled") and not r.get("out_of_service")}
        if shop and shop not in shops:
            continue
        day = row.get("day_of_week") if row["status"] != "available" else None
        if day not in weekdays:
            continue
        # The portal's day 7 includes both Sunday and Monday.
        close = None if day is None else today + timedelta(days=2 if day == 7 and weekday == 0 else 1)
        if row["status"] == "recurring" and row.get("next_available") is not None:
            available = local_day(row["next_available"])
            if not available or available > today:
                continue
        ticket = object_id(row.get("ticket_id"))
        if ticket is not None:
            tickets.add(ticket)
        needs = frozenset(map(str, row.get("prerequisite_tool_ids") or []))
        candidates.append((key, name, needs, row["status"] == "reusable", close, ticket))
    # Resolve repair bounties in pages, including both numeric and BSON ticket IDs.
    reporters = {None: None}
    keys = list(tickets)
    for offset in range(0, len(keys), PAGE):
        query = {"_id": {"$in": keys[offset:offset + PAGE]}, "status": {"$in": ["open", "in_progress", "waiting_for_parts"]}}
        reporters.update((r["_id"], sid(r.get("reporter_id"))) for r in pages(src, "fix_tickets", query))
    return {key: Task(key, name, needs, reusable, close, reporters[ticket])
            for key, name, needs, reusable, close, ticket in candidates if ticket in reporters}


def task_claims(src, members, parents):
    claims = defaultdict(set)
    if parents:
        query = {"claimed_by_id": {"$in": [object_id(m) for m in members]},
                 "parent_task_id": {"$in": [object_id(key) for key in parents]},
                 "status": {"$in": ["claimed", "pending", "completed"]}}
        for row in pages(src, "volunteer_tasks", query):
            claims[sid(row["claimed_by_id"])].add(sid(row["parent_task_id"]))
    return claims


def eligible_tasks(src, member, shops, held, today, words):
    # Callers with just a set of held tools have no known checkout deadline.
    grants = dict.fromkeys(held, date.max) if isinstance(held, (set, frozenset)) else held
    tasks = open_tasks(src, today, shops=shops)
    claimed = task_claims(src, [member], [t.key for t in tasks.values() if t.reusable])[member]
    ranked = []
    for task in tasks.values():
        option = task.option(member, grants, claimed)
        if option:
            rank = (-bool(task.needs), -len(terms(task.name) & words), task.name.casefold(), task.key)
            ranked.append((rank, option))
    return sorted(ranked)


def check_tasks(src, references, today, unavailable=()):
    """Return eligible options by member and newly confirmed task-wide failures."""
    keys = set(references.values()).difference(unavailable)
    if not keys:
        return {}, set()
    tasks = open_tasks(src, today, ids=keys)
    claims = task_claims(src, references, [t.key for t in tasks.values() if t.reusable])
    owners = [object_id(m) for m, key in references.items() if key in tasks and tasks[key].needs]
    rows = defaultdict(list)
    if owners:
        for row in pages(src, "tool_checkouts", {"member_id": {"$in": owners}, "revoked_at": None, "superseded_by_id": None}):
            rows[sid(row["member_id"])].append(row)
    options = {m: tasks[key].option(m, current_grants(rows[m], today), claims[m])
               for m, key in references.items() if key in tasks}
    return options, keys - tasks.keys()


def choices(src, member, rows, anchor_ids, classes, at, interests=(), *, topics=None):
    """Rank verified options. A class loader can defer the public feed query until checkout scope is known."""
    today = at.astimezone(EASTERN).date()
    shop_rows = list(pages(src, "shops", {}))
    shops = {sid(r["_id"]): label(r.get("name")) for r in shop_rows if not r.get("disabled") and not r.get("out_of_service")}
    catalog = {sid(r["_id"]): r for r in pages(src, "tools", {})}
    tools = {key: r for key, r in catalog.items() if not r.get("disabled") and not r.get("out_of_service")
             and sid(r.get("shop_id")) in shops and label(r.get("name"))}
    grants = current_grants(rows, today)
    held = set(grants)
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
    history = class_history(src, member, at, stats)
    beginner = stats["low_experience"] = len(held) < 3 and history is not None and not history[0]
    if history:
        for title in history[0]:
            words.update(terms(title))
    chosen_class = class_choice(src, member, classes, at, words, True, stats, history) if introductory else None
    dates = {"$gt": datetime.combine(today, time.min, UTC)}
    if not introductory:
        dates["$lte"] = datetime.combine(today + timedelta(days=31), time.min, UTC)
    events_open = [] if chosen_class else list(pages(src, "volunteer_events", {"status": "open",
        "attendee_ids": {"$nin": [object_id(member), member]}, "event_date": dates}))
    if callable(interests):
        relevant = terms(" ".join(TOPICS.values()) + " cutting lathe")
        for name in list(shops.values()) + [t["name"] for t in tools.values()] + [r["name"] for r in classes] + [label(r.get("title")) for r in events_open]:
            relevant.update(terms(name))
        interests = interests(relevant | words)
    for excerpt in interests:
        words.update(terms(excerpt))
    if topics is not None:
        topics.extend(topic for topic, keywords in TOPICS.items() if words.intersection(keywords.split()))
    ranked = []
    for key, tool in tools.items():
        prereq = set(map(str, tool.get("prerequisite_ids") or []))
        if key in held | revoked | requested or tool.get("open") or not prereq <= held:
            continue
        shop = sid(tool["shop_id"])
        ranked.append(((-bool(prereq) if beginner else 0, -bool(prereq & anchors), -(shop in anchor_shops), -(shop in volunteer_shops),
                        -len(terms(tool["name"] + " " + shops[shop]) & words), tool["name"].casefold(), key),
                       {"kind": "tool", "id": key, "name": label(tool["name"])}))
    stats["eligible_tools"] = len(ranked)
    if beginner:
        tasks = eligible_tasks(src, member, shops, grants, today, words)
        best = sorted(ranked)[:1] + tasks[:1]
        matching = [opt for rank, opt in best if rank[0]]
        if matching:
            return matching, stats
        if len(best) == 2:
            return [opt for _, opt in best], stats
        # One or both fallback categories missing. Keep introductory opportunities.
        tool_options = [opt for _, opt in best]
        priority = []
    else:
        approver = approver_choice(src, member, held, tools, catalog)
        priority = [approver] if approver else []
        tool_options = [v for _, v in sorted(ranked)[:2 - len(priority)]]
    if not introductory:
        chosen_class = class_choice(src, member, classes, at, words, False, stats, history)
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


def local_midnight(day):
    return datetime.combine(date.fromisoformat(day), time.min, EASTERN).astimezone(UTC)


def expiration(options, at):
    default = at + timedelta(days=7)
    deadlines = [default]
    for opt in options:
        if opt["kind"] == "task" and opt.get("closes_on"):
            deadlines.append(local_midnight(opt["closes_on"]))
        elif opt["kind"] == "class" and "starts_at" in opt:
            start = datetime.fromisoformat(opt["starts_at"]).astimezone(UTC)
            if start < default:
                deadlines.append(start - CLASS_EXPIRATION_LEAD)
        elif "date" in opt:
            deadlines.append(local_midnight(opt["date"]))
    return min(deadlines)
