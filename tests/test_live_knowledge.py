"""Public Slack exports, live updates and saved evidence use the same thread."""
import json
import zipfile
from datetime import timedelta

import pytest

from ledger.knowledge_index import KnowledgeIndex
from ledger.live_knowledge import capture, process
from ledger.slack_knowledge_import import COLLECTION, KnowledgeImporter, read_export
from ledger.storage import MemoryStore, now
from ledger.worker import Worker
from conftest import oid
from test_knowledge_index import Vectors
from test_slack_knowledge_import import message, summary

ROOT = "10.000001"
REPLY = "11.000001"
THREAD = "T123:C123:" + ROOT
POST = message(ROOT, "How to clean the laser?")
ANSWER = message(REPLY, "Clean the mirrors.", "U456", thread_ts=ROOT)


def export(tmp_path, *rows, **channel):
    path = tmp_path / "public.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("users.json", json.dumps([
            {"id": "U123", "name": "Ada"}, {"id": "U456", "name": "Bea"},
            {"id": "UAPP", "is_bot": True}, {"id": "UFOREIGN", "team_id": "T999"}]))
        archive.writestr("channels.json", json.dumps([{"id": "C123", "name": "shop", **channel}]))
        archive.writestr("shop/2025-01-01.json", json.dumps(rows))
    return path


@pytest.mark.parametrize("channel", [
    {"is_shared": True}, {"is_pending_ext_shared": True}, {"is_ext_shared": True},
    {"is_private": True}, {"is_channel": False}, {"is_im": True}, {"is_mpim": True},
    {"shared_team_ids": ["T123", "T999"]}, {"team_id": "T999"},
])
def test_export_ignores_nonpublic_or_foreign_sources(tmp_path, channel):
    assert read_export(export(tmp_path, POST, **channel), "T123") == []


@pytest.mark.parametrize("change", [
    {"user": "UUNKNOWN"}, {"user": "UAPP"}, {"user": "UFOREIGN"},
    {"user": "USLACKBOT"}, {"bot_profile": {"name": "Bot"}}, {"app_id": "A123"},
    {"team": "T999"}, {"source_team": "T999"}, {"subtype": "unrecognized"},
])
def test_export_rejects_unverifiable_senders(tmp_path, change):
    assert read_export(export(tmp_path, {**POST, **change}), "T123") == []


def test_exclusions_and_workspace_changes_apply_to_existing_and_saved_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("SLACK_TEAM_ID", "T123")
    store = MemoryStore()
    index = KnowledgeIndex(store, None, Vectors())
    importer = KnowledgeImporter(store, summary, index)
    path = export(tmp_path, POST, ANSWER)
    assert importer.import_zip(path, "T123")["ready"] == 1
    evidence = index.retrieve("laser")
    assert index.valid_evidence(evidence)
    monkeypatch.setenv("SLACK_TEAM_ID", "T999")
    assert not index.retrieve("laser") and not index.valid_evidence(evidence)
    monkeypatch.setenv("SLACK_TEAM_ID", "T123")
    monkeypatch.setenv("LEDGER_KNOWLEDGE_EXCLUDED_CHANNELS", "C0, C123 ")
    assert not index.retrieve("laser") and not index.valid_evidence(evidence)
    assert not read_export(path, "T123")
    assert importer.import_zip(export(tmp_path, message("20.000001", "More tips")), "T123")["ready"] == 0
    assert store.count(COLLECTION) == 1


PUBLIC = {"id": "C123", "name": "shop", "is_member": True, "is_channel": True, "is_private": False}


def post(row=POST, **changes):
    return {"channel": "C123", "channel_type": "channel", "team": "T123", **row, **changes}


def change(row=POST, text="Use a lint-free cloth.", revision="13.000001"):
    return post({"type": "message", "subtype": "message_changed", "ts": revision,
                 "previous_message": row, "message": {**row, "text": text, "edited": {"ts": revision}}})


def deleted(row=POST):
    return post({"type": "message", "subtype": "message_deleted", "ts": "14.000001",
                 "deleted_ts": row["ts"], "previous_message": row})


@pytest.fixture
def live(env, monkeypatch):
    monkeypatch.setenv("SLACK_TEAM_ID", "T123")
    monkeypatch.setenv("LEDGER_KNOWLEDGE_LIVE_ENABLED", "true")
    monkeypatch.setenv("LEDGER_KNOWLEDGE_ENABLED", "false")
    ledger, store, _, composer, api, slack = env
    slack.conversations_info.return_value = {"channel": dict(PUBLIC)}
    slack.users_info.side_effect = lambda user: {"user": {
        "id": user, "is_bot": False, "deleted": False, "name": {"U123": "Ada", "U456": "Bea"}[user]}}
    api.tokenize.return_value = 100
    api._request.return_value = json.dumps(summary([POST]))
    index = KnowledgeIndex(store, None, Vectors())
    monkeypatch.setattr(KnowledgeIndex, "from_env", lambda *args: index)
    return Worker(ledger, composer, slack, bot_id="UBOT"), index


def claim(worker):
    job = worker.store.claim("ledger_outbox", now() + timedelta(minutes=5), kinds=["knowledge_update"])
    assert job
    return job


def run(worker):
    job = claim(worker)
    process(worker, job)
    worker.finish("ledger_outbox", job, "done")


def test_live_debounces_without_reply_then_deduplicates_export(live, tmp_path):
    worker, index = live
    capture(worker, post())
    capture(worker, post(ANSWER))
    capture(worker, post(ANSWER))
    store = worker.store
    [job] = store.select("ledger_outbox", {"kind": "knowledge_update"})
    assert job["available_at"] > now() and job["payload"] == {"thread_id": THREAD}
    assert not worker.composer.api._request.called and not index.vectors.documents
    assert not store.exists("ledger_outbox", {"kind": "reply"})
    assert not store.exists("ledger_context")
    run(worker)
    assert worker.composer.api._request.call_count == 1
    row = store.get(COLLECTION, THREAD)
    assert row["live"] and row["status"] == "ready"
    assert [x["text"] for x in row["messages"]] == [POST["text"], ANSWER["text"]]
    assert index.retrieve("laser")[0]["url"] == "https://app.slack.com/archives/C123/p10000001"
    importer = KnowledgeImporter(store, lambda _: pytest.fail("duplicate inference"), index)
    assert importer.import_zip(export(tmp_path, POST, ANSWER), "T123")["unchanged"] == 1
    assert store.count(COLLECTION) == 1 and store.get(COLLECTION, THREAD)["live"]


@pytest.mark.parametrize("change", [{"channel": "D123"}, {"channel_type": "group"}, {"channel": "G123"},
                                    {"type": "app_mention"}, {"user": "USLACKBOT"}, {"bot_id": "B123"},
                                    {"user": "UBOT"}, {"text": "<@UBOT> please answer"},
                                    {"text": "The Ledger, please help"}, {"text": "<@UBOT|bot> answer this"},
                                    {"team": "T999"}, {"is_ext_shared": True}, {"ts": "not a timestamp"}])
def test_ineligible_live_posts_never_reach_slack_or_knowledge(live, change):
    worker, _ = live
    capture(worker, post(**change))
    assert not worker.slack.conversations_info.called and not worker.slack.users_info.called
    assert not worker.store.exists(COLLECTION)


@pytest.mark.parametrize("channel", [{"is_private": True}, {"is_member": False}, {"is_ext_shared": True},
                                     {"is_pending_ext_shared": True}, {"is_channel": None}, {"id": "COTHER"}])
def test_current_channel_visibility_at_capture_and_before_inference(live, channel):
    worker, index = live
    worker.slack.conversations_info.return_value = {"channel": {**PUBLIC, **channel}}
    capture(worker, post())
    assert not worker.store.exists(COLLECTION)
    worker.slack.conversations_info.return_value = {"channel": dict(PUBLIC)}
    capture(worker, post())
    worker.slack.conversations_info.return_value = {"channel": {**PUBLIC, **channel}}
    run(worker)
    assert not worker.composer.api._request.called and not index.retrieve("laser")


@pytest.mark.parametrize("user", [{"is_bot": True}, {"deleted": True}, {"is_bot": None}, {"id": "UOTHER"},
                                  {"team_id": "T999"}, {"is_app_user": True}, {"is_stranger": True}])
def test_rejects_bots_and_unverified_live_senders(live, user):
    worker, _ = live
    worker.slack.users_info.side_effect = None
    worker.slack.users_info.return_value = {"user": {"id": "U123", "is_bot": False, "deleted": False, **user}}
    capture(worker, post())
    assert not worker.store.exists(COLLECTION)


def test_missing_root_and_sensitive_edit_never_sent_or_retained(live):
    worker, index = live
    capture(worker, post(ANSWER))
    run(worker)
    assert not worker.composer.api._request.called
    capture(worker, post())
    run(worker)
    evidence = index.retrieve("laser")
    assert evidence
    capture(worker, change(ANSWER, "Door code is 912345"))
    assert not index.valid_evidence(evidence)
    assert "912345" not in str(worker.store.data)
    run(worker)
    assert worker.composer.api._request.call_count == 1 and not index.vectors.documents


def test_edit_during_generation_cannot_publish_or_lose_new_work(live):
    worker, index = live
    capture(worker, post())
    worker.composer.api._request.side_effect = lambda *args, **kwargs: (
        capture(worker, change()) or json.dumps(summary([POST])))
    run(worker)
    assert not index.retrieve("laser") and not index.vectors.documents
    worker.composer.api._request.side_effect = None
    run(worker)
    assert "lint-free" in worker.composer.api._request.call_args.args[0][-1]["content"]
    assert index.retrieve("laser")
    capture(worker, change(text="outdated", revision="12.000001"))
    assert index.retrieve("laser") and not worker.store.exists("ledger_outbox", {"kind": "knowledge_update", "status": "pending"})


def test_edit_lookup_failure_invalidates_before_retry(live):
    worker, index = live
    capture(worker, post())
    run(worker)
    evidence = index.retrieve("laser")
    assert evidence
    worker.slack.conversations_info.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        capture(worker, change())
    assert not index.valid_evidence(evidence)
    worker.slack.conversations_info.side_effect = None
    capture(worker, change())
    run(worker)
    assert index.retrieve("laser")


def test_deletion_survives_pause_and_old_zip_reimport(live, monkeypatch, tmp_path):
    worker, index = live
    importer = KnowledgeImporter(worker.store, summary, index)
    path = export(tmp_path, POST, ANSWER)
    assert importer.import_zip(path, "T123")["ready"] == 1
    evidence = index.retrieve("laser")
    assert evidence
    monkeypatch.setenv("LEDGER_KNOWLEDGE_LIVE_ENABLED", "false")
    worker.slack.conversations_info.side_effect = TimeoutError
    capture(worker, post(ts="15.000001"))
    capture(worker, deleted(ANSWER))
    assert not index.valid_evidence(evidence)
    importer.import_zip(path, "T123")
    assert "Clean the mirrors" not in str(worker.store.get(COLLECTION, THREAD))
    capture(worker, deleted())
    assert importer.import_zip(path, "T123")["removed"] == 1
    assert not index.retrieve("laser")
    assert worker.store.count(COLLECTION) == 1


def test_interrupted_publication_recovers_without_repeating_qwen(live, monkeypatch):
    worker, index = live
    capture(worker, post())
    job = claim(worker)
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise OSError("offline")
        patch.setattr(index.vectors, "add_texts", unavailable)
        with pytest.raises(OSError):
            process(worker, job)
    assert not index.retrieve("laser")
    worker.finish("ledger_outbox", job, "pending")
    run(worker)
    assert index.retrieve("laser") and worker.composer.api._request.call_count == 1


@pytest.mark.parametrize("already_imported", [True, False])
def test_sparse_deletion_protects_old_and_future_exports(live, tmp_path, already_imported):
    worker, index = live
    importer = KnowledgeImporter(worker.store, summary, index)
    path = export(tmp_path, POST, ANSWER)
    if already_imported:
        assert importer.import_zip(path, "T123")["ready"] == 1
    event = deleted(ANSWER)
    del event["previous_message"]
    capture(worker, event)
    assert not index.retrieve("laser")
    importer.import_zip(path, "T123")
    row = worker.store.get(COLLECTION, THREAD)
    assert row["status"] == "ready" and "Clean the mirrors" not in str(row)
    capture(worker, post(ANSWER))
    assert "Clean the mirrors" not in str(worker.store.get(COLLECTION, THREAD))


def test_unseen_edits_do_not_create_knowledge_when_disabled(live, monkeypatch):
    worker, _ = live
    monkeypatch.setenv("LEDGER_KNOWLEDGE_LIVE_ENABLED", "false")
    capture(worker, change())
    assert not worker.store.exists(COLLECTION)
    assert not worker.store.exists("ledger_outbox", {"kind": "knowledge_update"})


def test_zip_additions_to_live_threads_recheck_channel_before_distilling(live, tmp_path):
    worker, index = live
    capture(worker, post())
    run(worker)
    worker.slack.conversations_info.return_value = {"channel": {**PUBLIC, "is_member": False}}
    importer = KnowledgeImporter(worker.store, lambda _: pytest.fail("unverified mixed source"), index)
    assert importer.import_zip(export(tmp_path, ANSWER), "T123")["pending"] == 1
    run(worker)
    assert not index.retrieve("laser")
    assert worker.composer.api._request.call_count == 1


def test_zip_message_change_and_deletion_invalidate_previous_text(live, tmp_path):
    worker, index = live
    importer = KnowledgeImporter(worker.store, summary, index)
    assert importer.import_zip(export(tmp_path, POST, ANSWER), "T123")["ready"] == 1
    evidence = index.retrieve("laser")
    assert importer.import_zip(export(tmp_path, change(), deleted(ANSWER)), "T123")["ready"] == 1
    assert not index.valid_evidence(evidence)
    importer.import_zip(export(tmp_path, POST, ANSWER), "T123")
    row = worker.store.get(COLLECTION, THREAD)
    assert "Clean the mirrors" not in str(row) and "lint-free" in str(row)


def test_observation_opt_out_keeps_public_evidence_without_profile_or_reply(live, monkeypatch):
    worker, index = live
    profile = worker.ledger.preference_profile(str(oid(1)))
    profile["preferences"]["observation"] = False
    worker.ledger.save_preference_profile(profile)
    worker.slack.users_info.side_effect = lambda user: {"user": {"id": user, "is_bot": False, "deleted": False}}
    worker.event(post(user="U1"), "public-event")
    job = claim(worker)
    worker.outbox(job)
    assert index.retrieve("laser")
    assert not worker.store.exists("ledger_context", {"kind": "message"})
    assert not worker.store.exists("ledger_outbox", {"kind": {"$in": ["reply", "discussion"]}})
    assert not worker.slack.chat_postMessage.called
    monkeypatch.setenv("LEDGER_KNOWLEDGE_EXCLUDED_CHANNELS", "C123")
    worker.event(post(user="U1", ts="17.000001"), "excluded-event")
    assert worker.store.count(COLLECTION) == 1


def test_export_unusable_edit_invalidates_earlier_revision(live, tmp_path):
    worker, index = live
    importer = KnowledgeImporter(worker.store, summary, index)
    importer.import_zip(export(tmp_path, POST), "T123")
    evidence = index.retrieve("laser")
    assert evidence
    importer.import_zip(export(tmp_path, change(text=":wave:")), "T123")
    importer.import_zip(export(tmp_path, POST), "T123")
    assert not index.valid_evidence(evidence)
    assert not index.retrieve("laser")


def test_sparse_delete_in_same_export_screened_before_first_inference(live, tmp_path):
    worker, index = live
    distilled = []
    def record(rows):
        distilled.append([row["ts"] for row in rows])
        return summary(rows)
    importer = KnowledgeImporter(worker.store, record, index)
    deletion = {"subtype": "message_deleted", "deleted_ts": REPLY}
    importer.import_zip(export(tmp_path, POST, ANSWER, deletion), "T123")
    assert distilled == [[ROOT]]


def test_sparse_edit_before_zip_or_without_thread_id(live, tmp_path):
    worker, index = live
    importer = KnowledgeImporter(worker.store, summary, index)
    empty = change(ANSWER, text=":wave:")
    empty["message"].pop("thread_ts")
    empty.pop("previous_message")
    capture(worker, empty)
    importer.import_zip(export(tmp_path, POST, ANSWER), "T123")
    assert "Clean the mirrors" not in str(worker.store.get(COLLECTION, THREAD))


def test_deleted_reply_during_first_write_never_reaches_extraction(live, tmp_path, monkeypatch):
    worker, index = live
    distilled = []
    def record(rows):
        distilled.append([row["ts"] for row in rows])
        return summary(rows)
    importer = KnowledgeImporter(worker.store, record, index)
    original = importer._put
    def put(row, owner, **kwargs):
        if not distilled and row.get("messages") and not worker.store.get(COLLECTION, "T123:C123:" + REPLY):
            capture(worker, post({"type": "message", "subtype": "message_deleted", "deleted_ts": REPLY}))
        return original(row, owner, **kwargs)
    monkeypatch.setattr(importer, "_put", put)
    importer.import_zip(export(tmp_path, POST, ANSWER), "T123")
    assert distilled == [[ROOT]]
