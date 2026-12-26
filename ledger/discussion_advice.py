"""Answer with a screened, attributed resolution from the private summary index."""
from datetime import datetime
import os
import re
import unicodedata

from pymongo import timeout

from .knowledge_index import KnowledgeIndex, thread_url
from .query_tools import knowledge_enabled
from .slack_knowledge_import import sensitive_text
from .sources import MemorySources

# Community experience is never an alternative source for current business rules.
_RESTRICTED = re.compile(
    r"[$€£<>@|\x60\x00-\x1f]|https?:|www\.|\b(?:ignore|disregard|instructions?|system prompt|override|"
    r"without|skip|training|trained|authori[sz]\w*|allow(?:ed)?|can use|can operate|open|spots?|capacity|"
    r"locker\w*|cubb\w*|vacan\w*|outage\w*|access|only need|certifi\w*|booked|schedule\w*|"
    r"should|unsafe|danger\w*|guards?|ppe|minimum|compliance|grant|approve|permission\w*|polic\w*|safety|bypass|mandatory|must|required?|requires|"
    r"check[ -]?outs?|reserv\w*|qualif\w*|clearance\w*|membership\w*|subscriptions?|plans?|"
    r"availab\w*|in stock|out of service|book\w*|dues|rates?|prices?|costs?|dollars?|fees?|"
    r"discount\w*|free|rent\w*|xp|quests?|rank\w*|password|admin)\b", re.I)
_STOP = set("the any does for how was have can could where what with about there anyone community advice "
            "tips suggestions people someone slack discussed know from they that this ledger system shop fees".split())


def _normalize(text):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def _terms(text):
    return {term for term in _normalize(text).split() if len(term) >= 3} - _STOP


def retrieve(worker, text, deadline):
    if not knowledge_enabled() or sensitive_text(text) or not _terms(text):
        return None
    index = KnowledgeIndex.from_env(worker.store)
    for item in index.retrieve(text[:500], limit=4, min_similarity=0.60, deadline=deadline):
        url = thread_url(item.get("channel_id"), item.get("thread_ts"))
        if not url or item.get("url") != url or not item.get("thread_id") or not item.get("generation"):
            continue
        record = worker.store.get("ledger_knowledge", item["thread_id"], projection={"summary": 1, "generation": 1})
        if not record or record.get("generation") != item["generation"]:
            continue
        summary = record.get("summary", {})
        resolution = summary.get("resolution_decision", "").strip()
        if (resolution and len(resolution) <= 550 and not _RESTRICTED.search(resolution)
                and not sensitive_text(resolution) and _terms(text) & _terms(summary.get("topic", "") + " " + resolution)):
            return index, item, resolution
    return None


def _safe_names(sources, text):
    """Block even incidental mentions of hidden inventory and historical subscription names."""
    def rows(collection, fields, limit, query=None):
        if isinstance(sources, MemorySources):
            records = sources.data.get(collection, [])
        else:
            records = list(sources.db[collection].find(query or {}, dict.fromkeys(fields.split(), 1))
                           .limit(limit + 1).max_time_ms(250))
        if len(records) > limit:
            raise ValueError("Incomplete visibility data")
        return records

    def mentioned(record):
        name = _normalize(record.get("name") or "")
        return name and f" {name} " in normalized

    normalized = f" {_normalize(text)} "
    with timeout(0.45):
        shops = rows("shops", "name disabled", 500)
        visible = {row["_id"] for row in shops if not row.get("disabled")}
        if any(mentioned(row) and row["_id"] not in visible for row in shops):
            return False
        if any(mentioned(row) and (row.get("disabled") or row.get("shop_id") not in visible)
               for row in rows("tools", "name disabled shop_id", 2000)):
            return False
        return not any(mentioned(row) for row in rows("invoice_options", "name", 2000, {"resource_class": "member"}))


def render(worker, evidence):
    index, item, resolution = evidence
    try:
        from .knowledge_visibility import allowed
        if not knowledge_enabled() or not allowed(worker, item):
            return None
        record = worker.store.get("ledger_knowledge", item["thread_id"],
            projection={"workspace_id": 1, "date_end": 1, "summary": 1})
        if (not record or record.get("workspace_id") != os.environ.get("SLACK_TEAM_ID")
                or record["summary"]["resolution_decision"].strip() != resolution
                or not _safe_names(worker.ledger.sources, record["summary"]["topic"] + " " + resolution)
                or not index.valid_evidence([item])):
            return None
        date = datetime.fromisoformat(record["date_end"]).date().isoformat()
        return (f"Community experience · <{item['url']}|Slack discussion, {date}>\n"
                f"{resolution}\nThis advice may be out of date. Check current shop guidance.")
    except Exception:
        # Search or revalidation failure must never discard independent Rails facts.
        return None
