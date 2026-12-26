"""Verified source facts only. Callers authenticate and recheck before delivery."""
from math import isfinite
import re

from pymongo import timeout

from .discussion_reads import (CATALOG_COLLECTIONS, PORTAL, READ_ERRORS, _rows, clean, day_label,
                               linked_ids, summary, visible_shops, words)
from .discussion_events import classes, volunteer
from .sources import sid
from .discussion_tools import tool_answer, tool_matches

_TOPICS = {"plans", "tools", "eligibility", "fees", "rentals", "classes", "volunteer"}


def _options(kind, at):
    return {"resource_class": kind, "disabled": False, "$or": [
        {"promotion_end_date": None}, {"promotion_end_date": {"$gte": day_label(at)}}]}


def _amount(row):
    value = row.get("amount")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value > 0:
        return f"${value:,.2f}"


def _price(row):
    amount, months = _amount(row), row.get("quantity")
    if amount and isinstance(months, int) and not isinstance(months, bool) and months > 0:
        return f"{amount} per month" if months == 1 else f"{amount} per {months} months"


def _plans(sources, at):
    query = {**_options("member", at), "plan_id": {"$regex": r"\S"}}
    offers = []
    for row in _rows(sources, "plans", query):
        name, price = clean(row.get("name")), _price(row)
        if not name or not price:
            continue
        size = row.get("household_size")
        if size is None and "household" in row["plan_id"].casefold():
            size = 2
        family = f" for {size} adults" if isinstance(size, int) and not isinstance(size, bool) and size >= 2 else ""
        offers.append(f"• {name} — {price}{family}")
    return {"public": summary(offers, f"<{PORTAL}/signup|See all plans and sign up>",
                              "I couldn't verify a current recurring membership plan.")}


def _rates(sources, at, kind, view, ids):
    query = {**_options(kind, at), "_id": {"$in": linked_ids(ids)}}
    return {sid(row["_id"]): row for row in _rows(sources, view, query)}


def _unit(rule):
    if rule.get("full_day") in (True, "1", "true", "on"):
        return "full day"
    try:
        low, high = float(rule["minimum_hours"]), float(rule["maximum_hours"])
    except (KeyError, TypeError, ValueError):
        return None
    if 0 < low <= high and low % 0.5 == high % 0.5 == 0:
        return f"{high:g} hour block (minimum {low:g} h)"


def _fees(sources, text, at):
    shops = visible_shops(sources)
    query = {"disabled": {"$ne": True}, "reservable": True}
    resources = [(shops[row["_id"]], row) for row in _rows(
        sources, "shop_fees", {**query, "_id": {"$in": list(shops)}})]
    for row in _rows(sources, "tool_fees", {**query, "shop_id": {"$in": list(shops)}}):
        if name := clean(row.get("name")):
            resources.append((f"{name} ({shops[row['shop_id']]})", row))
    terms = words(text) - {"shop", "hourly", "hour", "day", "charge", "list", "per", "booking", "book"}
    rules = [(name, rule) for name, row in resources if not terms or terms & words(name)
             for rule in row.get("duration_fees") or [] if isinstance(rule, dict)]
    fees = _rates(sources, at, "fee", "fees", (rule.get("invoice_option_id") for _, rule in rules))
    lines = []
    for resource, rule in rules:
        fee = fees.get(sid(rule.get("invoice_option_id")), {})
        name, amount, unit = clean(fee.get("name")), _amount(fee), _unit(rule)
        if name and amount and unit:
            lines.append(f"• {resource} — {name} {amount} per {unit}")
    return {"public": summary(lines, f"These are listed rates. Check <{PORTAL}/reservations|Reservations> for the final cost.",
                              "I couldn't verify a current rate for that request.")}


_RENTALS = f"<{PORTAL}/rentals|See rentals in the portal>"
# Rental::HELD_STATUSES protects pending agreements too, even though
# RentalSpot#currently_rented? omits that status.
_HELD = ["active", "pending", "pending_agreement", "vacating", "awaiting_verification"]


def _availability(sources, types):
    spots = _rows(sources, "spots", {"active": True, "rental_type_id": {"$in": linked_ids(types)}})
    numbers = {s["number"] for s in spots}
    children = _rows(sources, "children", {"parent_number": {"$in": list(numbers)}})
    family = numbers | {s["number"] for s in children} | {s["parent_number"] for s in spots if s.get("parent_number")}
    holds = _rows(sources, "holds", {"number": {"$in": list(family)}, "status": {"$in": _HELD}})
    held = {row["number"] for row in holds}
    held_children = {s["parent_number"] for s in children if s["number"] in held}
    lines = []
    for s in spots:
        number = s["number"]
        if number in held or number in held_children or s.get("parent_number") in held:
            continue
        if clean(number) and re.fullmatch(r"[A-Za-z0-9_-]{1,60}", number):
            approval = " (approval required)" if s.get("requires_approval") else ""
            lines.append(f"• {types[sid(s['rental_type_id'])]} — {number}{approval}")
    return summary(lines, f"Availability can change before booking. {_RENTALS}",
                   "I couldn't verify an open spot.")


def _rentals(sources, text, at):
    terms = words(text) - {"rent", "rental", "renting", "spot", "available", "availability",
                           "list", "they", "any", "month", "monthly", "per", "space", "describe", "type", "option"}
    types = {}
    for row in _rows(sources, "types", {"active": True}):
        name = clean(row.get("display_name"))
        if name and (not terms or words(name) & terms):
            types[sid(row["_id"])] = (name, row.get("invoice_option_id"))
    if not types:
        return {"public": f"I couldn't verify a matching rental type. {_RENTALS}"}
    try:
        prices = _rates(sources, at, "rental", "prices", (key for _, key in types.values()))
    except READ_ERRORS:
        prices = {}
    lines = [f"• {name} — {_price(prices.get(sid(key), {})) or 'price unverified'}" for name, key in types.values()]
    try:
        private = _availability(sources, {key: name for key, (name, _) in types.items()})
    except READ_ERRORS:
        private = f"I couldn't verify current availability. {_RENTALS}"
    return {"public": summary(lines, _RENTALS, ""), "private": private}


def lookup(sources, topic, member_id, text, at):
    if topic not in _TOPICS:
        raise ValueError("Unknown discussion topic")
    if sources is None or (topic != "plans" and (not isinstance(member_id, str) or not member_id.strip())):
        return {}
    try:
        with timeout(1.5):
            if topic == "plans":
                return _plans(sources, at)
            if topic == "classes":
                return classes(sources, text, at)
            if topic == "volunteer":
                return volunteer(sources, text, at)
            if topic == "fees":
                return _fees(sources, text, at)
            if topic == "rentals":
                return _rentals(sources, text, at)
            if topic in ("tools", "eligibility"):
                return tool_answer(sources, text, member_id if topic == "eligibility" else None, at)
    except READ_ERRORS:
        return {}
