"""Narrow, bounded source reads reserved for deterministic discussion answers."""
from datetime import datetime, timezone
import re

from pymongo.errors import PyMongoError

from .sources import MemorySources, object_id, sid
from .storage import matches, project
from .suggestion_candidates import EASTERN, label

PORTAL = "https://members.manchestermakerspace.org"
READ_ERRORS = (PyMongoError, OSError)
_FEE_FIELDS = " ".join("duration_fees." + k for k in ("invoice_option_id", "minimum_hours", "maximum_hours", "full_day"))
_VIEWS = {
    "shops": ("shops", "_id name"),
    "shop": ("shops", "floor_name out_of_service"),
    "tools": ("tools", "_id shop_id name"),
    "tool": ("tools", "_id shop_id name wiki_url checkout_training_plan_url location_id open reservable out_of_service allow_pending "
             "prerequisite_ids reservation_prerequisite_tool_ids reservation_requires_approval"),
    "location": ("locations", "floor_name"),
    "member": ("members", "status role"),
    "checkouts": ("tool_checkouts", "tool_id expires_on revoked_at superseded_by_id"),
    "requests": ("tool_checkout_requests", "tool_id"),
    "fees": ("invoice_options", "_id name amount"),
    "shop_fees": ("shops", "_id " + _FEE_FIELDS),
    "tool_fees": ("tools", "name shop_id " + _FEE_FIELDS),
    "types": ("rental_types", "_id display_name invoice_option_id"),
    "prices": ("invoice_options", "_id amount quantity"),
    "spots": ("rental_spots", "number parent_number rental_type_id requires_approval"),
    "children": ("rental_spots", "number parent_number"),
    "holds": ("rentals", "number status"),
    "classes": ("eventbrite_events", "_id eventbrite_id name starts_at ends_at status tickets_remaining venue_label"),
    "reminders": ("google_events", "eventbrite_event_id"),
    "tasks": ("volunteer_tasks", "title shop_id ticket_id"),
    "tickets": ("fix_tickets", "_id"),
    "events": ("volunteer_events", "title shop_id event_date"),
    "plans": ("invoice_options", "name amount quantity plan_id household_size"),
}


CATALOG_COLLECTIONS = frozenset(name for name, _ in _VIEWS.values())


def _project(row, fields):
    # storage.project handles documents but not MongoDB's nested array projection.
    result = project(row, fields)
    nested = {key.split(".", 1)[1] for key in fields if key.startswith("duration_fees.")}
    if nested:
        result["duration_fees"] = [project(fee, {"_id": 0, **dict.fromkeys(nested, 1)})
                                   for fee in row.get("duration_fees") or [] if isinstance(fee, dict)]
    return result


def _rows(sources, view, query, *, limit=500, order="_id", direction=1, complete=True):
    """Never treat a truncated set of prerequisites or exclusions as complete."""
    collection, columns = _VIEWS[view]
    fields = {"_id": int("_id" in columns.split()), **dict.fromkeys(columns.split(), 1)}
    if isinstance(sources, MemorySources):
        rows = []
        for original in sources.data.get(collection, []):
            row = {k: v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) and v.tzinfo is None else v
                   for k, v in original.items()}
            if matches(row, query):
                rows.append(row)
        key = (lambda row: str(row.get("_id"))) if order == "_id" else (lambda row: row[order])
        rows.sort(key=key, reverse=direction < 0)
        rows = [_project(row, fields) for row in rows[:limit + 1]]
    else:
        if getattr(sources, "db", None) is None:
            raise OSError("Discussion source unavailable")
        rows = list(sources.db[collection].find(query, fields).sort(order, direction)
                    .limit(limit + 1).max_time_ms(800))
    if complete and len(rows) > limit:
        raise TimeoutError("Catalog exceeded its read budget")
    return rows[:limit]


def day_label(at):
    return datetime.combine(at.astimezone(EASTERN).date(), datetime.min.time(), timezone.utc)


def clean(value):
    name = label(value, 110)
    if re.search(r"[@|*\x00-\x1f\x7f\x60\u202a-\u202e\u2066-\u2069]|\w+\.(?:org|com|net|io)\b", name, re.I):
        return ""
    return name.replace("&", "&amp;")


def summary(lines, link, missing):
    return "\n".join([*(lines[:8] or [missing]), link])


def words(text):
    text = re.sub(r"<[^>]{1,200}>", " ", text[:1500]).casefold()
    return {word.removesuffix("s") if len(word) > 3 and not word.endswith("ss") else word
            for word in re.findall(r"[^\W_]+", text)
            if word not in _FILLER}


_FILLER = set("""
a an and are as at be before ledger system about book booking can check checkout checkouts cost costs could current currently do does
eligible eligibility fee fees find for from get give had has have how i in is it its let like locate
located location map me much my need needs ask also available any describe now of on open or out please price prices pricing prerequisite
prerequisites qualify qualified rate rates required requirements reservation reservations reserve reserving
service shop should show still tell that the there these this to today tomorrow tool tools trained training use we what where which
will with would you your
""".split())


def visible_shops(sources):
    return {row["_id"]: clean(row.get("name"))
            for row in _rows(sources, "shops", {"disabled": {"$ne": True}})
            if clean(row.get("name"))}


def linked_ids(values):
    return list({v for value in values if value is not None for v in (value, sid(value), object_id(value))})
