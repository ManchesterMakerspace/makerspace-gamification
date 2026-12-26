"""Public workshop details and strictly requester-only checkout guidance."""
from concurrent.futures import ThreadPoolExecutor
import re

from pymongo import timeout

from .discussion_reads import PORTAL, READ_ERRORS, _rows, clean, linked_ids, summary, visible_shops, words
from .sources import object_id, sid
from .suggestion_candidates import EASTERN, valid

_PRIVATE = ThreadPoolExecutor(max_workers=4, thread_name_prefix="qualification")
_CHECKOUTS = f"<{PORTAL}/tool-checkouts?mode=self-service|Check your qualifications>"
_RESERVE = f"Use `/reserve` in the shop’s configured channel or <{PORTAL}/reservations|the portal> for times, approval and final cost."
_UNKNOWN = f"I couldn't verify all your qualifications. {_CHECKOUTS} in the portal."


def _find(sources, text):
    terms = words(text)
    if not terms:
        return [], {}
    shops = visible_shops(sources)
    query = {"disabled": {"$ne": True}, "shop_id": {"$in": list(shops)}}
    tools = _rows(sources, "tools", query, limit=1500)
    names, matches, specific = {}, [], []
    for row in tools:
        name = clean(row.get("name"))
        if not name:
            continue
        names[sid(row["_id"])] = name
        parts = words(name)
        shop = shops[row["shop_id"]]
        if not parts & terms:
            continue
        item = (row["_id"], row["shop_id"], shop, name)
        if terms <= parts | words(shop):
            specific.append(item)
        elif parts <= terms:
            matches.append(item)
    return specific or matches, names


def tool_matches(sources, text):
    if sources is None:
        return False
    try:
        with timeout(0.8):
            return bool(_find(sources, text)[0])
    except READ_ERRORS:
        return False


def _ids(tool, field):
    return {sid(value) for value in tool.get(field) or [] if value is not None and sid(value).strip()}


def _requirements(tool):
    checkout = set() if tool.get("open") else _ids(tool, "prerequisite_ids")
    reserve = _ids(tool, "reservation_prerequisite_tool_ids")
    if not tool.get("open"):
        reserve.add(sid(tool["_id"]))
    return checkout, reserve if tool.get("reservable") else set()


def _names(ids, names):
    labels = sorted({names[i] for i in ids if i in names})
    if ids - names.keys() or len(labels) > 6:
        labels = labels[:6] + ["additional requirements to verify in the portal"]
    return ", ".join(labels)


def _details(sources, tool, shop_name, names):
    name = names[sid(tool["_id"])]
    shop = _rows(sources, "shop", {"_id": tool["shop_id"], "disabled": {"$ne": True}}, limit=1)
    if not shop:
        return None
    floor = shop[0].get("floor_name")
    if tool.get("location_id"):
        try:
            location = _rows(sources, "location", {"_id": object_id(tool["location_id"]),
                                                   "shop_id": tool["shop_id"]}, limit=1)
            floor = (location and location[0].get("floor_name")) or floor
        except READ_ERRORS:
            floor = None
    place = f"{name} is in {shop_name}"
    place += f", floor {floor}." if floor in ("B", "1", "2") else ". Check the portal for the floor."
    lines = [place]
    if shop[0].get("out_of_service"):
        lines.append("The shop is out of service.")
    if tool.get("out_of_service"):
        lines.append("The tool is out of service.")
    checkout, reserve = _requirements(tool)
    if tool.get("open"):
        lines.append("No checkout required for this tool.")
    elif checkout:
        lines.append(f"Before requesting this checkout, complete {_names(checkout, names)}.")
    else:
        lines.append("A checkout is required. No prior checkouts are listed.")
    if tool.get("reservable"):
        if reserve:
            lines.append(f"Standard reservation checkouts include {_names(reserve, names)}.")
        else:
            lines.append("No reservation checkouts are listed.")
        if tool.get("reservation_requires_approval"):
            lines.append("Reservations require approval.")
    else:
        lines.append("This tool is not individually reservable.")
    path = f"/tools/{tool['_id']}/public.html" if re.fullmatch(r"[a-fA-F0-9]{24}", sid(tool["_id"])) else "/tour"
    links = f"<{PORTAL}{path}|Tool and map>"
    wiki = tool.get("wiki_url") or ""
    if re.fullmatch(r"https://wiki\.manchestermakerspace\.org/[\w./#%-]{1,240}", wiki):
        links += f" · <{wiki}|Wiki>"
    training = tool.get("checkout_training_plan_url")
    if isinstance(training, str) and re.fullmatch(r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[\w./#%?&=~+-]*)?", training):
        links += f" · <{training.replace('&', '&amp;')}|Training>"
    lines.extend([links, _RESERVE])
    return "\n".join(lines)


def _qualifications(sources, member_id, at, tool, names):
    with timeout(0.8):
        member = object_id(member_id)
        account = _rows(sources, "member", {"_id": member, "merged_at": None,
                        "status": {"$in": ["pending", "activeMember"]},
                        "expirationTime": {"$gt": int(at.timestamp() * 1000)}}, limit=1)
        if not account:
            return None
        pending = account[0]["status"] == "pending"
        blocked = pending and not tool.get("allow_pending")
        own = sid(tool["_id"])
        checkout, reserve = _requirements(tool)
        if pending and not blocked:
            reserve = _ids(tool, "reservation_prerequisite_tool_ids") if tool.get("reservable") else set()
        if (checkout | reserve) - names.keys():
            return _UNKNOWN
        query = {"member_id": member, "tool_id": {"$in": linked_ids(checkout | reserve | {own})},
                 "superseded_by_id": None}
        rows = _rows(sources, "checkouts", query)
        today = at.astimezone(EASTERN).date()
        held = {sid(row["tool_id"]) for row in rows if valid(row, today)}
        own_rows = [row for row in rows if sid(row["tool_id"]) == own]
        lines = []
        satisfied = ((checkout | reserve) & held) - {own}
        if satisfied:
            lines.append(f"Your current prerequisites include {_names(satisfied, names)}.")
        if tool.get("open"):
            lines.append("No tool checkout is required.")
        elif own in held:
            lines.append("Your checkout is current.")
        elif blocked:
            lines.append("Complete Orientation and activate your membership before requesting this checkout.")
        elif checkout - held:
            lines.append(f"Before requesting checkout, you still need {_names(checkout - held, names)}.")
        elif own_rows and all(row.get("revoked_at") for row in own_rows):
            lines.append("Ask an approver about reinstatement for this revoked checkout.")
        elif _rows(sources, "requests", {"member_id": member, "tool_id": tool["_id"], "status": "open"}):
            lines.append("You already have an open request.")
        else:
            lines.append("You can request a checkout in the portal.")
        if tool.get("reservable"):
            if account[0].get("role") == "board_member":
                lines.append("Check board reservation options in the portal.")
            elif blocked:
                lines.append("Membership activation is required to reserve this tool.")
            elif reserve - held:
                lines.append(f"To reserve, you still need {_names(reserve - held, names)}.")
            else:
                lines.append("You meet the reservation checkout requirements today. Future bookings need confirmation.")
        return f"{names[own]} today\n" + " ".join([*lines, _CHECKOUTS])


def tool_answer(sources, text, member_id, at):
    if re.search(r"\b(?:tools|machines|equipment)\b", text, re.I):
        terms = words(text) - {"list", "machine", "equipment", "offer", "exist"}
        shops = {key: name for key, name in visible_shops(sources).items()
                 if not terms or terms <= words(name)}
        if shops:
            rows = _rows(sources, "tools", {"disabled": {"$ne": True}, "shop_id": {"$in": list(shops)}}, limit=1500)
            lines = [f"• {name} ({shops[row['shop_id']]})" for row in rows if (name := clean(row.get("name")))]
            return {"public": summary(lines, f"<{PORTAL}/tour|Browse the catalog> or ask about a tool by name.",
                                      "I couldn't verify matching tools.")}
    matches, names = _find(sources, text)
    if not matches:
        return {"public": f"I couldn't verify that tool. Try its name from <{PORTAL}/tour|the tour>."}
    if len(matches) > 1:
        options = ", ".join(f"{name} ({shop})" for _, _, shop, name in matches[:5])
        return {"public": f"Which tool do you mean? {options}"}
    tool_id, shop_id, shop, _ = matches[0]
    rows = _rows(sources, "tool", {"_id": tool_id, "shop_id": shop_id, "disabled": {"$ne": True}}, limit=1)
    if not rows:
        return {}
    tool = rows[0]
    future = _PRIVATE.submit(_qualifications, sources, member_id, at, tool, names) if member_id else None
    public = _details(sources, tool, shop, names)
    if not public:
        return {}
    answer = {"public": public}
    if future:
        try:
            private = future.result(timeout=0.85)
        except READ_ERRORS:
            future.cancel()
            private = _UNKNOWN
        if private:
            answer["private"] = private
    return answer
