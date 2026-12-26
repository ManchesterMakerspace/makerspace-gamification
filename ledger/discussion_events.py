"""Public Eventbrite occurrences and open volunteer opportunities, never attendance."""
from datetime import datetime, timedelta, timezone
import os
import re

from pymongo import timeout

from .discussion_reads import PORTAL, READ_ERRORS, _rows, clean, day_label, summary, visible_shops, words
from .sources import sid
from .suggestion_candidates import EASTERN

_CALENDAR = "<https://manchestermakerspace.org/calendar|Check the calendar>"
_CLASS_FILLER = set("""
any available been calendar class classe coming course date did do event eventbrite ever going held
historical history last lesson next offer offered offering past previous previously run running ran
scheduled see seminar session sold take ticket time today tomorrow up upcoming was week weekend when
workshop yet again happening happen ago recently list both future
""".split())
_PAST = re.compile(r"\b(before|previous(?:ly)?|past|ago|history|historical|ever|last|was|ran|did|held|recently)\b", re.I)
_SILENT = r"^\s*silent reminder\s*$"


def _utc(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _silent(sources, events):
    suppressed = {r["_id"] for r in events if re.fullmatch(_SILENT, r.get("venue_label") or "", re.I)}
    calendar = os.getenv("GOOGLE_EVENTS_CALENDAR_ID", "").strip()
    if calendar and events:
        # GoogleEvent.visible links by Eventbrite's BSON document ID, not the provider ID.
        query = {"calendar_id": calendar, "removed": False, "portal_state": {"$in": [None, "published"]},
                 "status": {"$ne": "cancelled"}, "venue_label": {"$regex": _SILENT, "$options": "i"},
                 "eventbrite_event_id": {"$in": [row["_id"] for row in events]}}
        suppressed.update(row["eventbrite_event_id"] for row in _rows(sources, "reminders", query))
    return {r["eventbrite_id"] for r in events if r["_id"] in suppressed}


def classes(sources, text, at):
    history = bool(_PAST.search(text))
    terms = words(text) - _CLASS_FILLER
    if history and re.search(r"\b(?:current|upcoming|future|next)\b", text, re.I):
        upcoming = _occurrences(sources, terms, at, False)
        past = _occurrences(sources, terms, at, True)
        return {"public": upcoming.removesuffix(_CALENDAR) + past}
    return {"public": _occurrences(sources, terms, at, history)}


def _occurrences(sources, terms, at, history):
    query = {"listed": True, "invalidated_at": None, "restricted": {"$ne": True},
             "series_parent": {"$ne": True}, "status": {"$in": ["live", "started", "ended", "completed"]}}
    if history:
        query["starts_at"] = {"$lt": at}
    else:
        query["$or"] = [{"starts_at": {"$gte": at}}, {"starts_at": {"$lt": at}, "ends_at": {"$gt": at}}]
    organizations = [o.strip() for o in os.getenv("EVENTBRITE_ORGANIZATION_IDS", "").split(",") if o.strip()]
    if organizations:
        query["organization_id"] = {"$in": organizations}
    if terms:
        query["name"] = {"$regex": "|".join(re.escape(t) for t in sorted(terms)[:12]), "$options": "i"}
    rows = _rows(sources, "classes", query, order="starts_at", direction=-1 if history else 1, complete=False)
    seen = _silent(sources, rows)
    lines = []
    for row in rows:
        name, identifier = clean(row.get("name")), row.get("eventbrite_id")
        if not identifier or identifier in seen or not name or not terms.issubset(words(name)):
            continue
        start, end = _utc(row.get("starts_at")), _utc(row.get("ends_at"))
        if not start or (end and end <= start):
            continue
        if history:
            if end and end > at:
                continue
            status = "Past listing"
        elif start <= at and end and end > at and row["status"] in ("live", "started"):
            status = "In progress"
        elif row["status"] == "live":
            status = "Upcoming" + (" (sold out)" if row.get("tickets_remaining") == 0 else "")
        else:
            continue
        lines.append(f"• {name} — {status} · {start.astimezone(EASTERN):%b %d, %Y %I:%M %p} ET")
        seen.add(identifier)
    note = "I couldn't verify a past listing. Class history may be incomplete." if history else (
        "I couldn't verify a matching upcoming class.")
    return summary(lines, _CALENDAR, note)


_VOLUNTEER_FILLER = set("""
any available availability bounty bountie event hand help helping lend list opportunity opportunitie
out task today tomorrow volunteer volunteering week weekend work
""".split())


def _tasks(sources, today, scope):
    weekday = today.isoweekday() % 7
    days = [weekday, 7] if weekday in (0, 1) else [weekday]
    query = {**scope, "parent_task_id": None, "$and": [
        {"$or": [{"status": {"$in": ["available", "reusable", "repeatable"]}},
                 {"status": "recurring", "next_available": None},
                 {"status": "recurring", "next_available": {"$lte": today}}]},
        {"$or": [{"status": "available"}, {"day_of_week": {"$in": [None, *days]}}]}]}
    tasks = _rows(sources, "tasks", query)
    tickets = [t["ticket_id"] for t in tasks if t.get("ticket_id") is not None]
    active = set()
    if tickets:
        ticket_query = {"_id": {"$in": tickets}, "status": {"$in": ["open", "in_progress", "waiting_for_parts"]}}
        try:
            with timeout(0.35):
                active = {sid(row["_id"]) for row in _rows(sources, "tickets", ticket_query)}
        except READ_ERRORS:
            return [t for t in tasks if t.get("ticket_id") is None], "linked tasks"
    return [t for t in tasks if t.get("ticket_id") is None or sid(t["ticket_id"]) in active], None


def volunteer(sources, text, at):
    today, shops = day_label(at), visible_shops(sources)
    terms = words(text) - _VOLUNTEER_FILLER
    scope = {"shop_id": {"$in": [None, *shops]}}
    tomorrow = bool(re.search(r"\btomorrow\b", text, re.I))
    if tomorrow:
        today += timedelta(days=1)
    try:
        with timeout(0.65):
            tasks, missing = _tasks(sources, today, scope)
    except READ_ERRORS:
        tasks, missing = [], "tasks"
    dates = {"$gte": today}
    if re.search(r"\bthis week\b", text, re.I):
        dates["$lt"] = today + timedelta(days=7 - today.weekday())
    elif tomorrow or re.search(r"\btoday\b", text, re.I):
        dates["$lt"] = today + timedelta(days=1)
    try:
        events = _rows(sources, "events", {**scope, "status": "open",
            "$or": [{"event_date": dates}] + ([] if tomorrow else [{"event_date": None}])})
    except READ_ERRORS:
        events, missing = [], "tasks and events" if missing else "events"
    listings = {"Task": [], "Event": []}
    for kind, records in (("Task", tasks), ("Event", events)):
        for row in records:
            title, shop = clean(row.get("title")), shops.get(row.get("shop_id"))
            if not title or (terms and not terms & words(f"{title} {shop or ''}")):
                continue
            suffix = f" ({shop})" if shop else ""
            if kind == "Event":
                date = row.get("event_date")
                suffix += f" · {date:%b %d, %Y}" if date else " · undated"
            listings[kind].append(f"• {kind} — {title}{suffix}")
    # Give both kinds space even when either list fills the reply.
    tasks, events = listings["Task"], listings["Event"]
    lines = tasks[:4] + events[:4] + tasks[4:] + events[4:]
    link = f"Open opportunities only. Check claim eligibility with `/volunteer` or in <{PORTAL}/workshops|Workshops>."
    if missing:
        link = f"I couldn't verify all {missing}. {link}"
    return {"public": summary(lines, link, "I couldn't verify matching open volunteer work.")}
