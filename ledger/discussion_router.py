"""Route Slack questions without giving a model control over identity, audiences or queries."""
from datetime import timedelta
import os
import re

from .domain import Denied
from .ineligible import is_ineligible_slack_id
from .slack_knowledge_import import sensitive_text
from .storage import enqueue, now


def configured():
    # "off" keeps the stricter router active during a topic rollback.
    return bool(os.getenv("LEDGER_DISCUSSION_TOPICS", "").strip())


def enabled():
    return {topic.strip() for topic in os.getenv("LEDGER_DISCUSSION_TOPICS", "").split(",")}


def current(member):
    expiry = (member or {}).get("expirationTime")
    return (isinstance(expiry, int) and not isinstance(expiry, bool) and expiry > now().timestamp() * 1000
            and not member.get("merged_at") and member.get("status") in ("activeMember", "pending"))


def local_human(worker, event):
    uid = event.get("user")
    team = os.getenv("SLACK_TEAM_ID", "").strip()
    return bool(team and isinstance(uid, str) and re.fullmatch(r"[UW][A-Z0-9]+", uid)
                and uid not in ("USLACKBOT", worker.bot_id) and not is_ineligible_slack_id(uid)
                and not any(event.get(k) for k in ("subtype", "bot_id", "app_id", "bot_profile"))
                and all(event.get(k, team) == team for k in ("team", "user_team", "source_team"))
                and event.get("type") in ("message", "app_mention"))


def joined(worker, channel):
    if channel.startswith("D"):
        return True
    info = worker.slack.conversations_info(channel=channel)["channel"]
    return (info.get("is_member") is True and info.get("id", channel) == channel
            and not any(info.get(k) for k in ("is_archived", "is_ext_shared", "is_pending_ext_shared", "is_shared", "is_mpim")))


def own_dm(worker, channel, uid):
    if not channel.startswith("D"):
        return False
    info = worker.slack.conversations_info(channel=channel)["channel"]
    return (info.get("id") == channel and info.get("is_im") is True and info.get("user") == uid
            and not info.get("is_mpim"))


def verify(worker, job):
    """Run before reading, and again against the same requester immediately before posting."""
    p = job["payload"]
    worker.assert_live_job(job)
    uid = p["slack_id"]
    team = os.getenv("SLACK_TEAM_ID", "").strip()
    if (not team or p["team"] != team or uid == worker.bot_id or is_ineligible_slack_id(uid)
            or (worker.store.get("ledger_catalog", "control") or {}).get("paused")):
        raise Denied("Discussion access changed.")
    user = worker.slack.users_info(user=uid)["user"]
    if (user.get("id") != uid or user.get("team_id") != team or user.get("is_bot") is not False
            or user.get("deleted") is not False or user.get("is_app_user") or user.get("is_stranger")
            or not joined(worker, p["channel"])
            or p["channel"].startswith("D") and not own_dm(worker, p["channel"], uid)):
        raise Denied("Discussion audience changed.")
    return confirm_request(worker, job)


def confirm_request(worker, job):
    worker.assert_live_job(job)
    p = job["payload"]
    uid = p["slack_id"]
    if (worker.store.get("ledger_catalog", "control") or {}).get("paused"):
        raise Denied("The Ledger is paused.")
    member_id = p.get("member_id")
    if member_id:
        member = worker.ledger.sources.identity(uid)
        if not current(member) or str(member["_id"]) != member_id:
            raise Denied("Current membership required.")
        if p.get("ambient_knowledge") and not worker.knowledge_ambient_allowed(p["channel"], member_id):
            raise Denied("Ambient reply no longer allowed.")
    elif p["topics"] != ["plans"] or p.get("private"):
        raise Denied("Only subscription answers are public.")
    if p.get("managed") and not worker.store.exists("ledger_channels", {"kind": "channel", "channel_id": p["channel"]}):
        raise Denied("Ambient channel changed.")
    request = worker.store.get("ledger_context", p["request"])
    if not request or request.get("kind") != "discussion" or request["expires_at"] <= now():
        raise Denied("Discussion request changed.")
    return request


_PATTERNS = {
    "plans": r"dues|subscriptions?|membership(?:s| (?:plans?|cost|pricing|options|rates|fees?))?|join(?:ing)? (?:the )?(?:maker)?space|sign ?up for membership|monthly plans?|(?:what|which) plans (?:do|can|are)|become a member",
    "rentals": r"rent(?:al)?s?|renting|lockers?|storage (?:spots?|spaces?|units?)|cubb(?:y|ies)",
    "classes": r"classes|class|eventbrite|courses?|workshops?|seminars?|lessons?",
    "volunteer": r"volunteer(?:s|ing)?|help out|open tasks?|work (?:days?|parties)|bount(?:y|ies)|lend a hand",
    "fees": r"fees?|rates?|costs?|pricing|prices?|how much|charges?|per (?:minute|hour)|hourly",
    "eligibility": r"(?:can|could|may|am|do|would) i (?:use|book|reserve|qualify|need|have|check|eligible|get checked out)|my (?:checkouts?|clearances?|qualifications?)|am i (?:cleared|qualified)|do i meet|what (?:else )?do i (?:still )?need",
    "tools": r"tools?|shops?|machines?|equipment|training requirements?|clearances?|check[ -]?outs?|checked out|prereq(?:uisite)?s?|reserv(?:e|ing|ations?)|book(?:ing)?|where (?:is|are|can i find)|outages?|out of service",
    "advice": r"advice|tips?|suggestions?|recommend\w*|discuss\w*|slack|threads?|community|anyone|people|best way|tricks?|experience\w*|troubleshoot\w*",
}
_GAME = re.compile(r"\b(?:xp|quest\w*|progress|rank\w*|level up|promotion|advance\w*|opt[ -]?(?:out|in)|preferences?|observation|avatar\w*|my profile|commands?|sponsor\w*|invit\w*|kudos|game|my stats|ledger join|what is (?:the )?ledger)\b", re.I)
_FOLLOW = re.compile(r"\b(?:it|its|that|those|they|them|this|which ones?|what about|how about|per month|how much(?:\s+per\s+month)?[?!.]*$|what else|and (?:when|where|how)|more details)\b", re.I)


def game_part(text):
    """A mixed question may independently qualify for the existing game conversation."""
    return " and ".join(part.strip() for part in re.split(r"(?i)\s+and\s+|[,?;!]\s*", text)
                        if _GAME.search(part))


def _clause_topics(text, prior=()):
    result = {topic for topic, pattern in _PATTERNS.items() if re.search(r"\b(?:" + pattern + r")\b", text, re.I)}
    if _FOLLOW.search(text) and prior and (not result or result <= {"fees", "eligibility", "tools"}):
        result.update(set(prior) - {"eligibility", "general"})
    if result & {"plans", "rentals", "classes", "volunteer"}:
        if not re.search(r"\b(?:shops?|tools?|machines?|hourly)\b", text, re.I):
            result.discard("fees")
        if not re.search(r"\b(?:check[ -]?outs?|prereq\w*|reserv\w*|tools?|shops?|machines?|clearances?)\b", text, re.I):
            result.difference_update({"tools", "eligibility"})
    if "fees" in result and not re.search(r"\b(?:where|location|training|prereq\w*|checkout\w*|reserve)\b", text, re.I):
        result.discard("tools")
    if "eligibility" in result:
        result.add("tools")
    if "plans" in result:
        result.discard("advice")
    return result


def topics(text, prior=()):
    result = set()
    for clause in re.split(r"(?i)\s+(?:and|also|plus)\s+|[,;?]\s*", text):
        if not _GAME.search(clause):
            result.update(_clause_topics(clause, prior if not result else result))
    if "plans" in result:
        result.discard("advice")
    return result


def subject(topic, text):
    """Don't let words from a different request become mandatory search terms."""
    clauses = re.split(r"(?i)\s+(?:and|also|plus)\s+|[,;?]\s*", text)
    relevant = [part for part in clauses if topic in topics(part)]
    if not relevant or len(clauses) == 1:
        return text
    return " ".join(part for part in clauses if part in relevant or not (topics(part) or _GAME.search(part)))


def invalidate(worker, channel, ts):
    if ts:
        # A late duplicate of the original event must not undo an edit or deletion.
        worker.store.atomic(lambda s: s.put("ledger_context", {"_id": f"discussion:{channel}:{ts}",
            "kind": "discussion_removed", "expires_at": now() + timedelta(days=30)}))


def followup_key(p):
    scope = "dm" if p["channel"].startswith("D") else p["thread"]
    return f"discussion-followup:{p['channel']}:{scope}:{p['slack_id']}"


def route(worker, event, member, *, ambient=False, managed=False):
    """Return True for a handled question. General conversation and game requests stay separate."""
    if not configured() or not local_human(worker, event):
        return False
    channel, ts, uid = event["channel"], event.get("ts"), event["user"]
    text = (event.get("text") or "")[:1500]
    if not ts or not text or sensitive_text(text):
        return False
    thread = event.get("thread_ts") or ts
    verified = current(member)
    member_id = str(member["_id"]) if verified else None
    p = {"channel": channel, "thread": thread, "slack_id": uid, "team": os.environ["SLACK_TEAM_ID"].strip(),
         "request": f"discussion:{channel}:{ts}", "member_id": member_id, "ambient_knowledge": ambient,
         "managed": managed, "received_at": ts}
    previous = worker.store.get("ledger_context", followup_key(p)) or {}
    prior = {}
    if previous.get("expires_at", now()) > now() and previous.get("member_id") == member_id and _FOLLOW.search(text):
        prior = worker.store.get("ledger_context", previous["request"]) or {}
    requested = topics(text, prior.get("topics", ()))
    if _GAME.search(text) and not requested:
        return False
    if not verified:
        requested.intersection_update({"plans"})
        if not requested or "plans" not in enabled() or ambient or managed:
            return False
    if not requested and verified and not managed and (ambient or "?" in text or re.match(
            r"^(?:how|when|where|what|which|why|can|does|is|are|tell me)\b", text, re.I)):
        # Resolve a named tool from a local catalog before falling back to public advice.
        requested = {"general"}
    if not requested:
        return False
    if not joined(worker, channel):
        return True
    if "general" in requested and "advice" not in enabled() and "tools" not in enabled():
        return False
    p["topics"] = sorted(requested)
    request = {"_id": p["request"], "kind": "discussion", "topics": p["topics"],
               "expires_at": now() + timedelta(hours=1)}
    if verified:
        request.update(text=text, member_id=member_id)
        if prior.get("text"):
            request["prior"] = prior["_id"]
    # No unlinked message body, personal answer or model input in the job.
    def save(s):
        if s.get("ledger_context", p["request"]):
            return
        s.put("ledger_context", request)
        enqueue(s, "ledger_outbox", p["request"], "discussion", p)
        private = requested & enabled() & {"rentals", "eligibility"}
        if not channel.startswith("D") and private and not ambient:
            enqueue(s, "ledger_outbox", p["request"] + ":private", "discussion",
                    {**p, "topics": sorted(private), "private": True})
    worker.store.atomic(save)
    return True
