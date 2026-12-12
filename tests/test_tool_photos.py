from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from uuid import uuid4
from unittest.mock import MagicMock

from PIL import Image
import pytest

from conftest import oid
from ledger import tool_photos as photos, tool_photo_delivery as delivery, views, review_notifications
from ledger.quests import Quests
from ledger.domain import Denied
from ledger.worker import Worker

MONDAY = datetime(2026, 3, 2, 14, tzinfo=timezone.utc)
FIRST, SECOND, ADMIN = (str(oid(i)) for i in (1, 2, 10))
KEY = "photo-2026-03-02"


@pytest.fixture
def setup(joined, monkeypatch):
    ledger, store, src, composer, _, slack = joined
    ledger.join(ADMIN)
    monkeypatch.setenv("LEDGER_QUEST_REVIEW_CHANNEL_ID", "CREVIEW")
    monkeypatch.setenv("LEDGER_TOOL_PHOTO_SECRET", "test")
    monkeypatch.setenv("LEDGER_TOOL_PHOTO_ORIGIN", "https://portal.example.test")
    monkeypatch.setenv("LEDGER_TOOL_PHOTO_QUESTS", "true")
    monkeypatch.setattr(photos, "now", lambda: MONDAY)
    monkeypatch.setattr(delivery, "now", lambda: MONDAY)
    return ledger, store, src, Worker(ledger, composer, slack)


def send(worker, kind, key=None):
    jobs = worker.store.select("ledger_outbox", {"kind": kind})
    job, = [j for j in jobs if not key or key in j["_id"]]
    job.update(status="working", lease="test")
    worker.store.put("ledger_outbox", job)
    worker.outbox(job)
    return job


def test_schedule_selection_dm_and_browser(setup):
    ledger, store, src, worker = setup
    for n, (tool, member, options) in enumerate([
            (311, 1, {}), (311, 1, {}), (311, 2, {"revoked_at": MONDAY}),
            (311, 3, {"superseded_by_id": oid(88)}), (311, 4, {"expires_on": MONDAY - timedelta(days=1)}),
            (312, 2, {"expires_on": MONDAY}), (312, 4, {})]):
        src.data["tool_checkouts"].append(dict(_id=oid(n+400), member_id=oid(member), tool_id=oid(tool), **options))
    photos.schedule(ledger, MONDAY)
    photos.schedule(ledger, MONDAY)
    assert len(store.select("ledger_inbox", {"kind": "tool_photo_tick"})) == 1
    photos.reconcile(ledger, MONDAY - timedelta(seconds=1))
    assert not store.get("ledger_quests", KEY)
    photos.reconcile(ledger)
    photos.reconcile(ledger)
    q = store.get("ledger_quests", KEY)
    assert q["tool_id"] == str(oid(312))
    assert q["deadline"] == datetime(2026, 3, 9, 13, tzinfo=timezone.utc)
    assert not store.select("ledger_outbox", {"kind": "tool_photo_chat"})
    send(worker, "tool_photo_dm")
    assert worker.slack.chat_postMessage.call_args.kwargs["channel"] == "DU2"
    assert ("photo:" + KEY, q["title"]) in Quests(ledger).options(FIRST, "Photograph")
    assert "Submit photo" in str(views.quest_browser(ledger, FIRST, "photo:" + KEY))
    with pytest.raises(Denied):
        photos.form(ledger, str(oid(4)), KEY)
    photos.reconcile(ledger, q["deadline"])
    send(worker, "tool_photo_chat", KEY)
    assert worker.slack.chat_postMessage.call_args.kwargs["channel"] == "CCHAT"
    assert store.get("ledger_quests", KEY)["reward"] == 100
    assert store.get("ledger_quests", "photo-2026-03-09")["tool_id"] == str(oid(311))


def test_zero_checkout_in_service_rollover_and_portal_upload(setup):
    ledger, store, src, worker = setup
    src.data["shops"][0]["disabled"] = True
    src.data["shops"][1]["out_of_service"] = True
    tools = src.data["tools"]
    tools[8]["photos"] = [{"file": "private"}]
    tools[9]["disabled"] = True
    tools[10]["out_of_service"] = True
    tools[11]["open"] = True
    photos.reconcile(ledger)
    q = store.get("ledger_quests", KEY)
    assert q["tool_id"] == str(tools[11]["_id"])
    send(worker, "tool_photo_chat")
    assert worker.slack.chat_postMessage.call_args.kwargs["channel"] == "CCHAT"
    for expected in [100, 120, 144, 173, 208, 250, 300, 360, 432, 500, 500]:
        q = photos.cutoff(ledger, q)
        assert q["reward"] == expected
    tools[11]["last_photo_added_at"] = MONDAY
    assert photos.cutoff(ledger, q)["status"] == "closed"


def enter(setup, actor, token, valid=True):
    ledger, store, _, worker = setup
    form = photos.form(ledger, actor, KEY)
    meta = json.loads(form["private_metadata"])
    photos.submit(ledger, actor, meta, [token])
    photos.submit(ledger, actor, meta, [token])
    key = "tool-photo-" + meta["id"]
    delivery.validation_result(worker, store.get("ledger_evidence", key), valid)
    return key


def test_replacements_cutoff_private_review_and_payout(setup, monkeypatch):
    ledger, store, src, worker = setup
    photos.reconcile(ledger)
    first = enter(setup, FIRST, "F1")
    final = enter(setup, FIRST, "F2")
    assert store.get("ledger_evidence", first)["status"] == "superseded"
    enter(setup, FIRST, "F3", False)
    second = enter(setup, SECOND, "F4")
    src.data["tools"][0]["photos"] = [{"id": "portal"}]
    deadline = store.get("ledger_quests", KEY)["deadline"]
    monkeypatch.setattr(photos, "now", lambda: deadline)
    with pytest.raises(Denied):
        photos.form(ledger, FIRST, KEY)
    photos.reconcile(ledger)
    q = store.get("ledger_quests", KEY)
    assert q["remaining"] == 2
    assert q["entries"][FIRST] == final
    assert q["status"] == "reviewing"
    with pytest.raises(Denied):
        photos.review(ledger, FIRST, final, True, "")
    assert "F2" in str(photos.review_form(ledger, ADMIN, final))
    review_notifications.reconcile(store)
    record = store.get("ledger_evidence", final)
    notice = store.get("ledger_outbox", record["review_notice_job_id"])
    _, _, facts = review_notifications.locate(store, notice["payload"])
    _, blocks = review_notifications.render(notice["payload"], facts)
    assert "Review photo" in str(blocks) and "F2" in str(blocks)
    monkeypatch.setattr(delivery, "read_image", lambda *_: b"jpeg")
    upload = MagicMock(return_value="portal-copy")
    monkeypatch.setattr(delivery, "upload", upload)
    for key in (final, second):
        photos.review(ledger, ADMIN, key, True, "")
        job = send(worker, "tool_photo_import", key)
        worker.outbox(job)
        assert store.get("ledger_evidence", key)["portal_photo_id"] == "portal-copy"
        with pytest.raises(Denied):
            photos.review(ledger, ADMIN, key, True, "")
    assert upload.call_count == 2
    assert store.get("ledger_evidence", final)["photo"]["id"] == "F2"
    assert store.get("ledger_quests", KEY)["status"] == "closed"
    for member in (FIRST, SECOND):
        assert int(ledger.participant(member)["xp"]) == 100


def test_failed_import_can_be_rejected_and_tool_reoffered(setup, monkeypatch):
    ledger, store, src, worker = setup
    src.data["tools"] = src.data["tools"][:1]
    photos.reconcile(ledger)
    key = enter(setup, FIRST, "F1")
    photos.reconcile(ledger, photos.next_week(MONDAY))
    assert not photos.choose(ledger, MONDAY)
    photos.review(ledger, ADMIN, key, True, "")
    monkeypatch.setattr(delivery, "read_image", MagicMock(side_effect=delivery.BadPhoto))
    send(worker, "tool_photo_import", key)
    assert store.get("ledger_evidence", key)["status"] == "import_failed"
    photos.review(ledger, ADMIN, key, False, "Unreadable file")
    assert int(ledger.participant(FIRST)["xp"]) == 0
    assert photos.choose(ledger, MONDAY)


def test_validate_owner_and_sign_import(setup, monkeypatch):
    ledger, store, src, worker = setup
    photos.reconcile(ledger)
    data = BytesIO()
    Image.new("RGB", (1, 1)).save(data, "PNG")
    worker.slack.token = "token"
    file = dict(id="F1", mimetype="image/png", size=data.tell(), user="U1",
                url_private_download="https://files.slack.com/private")
    worker.slack.files_info.return_value = {"file": file}
    response = MagicMock()
    response.__enter__.return_value = response
    response.status_code = 200
    response.iter_content.return_value = [data.getvalue()]
    monkeypatch.setattr(delivery.requests, "get", MagicMock(return_value=response))
    row = {"member_id": FIRST, "photo": {"id": "F1"}, "_id": "tool-photo-test"}
    assert delivery.read_image(worker, row) == data.getvalue()
    file["user"] = "U2"
    with pytest.raises(delivery.BadPhoto):
        delivery.read_image(worker, row)
    post = MagicMock()
    post.return_value.status_code = 201
    post.return_value.json.return_value = {"photoId": "copy"}
    monkeypatch.setattr(delivery.requests, "post", post)
    assert delivery.upload(store.get("ledger_quests", KEY), row, b"jpeg") == "copy"
    assert "X-Ledger-Signature" in post.call_args.kwargs["headers"]
    assert "F1" not in post.call_args.kwargs["data"].decode()


@pytest.mark.parametrize("replacement_valid", [True, False])
def test_newest_valid_photo_wins_out_of_order(setup, replacement_valid):
    ledger, store, _, worker = setup
    photos.reconcile(ledger)
    attempts = []
    for token in ["F1", "F2"]:
        meta = json.loads(photos.form(ledger, FIRST, KEY)["private_metadata"])
        photos.submit(ledger, FIRST, meta, [token])
        attempts.append(store.get("ledger_evidence", "tool-photo-" + meta["id"]))
    delivery.validation_result(worker, attempts[1], replacement_valid)
    delivery.validation_result(worker, attempts[0], True)
    q = store.get("ledger_quests", KEY)
    assert not q["validating"]
    assert q["entries"] == {FIRST: attempts[int(replacement_valid)]["_id"]}


def test_slack_submit_and_private_review(setup, monkeypatch):
    from ledger.slack_app import SlackUI
    ledger, store, _, worker = setup
    ui = SlackUI(ledger, worker.composer)
    client = worker.slack
    photos.reconcile(ledger)
    submitter = {"trigger_id": "one", "user": {"id": "U1"}}
    ui.action({**submitter, "actions": [{"action_id": "tool_photo_form", "value": KEY}]}, client)
    form = client.views_open.call_args.kwargs["view"]
    form["state"] = {"values": {"photo": {"photo": {"type": "file_input", "files": [{"id": "F1"}]}}}}
    assert ui.submission({**submitter, "view": form}, client) == {}
    monkeypatch.setattr(delivery, "read_image", lambda *_: b"jpeg")
    assert worker.step("ledger_outbox", kinds=["tool_photo_validate"])
    q = store.get("ledger_quests", KEY)
    entry = q["entries"][FIRST]
    photos.reconcile(ledger, q["deadline"])
    client.conversations_info.return_value = {"channel": {"is_private": True, "is_member": True}}
    assert worker.step("ledger_outbox", kinds=["review_notice"])
    post = client.chat_postMessage.call_args.kwargs
    assert post["channel"] == "CREVIEW"
    button = post["blocks"][-1]["elements"][0]
    assert button["value"] == entry
    reviewer = {"trigger_id": "two", "user": {"id": "U10"}}
    ui.action({**reviewer, "actions": [button]}, client)
    review = client.views_open.call_args.kwargs["view"]
    review["state"] = {"values": {
        "decision": {"decision": {"type": "static_select", "selected_option": {"value": "reject"}}},
        "reason": {"reason": {"type": "plain_text_input", "value": "Wrong tool"}}}}
    assert ui.submission({**reviewer, "view": review}, client) == {}
    assert store.get("ledger_evidence", entry)["status"] == "rejected"


def test_no_deliverable_dms_falls_back_to_chat(setup):
    ledger, store, src, worker = setup
    src.data["tool_checkouts"].append(dict(_id=oid(410), member_id=oid(1), tool_id=oid(311)))
    photos.reconcile(ledger)
    ledger.leave(FIRST)
    send(worker, "tool_photo_dm")
    send(worker, "tool_photo_chat")
    assert worker.slack.chat_postMessage.call_args.kwargs["channel"] == "CCHAT"


def test_cutoff_waits_for_timely_submission_and_honors_consent(setup, monkeypatch):
    ledger, store, _, worker = setup
    photos.reconcile(ledger)
    meta = json.loads(photos.form(ledger, FIRST, KEY)["private_metadata"])
    photos.submit(ledger, FIRST, meta, ["F1"])
    monkeypatch.setattr(photos, "now", lambda: photos.next_week(MONDAY))
    photos.reconcile(ledger)
    assert store.get("ledger_quests", KEY)["week"] == 1
    ledger.leave(FIRST)
    send(worker, "tool_photo_validate")
    photos.reconcile(ledger)
    assert store.get("ledger_quests", KEY)["week"] == 2
    assert not store.get("ledger_quests", KEY)["entries"]


@pytest.mark.mongo_integration
@pytest.mark.skipif(not os.getenv("LEDGER_TEST_MONGO_URI"), reason="Requires a disposable replica set")
def test_live_projection_and_atomic_payout(setup, monkeypatch):
    from ledger.domain import Ledger
    from ledger.sources import Sources
    from ledger.storage import connect
    _, _, src, original = setup
    db = connect(os.environ["LEDGER_TEST_MONGO_URI"], "ledger_test_photos_" + uuid4().hex)
    try:
        db.indexes()
        for collection in ("shops", "tools", "slack_users", "members"):
            db.db[collection].insert_many(src.data[collection])
        db.db.tools.update_one({"_id": oid(311)}, {"$set": {"photos": [{"file": "private"}]}})
        live = Sources(db.db)
        projected, = live.photo_tools(str(oid(311)))
        assert projected["has_photo"] and "photos" not in projected
        ledger = Ledger(db, live)
        ledger.seed()
        db.put("ledger_channels", {"_id": "chat", "kind": "channel", "channel_id": "CCHAT", "slot": 0})
        for i in range(1, 7):
            db.put("ledger_channels", {"_id": f"rank:{i}", "kind": "channel", "channel_id": f"CRANK{i}", "slot": i})
        ledger.join(FIRST)
        ledger.join(ADMIN)
        worker = Worker(ledger, original.composer, original.slack)
        photos.reconcile(ledger)
        key = enter((ledger, db, live, worker), FIRST, "F1")
        photos.reconcile(ledger, photos.next_week(MONDAY))
        photos.review(ledger, ADMIN, key, True, "")
        monkeypatch.setattr(delivery, "read_image", lambda *_: b"jpeg")
        monkeypatch.setattr(delivery, "upload", lambda *_: "copy")
        assert worker.step("ledger_outbox", kinds=["tool_photo_import"])
        assert db.get("ledger_evidence", key)["status"] == "approved"
        assert int(ledger.participant(FIRST)["xp"]) == 100
    finally:
        db.db.client.drop_database(db.db.name)
        db.db.client.close()
