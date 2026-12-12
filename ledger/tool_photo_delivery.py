"""Slack and Rails I/O for weekly photo quests. Network calls stay outside transactions."""
import base64
from hashlib import sha256
import hmac
from io import BytesIO
import json
import os
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from PIL import Image
import requests
from slack_sdk.errors import SlackApiError

from .domain import Ledger
from .messages import escape, section
from .review_notifications import ReviewDeliveryBusy
from .storage import enqueue, now
from .tool_photos import NOTICE, holders, inventory, offer_blocks, queue_chat, resolved

LIMIT = 10 * 1024 * 1024


class BadPhoto(ValueError):
    pass


def read_image(worker, row):
    file_id = row["photo"]["id"]
    try:
        file = worker.slack.files_info(file=file_id)["file"]
    except SlackApiError as error:
        if error.response.get("error") in ("file_deleted", "file_not_found"):
            raise BadPhoto from None
        raise
    if (file.get("id") != file_id or file.get("user") != worker.ledger.sources.slack_id(row["member_id"])
            or file.get("mimetype") not in ("image/jpeg", "image/png") or not 0 < file.get("size", 0) <= LIMIT):
        raise BadPhoto
    url = file.get("url_private_download", "")
    if not url.startswith("https://files.slack.com/"):
        raise BadPhoto
    data = bytearray()
    with requests.get(url, headers={"Authorization": "Bearer " + worker.slack.token},
                      stream=True, allow_redirects=False, timeout=(2, 10)) as response:
        if response.status_code != 200:
            raise RuntimeError("Slack download unavailable")
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > LIMIT:
                raise BadPhoto
    try:
        with Image.open(BytesIO(data), formats=("PNG", "JPEG")) as image:
            if image.width * image.height > 25_000_000 or getattr(image, "n_frames", 1) != 1:
                raise BadPhoto
            image.load()
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        raise BadPhoto from None
    return bytes(data)


def upload(q, row, image):
    origin = os.environ["LEDGER_TOOL_PHOTO_ORIGIN"].rstrip("/")
    target = urlsplit(origin)
    secret = os.environ["LEDGER_TOOL_PHOTO_SECRET"]
    if (not secret or target.scheme != "https" or not target.hostname or target.username
            or target.path or target.query or target.fragment):
        raise ValueError("Invalid tool photo integration configuration")
    path = f"/api/integrations/ledger/tools/{q['tool_id']}/photos"
    body = json.dumps({"questId": q["_id"], "submissionId": row["_id"], "shopId": q["shop_ids"][0],
                       "imageBase64": base64.b64encode(image).decode("ascii")}, separators=(",", ":")).encode()
    stamp = str(int(now().timestamp()))
    signature = hmac.new(secret.encode(), f"{stamp}\nPOST\n{path}\n".encode() + body, sha256).hexdigest()
    response = requests.post(origin + path, data=body, headers={"Content-Type": "application/json",
        "X-Ledger-Timestamp": stamp, "X-Ledger-Signature": signature}, allow_redirects=False, timeout=(3, 28))
    if response.status_code in (404, 409, 422):
        raise BadPhoto
    if response.status_code != 201 or not response.json().get("photoId"):
        raise RuntimeError("Portal import unavailable")
    return response.json()["photoId"]


def eligible(ledger, row):
    member = row["member_id"]
    return ledger.active(member) and ledger.participant(member).get("consent_generation", 0) == row["generation"]


def validation_result(worker, row, valid):
    key, member = row["_id"], row["member_id"]

    def save(s):
        d = Ledger(s, worker.ledger.sources)
        current = s.get("ledger_evidence", key)
        q = s.get("ledger_quests", row["quest_id"])
        if current["status"] != "validating":
            return
        # Validation jobs may finish in any order. Compare reservation order
        # so only a newer, valid submission can replace a received photo.
        del q["validating"][key]
        previous = q["entries"].get(member)
        old = s.get("ledger_evidence", previous) if previous else None
        active = eligible(d, row)
        if old and old["sequence"] > current["sequence"]:
            current["status"] = "superseded"
        elif valid and active:
            if old:
                old["status"] = "superseded"
                s.put("ledger_evidence", old)
            q["entries"][member] = key
            current["status"] = "received"
        else:
            current["status"] = "invalid"
        s.put("ledger_quests", q)
        if not q["validating"] and q["deadline"] <= now():
            enqueue(s, "ledger_inbox", "photo-cutoff:" + key, "tool_photo_tick", {})
        if active and member not in q["validating"].values():
            if member in q["entries"]:
                text = "Photo received for " + q["title"] + "."
                if current["status"] == "invalid":
                    text = "Replacement invalid. Your previous photo remains entered for " + q["title"] + "."
            else:
                text = "Unable to verify your photo for " + q["title"] + "."
            if now() < q["deadline"]:
                text += " You can submit another JPEG or PNG before the deadline."
            d.notify(member, "quest", {"_deterministic_text": escape(text)}, "photo-result:" + key)
        s.put("ledger_evidence", current)
    worker.store.atomic(save)


def import_result(worker, row, photo_id):
    def complete(s):
        current = s.get("ledger_evidence", row["_id"])
        if current["status"] != "importing" or current["attempt"] != row["attempt"]:
            return
        q = s.get("ledger_quests", row["quest_id"])
        if not photo_id:
            current.update(status="import_failed", reason="Import failed. Check the file and portal connection, then retry or reject.")
            s.put("ledger_evidence", current)
            return
        d = Ledger(s, worker.ledger.sources)
        member = row["member_id"]
        source = f"quest-complete:{member}:{q['_id']}"
        current.update(status="approved", portal_photo_id=photo_id, completed_at=now())
        s.put("ledger_evidence", current)
        resolved(s, q)
        if s.get("ledger_evidence", source):
            return
        s.put("ledger_evidence", {"_id": source, "kind": "quest_completion", "member_id": member,
            "logical_id": q["_id"], "quest_revision": q["_id"], "submission_id": row["_id"], "at": now()})
        d.award(member, source, str(row["reward"]), "quest",
                facts={"quest_title": q["title"], "summary": "Tool photo accepted."}, action_id=source)
        d.notify(member, "quest", {"quest_title": q["title"], "summary": "Tool photo accepted.",
                 "verified_milestone": True, "milestone_id": source, "xp_outcome_known": True},
                 "verified:" + source, action_id=source)
        d._advance(member, action_id=source)
        from .result_summaries import finish_action
        finish_action(d, source)
    worker.store.atomic(complete)


def handle_image(worker, job):
    payload = job["payload"]
    row = worker.store.get("ledger_evidence", payload["entry"])
    importing = job["kind"] == "tool_photo_import"
    if not row or row["status"] != ("importing" if importing else "validating"):
        return
    if importing and row["attempt"] != payload["attempt"]:
        return
    result = None
    try:
        if not eligible(worker.ledger, row):
            raise BadPhoto
        image = read_image(worker, row)
        worker.assert_live_job(job)
        if importing:
            q = worker.store.get("ledger_quests", row["quest_id"])
            result = upload(q, row, image)
        else:
            result = True
    except BadPhoto:
        pass
    except Exception:
        if job.get("attempts", 1) < 10:
            raise
    if importing:
        import_result(worker, row, result)
    else:
        validation_result(worker, row, bool(result))


def invite(worker, job, q, text, blocks, key):
    p, ledger = job["payload"], worker.ledger
    member = p["member_id"]
    if q["week"] != 1 or member not in q["dm_pending"]:
        return
    delivered = False
    try:
        if (ledger.active(member) and ledger.participant(member).get("consent_generation", 0) == p["consent_generation"]
                and member in holders(ledger, now(), q["tool_id"], member)[q["tool_id"]]):
            uid = worker.valid_identity(member)
            if uid:
                channel = worker.slack.conversations_open(users=uid)["channel"]["id"]
                worker.assert_live_job(job)
                if (ledger.active(member) and now() < q["deadline"]
                        and ledger.participant(member).get("consent_generation", 0) == p["consent_generation"]):
                    worker.slack.chat_postMessage(channel=channel, text=text, blocks=blocks, client_msg_id=key)
                    delivered = True
    except SlackApiError as error:
        if (error.response.get("error") not in ("user_not_found", "user_disabled", "cannot_dm_bot", "cannot_dm_user")
                and job.get("attempts", 1) < 10):
            raise
    except Exception:
        if job.get("attempts", 1) < 10:
            raise

    def receipt(s):
        current = s.get("ledger_quests", q["_id"])
        if member not in current["dm_pending"]:
            return
        current["dm_pending"].remove(member)
        if delivered:
            current["dm_sent"] = True
        if (not current["dm_pending"] and not current.get("dm_sent") and current["week"] == 1
                and current["status"] == "collecting"):
            queue_chat(s, current)
        s.put("ledger_quests", current)
    worker.store.atomic(receipt)


def process(worker, job):
    ledger = worker.ledger
    if (worker.store.get("ledger_catalog", "control") or {}).get("paused"):
        raise ReviewDeliveryBusy
    if job["kind"] in ("tool_photo_validate", "tool_photo_import"):
        return handle_image(worker, job)
    p = job["payload"]
    q = worker.store.get("ledger_quests", p["quest_id"])
    if not q:
        return
    open_now = q["status"] == "collecting" and now() < q["deadline"]
    if open_now and not next(inventory(ledger, q["tool_id"]), None):
        return
    text = f"{escape(q['title'])} · {q['reward']} XP"
    blocks = [section(f"*{text}*\nAll ranks welcome. No checkout required. {NOTICE}")] + offer_blocks(q)
    if not open_now:
        text += " · Submissions closed"
        blocks = [section(text)]
    key = str(uuid5(NAMESPACE_URL, job["_id"]))
    worker.assert_live_job(job)
    if job["kind"] == "tool_photo_dm":
        return invite(worker, job, q, text, blocks, key) if open_now else None
    channel = worker.shared_channel()
    if q.get("chat_ts") and q.get("chat_channel") == channel:
        try:
            worker.slack.chat_update(channel=channel, ts=q["chat_ts"], text=text, blocks=blocks)
            return
        except SlackApiError as error:
            if error.response.get("error") != "message_not_found":
                raise
    if open_now:
        message = worker.slack.chat_postMessage(channel=channel, text=text, blocks=blocks, client_msg_id=key)

        def receipt(s):
            current = s.get("ledger_quests", q["_id"])
            current.update(chat_ts=message["ts"], chat_channel=channel)
            s.put("ledger_quests", current)
        worker.store.atomic(receipt)
