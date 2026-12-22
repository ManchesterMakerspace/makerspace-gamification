from datetime import timedelta
import json

import pytest

from conftest import oid
from ledger import cli, suggestion_candidates as candidates, suggestions
from ledger.domain import Denied
from ledger.result_summaries import SummaryBusy
from ledger.storage import now
from test_suggestions import MEMBER, checkout, one
from test_worker import worker


@pytest.mark.parametrize("run_args", [[], ["--run-id", "checkout-refresh-01"]])
def test_backfill_cli_enrolls_members_and_prints_run_id(env, monkeypatch, capsys, run_args):
    ledger, store, sources, *_ = env
    monkeypatch.setattr(cli, "database_ledger", lambda: ledger)
    monkeypatch.setattr(store, "ready", lambda: None, raising=False)
    monkeypatch.setattr(sources, "ready", lambda: None)
    monkeypatch.setattr("sys.argv", ["ledger", "suggestions-backfill", *run_args])
    cli.main()
    result = json.loads(capsys.readouterr().out)
    assert result["queued"] == len(sources.data["members"])
    assert result["run_id"] and (not run_args or result["run_id"] == run_args[-1])
    assert store.count("ledger_outbox", {"payload.run_id": result["run_id"]}) == result["queued"]


@pytest.mark.parametrize("args", [
    ["suggestions-backfill", "--member", MEMBER],
    ["suggestions-backfill", "--run-id", ""],
    ["suggestions-dry-run", "--run-id", "bulk"],
])
def test_cli_rejects_invalid_backfill_arguments_before_connecting(monkeypatch, args):
    monkeypatch.setattr("sys.argv", ["ledger", *args])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2


@pytest.fixture
def suggestions_worker(env, monkeypatch):
    monkeypatch.setenv("LEDGER_SUGGESTIONS_ENABLED", "true")
    monkeypatch.setenv("LEDGER_OBSERVATION", "false")
    monkeypatch.setattr(candidates, "feed", lambda *_: [])
    return worker(env)


def test_backfill_includes_paid_up_members_and_reads_all_current_checkouts(env, suggestions_worker, monkeypatch):
    ledger, store, src, _, _, slack = env
    stamp = now()
    old = stamp - timedelta(days=120)
    experienced, newcomer, expired, inactive, merged = src.data["members"][:5]
    src.data["members"] = [experienced, newcomer, expired, inactive, merged]
    src.data["slack_users"] = [row for row in src.data["slack_users"] if row["member_id"] == newcomer["_id"]]
    experienced["subscription"] = False
    expired["expirationTime"] = int((stamp - timedelta(days=1)).timestamp() * 1000)
    inactive["status"] = "inactiveMember"
    merged["merged_at"] = stamp
    src.data["tool_checkouts"] = [
        checkout(500, 311, old),
        checkout(501, 321, old, renewed_from_id=oid(490)),
        checkout(502, 331, old, reinstated_from_id=oid(491)),
        checkout(503, 341, old, revoked_at=stamp),
        checkout(504, 351, old, superseded_by_id=oid(501)),
        checkout(505, 312, old, expires_on=stamp - timedelta(days=2)),
    ]
    newcomer_id = str(newcomer["_id"])
    ledger.join(newcomer_id)
    monkeypatch.setenv("LEDGER_OBSERVATION", "true")
    ledger.preferences(newcomer_id, observation=False, arrival_mentions=False)
    store.put("ledger_context", {"_id": "recent", "kind": "suggestion_ref", "slack_id": "U2",
                                "at": stamp, "expires_at": stamp + timedelta(days=30)})

    result = suggestions.backfill(ledger, "historical")
    assert result["queued"] == 2
    for i in range(result["queued"]):
        monkeypatch.setattr(suggestions, "now", lambda: stamp + timedelta(minutes=5 * i))
        one(suggestions_worker, "suggestion_generate")

    rows = {row["_id"]: row for row in store.select(suggestions.COLLECTION)}
    assert set(rows) == {MEMBER, newcomer_id}
    assert rows[MEMBER]["checkout_ids"] == [str(oid(i)) for i in (500, 501, 502)]
    assert rows[newcomer_id]["checkout_ids"] == [] and not rows[newcomer_id]["used_slack"]
    assert all(row["paragraph"] and row["revision"] == 1 for row in rows.values())
    assert not ledger.participant(MEMBER)
    assert not store.select("ledger_outbox", {"kind": "suggestion_delivery"})
    slack.users_info.assert_not_called()
    slack.chat_postMessage.assert_not_called()


def test_backfill_rechecks_eligibility_before_writing_a_paragraph(env, suggestions_worker):
    ledger, store, src, _, api, _ = env
    member = src.data["members"][0]
    src.data["members"] = [member]
    assert suggestions.backfill(ledger, "eligible-at-enrollment")["queued"] == 1
    member["expirationTime"] = int((now() - timedelta(minutes=1)).timestamp() * 1000)

    with pytest.raises(Denied):
        one(suggestions_worker, "suggestion_generate")
    assert not store.get(suggestions.COLLECTION, MEMBER).get("paragraph")
    api.complete.assert_not_called()


@pytest.mark.parametrize("subscribed", [True, False])
def test_backfill_forces_one_revision_per_run_and_preserves_dm_receipt(env, suggestions_worker, subscribed, monkeypatch):
    ledger, store, src, _, api, slack = env
    src.data["members"] = src.data["members"][:1]
    suggestions.request(ledger, MEMBER, "U1", "requested")
    one(suggestions_worker, "suggestion_generate")
    one(suggestions_worker, "suggestion_delivery")
    if not subscribed:
        suggestions.request(ledger, MEMBER, "U1", "stopped", stop=True)
    original = store.get(suggestions.COLLECTION, MEMBER)

    summary = suggestions.backfill(ledger, "winter")
    assert summary == {"run_id": "winter", "queued": 1}
    job = store.claim("ledger_outbox", kinds=["suggestion_generate"])
    assert job["payload"]["member_id"] == MEMBER
    suggestions_worker.outbox(job)
    refreshed = store.get(suggestions.COLLECTION, MEMBER)
    assert refreshed["fingerprint"] == original["fingerprint"]
    assert refreshed["revision"] == original["revision"] + 1
    assert refreshed["dm"] == original["dm"]
    assert api.complete.call_count == 2

    # Reclaim the lease as if the worker stopped after saving but before acknowledging the job.
    replay = store.claim("ledger_outbox", clock=job["available_at"], kinds=["suggestion_generate"])
    assert replay["_id"] == job["_id"] and replay["lease"] != job["lease"]
    suggestions_worker.outbox(replay)
    suggestions_worker.finish("ledger_outbox", replay, "done")
    assert store.get(suggestions.COLLECTION, MEMBER)["revision"] == refreshed["revision"]
    assert api.complete.call_count == 2
    assert suggestions.backfill(ledger, "winter") == summary
    assert store.claim("ledger_outbox", kinds=["suggestion_generate"]) is None

    stamp = now() + timedelta(minutes=5)
    monkeypatch.setattr(suggestions, "now", lambda: stamp)
    suggestions.backfill(ledger, "spring")
    one(suggestions_worker, "suggestion_generate")
    assert store.get(suggestions.COLLECTION, MEMBER)["revision"] == refreshed["revision"] + 1
    assert store.get(suggestions.COLLECTION, MEMBER)["dm"] == original["dm"]
    assert slack.chat_postMessage.call_count == 1


def test_slow_backfill_cannot_overwrite_a_newer_refresh(env, suggestions_worker, monkeypatch):
    ledger, store, src, _, api, _ = env
    member = src.data["members"][0]
    src.data["members"] = [member]
    member["firstname"] = "Robin"
    suggestions.backfill(ledger, "first")
    slow_job = store.claim("ledger_outbox", kinds=["suggestion_generate"])
    suggestions.backfill(ledger, "second")

    def finish_newer_run(*args, **kwargs):
        api.complete.side_effect = None
        # While the first generation is in flight, its owner lock expires.
        monkeypatch.setattr(suggestions, "now", lambda: slow_job["available_at"] + timedelta(minutes=5))
        member["firstname"] = "Sage"
        one(suggestions_worker, "suggestion_generate")
        return api.complete.return_value

    api.complete.side_effect = finish_newer_run
    with pytest.raises(SummaryBusy):
        suggestions_worker.outbox(slow_job)
    saved = store.get(suggestions.COLLECTION, MEMBER)
    assert saved["revision"] == 1 and saved["paragraph"].startswith("Sage,")

    suggestions_worker.finish("ledger_outbox", slow_job, "pending")
    monkeypatch.setattr(suggestions, "now", lambda: slow_job["available_at"] + timedelta(minutes=10))
    one(suggestions_worker, "suggestion_generate")
    saved = store.get(suggestions.COLLECTION, MEMBER)
    assert saved["revision"] == 2 and saved["paragraph"].startswith("Sage,")


def test_backfill_resumes_enumeration_at_last_committed_page(env, monkeypatch):
    ledger, store, src, *_ = env
    template = src.data["members"][0]
    src.data["members"] = [dict(template, _id=oid(i)) for i in range(1, 46)]
    read_page = src.suggestion_page
    cursors = []

    def interrupted_read(name, query, after=None, limit=100):
        cursors.append(after)
        if len(cursors) == 2:
            raise TimeoutError("member read interrupted")
        return read_page(name, query, after, limit)

    monkeypatch.setattr(src, "suggestion_page", interrupted_read)
    with pytest.raises(TimeoutError):
        suggestions.backfill(ledger, "interrupted")
    assert store.count("ledger_outbox", {"kind": "suggestion_generate"}) == 40
    assert suggestions.backfill(ledger, "interrupted") == {"run_id": "interrupted", "queued": 45}
    assert cursors == [None, oid(40), oid(40)]
    jobs = store.select("ledger_outbox", {"kind": "suggestion_generate"})
    assert len(jobs) == 45
    assert {job["payload"]["member_id"] for job in jobs} == {str(oid(i)) for i in range(1, 46)}
    assert store.get("ledger_catalog", "suggestion-scan") is None


@pytest.mark.parametrize("control", ["paused", "disabled"])
def test_backfill_respects_suggestion_controls(env, monkeypatch, control):
    ledger, store, *_ = env
    if control == "paused":
        store.put("ledger_catalog", {"_id": "control", "paused": True})
    else:
        monkeypatch.setenv("LEDGER_SUGGESTIONS_ENABLED", "false")
    with pytest.raises(Denied):
        suggestions.backfill(ledger, "blocked")
    assert not store.select(suggestions.COLLECTION)
    assert not store.select("ledger_outbox", {"kind": "suggestion_generate"})
