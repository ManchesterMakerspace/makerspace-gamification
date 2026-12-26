from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from ledger import llm_metrics as metrics, suggestions
from ledger.messages import Composer
from ledger.suggestion_text import sentences
from test_messages import server
from test_suggestions import MEMBER, one
from test_worker import worker


def response(content):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1842, "completion_tokens": 96, "total_tokens": 1938},
            "timings": {"predicted_ms": 2400, "predicted_n": 96}}


def test_rates_use_matching_intervals_and_missing_values_are_null():
    data = response("unused")
    row = metrics.measure(data, 3.2, "chat_completion")
    assert row["tokens_per_second"] == 30 and row["decode_tokens_per_second"] == 40
    data["timings"]["predicted_n"] = 84
    assert metrics.measure(data, 3.2, "chat_completion")["decode_tokens_per_second"] == 35
    data["timings"] = {"predicted_per_second": 42.5}
    assert metrics.measure(data, 3.2, "chat_completion")["decode_tokens_per_second"] == 42.5
    data.pop("timings")
    assert metrics.measure(data, 3.2, "chat_completion")["decode_tokens_per_second"] is None
    data["usage"]["decode_ms"] = 1200
    assert metrics.measure(data, 3.2, "chat_completion")["decode_tokens_per_second"] == 80
    for invalid in (None, [], {"completion_tokens": True}, {"completion_tokens": -1},
                    {"completion_tokens": 2 ** 85}, {"completion_tokens": "96"}):
        row = metrics.measure({"usage": invalid}, 3.2, "chat_completion")
        assert row["tokens_per_second"] is row["decode_tokens_per_second"] is None
    assert metrics.measure(data, 0, "chat_completion")["tokens_per_second"] is None
    assert metrics.measure({"count": 92}, 1.0, "tokenize")["tokens_per_second"] is None


def test_saved_suggestion_matches_host_record_and_recheck_does_not_replace_it(env, tmp_path, monkeypatch):
    ledger, store, src, composer, *_ = env
    monkeypatch.setenv("LEDGER_LLM_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(suggestions.candidates, "feed", lambda *_: [])
    src.data["tools"] = []
    w = worker(env)
    content = json.dumps(["You could [[1]].", "You might also [[2]]."])
    with server(response(content)) as (api, calls):
        composer.api = api
        suggestions.request(ledger, MEMBER, "U1", "ask")
        one(w, "suggestion_generate")
        saved = store.get(suggestions.COLLECTION, MEMBER)["generation"]
        assert saved["outcome"] == "generated"
        suggestions.queue(store, "suggestion_generate", MEMBER, "recheck")
        one(w, "suggestion_generate")
        assert len(calls) == 1 and store.get(suggestions.COLLECTION, MEMBER)["generation"] == saved
    text = next(tmp_path.glob("*.jsonl")).read_text()
    assert all(x not in text for x in ("secret", "Maker1", MEMBER, "U1", "actions", "ask a shop approver", sentences([])[0][0]))
    entry = json.loads(text)
    assert saved["llm_calls"] == [entry]
    assert entry["operation"] == "checkout_suggestion" and entry["model"] == "test-model"
    assert entry["tokens_per_second"] > 0 and entry["decode_tokens_per_second"] == 40


def test_fallback_does_not_inherit_generated_metrics_or_leak_errors(env, tmp_path, monkeypatch, caplog):
    _, store, *_ = env
    monkeypatch.setenv("LEDGER_LLM_LOG_DIR", str(tmp_path))
    with server({"error": "private error"}, 503) as (api, _):
        result = Composer(store, api).compose("rank_up", "member", {})
    assert "llm_calls" not in result and result["llm_attempts"][0]["outcome"] == "error"
    text = next(tmp_path.glob("*.jsonl")).read_text()
    assert "private error" not in text and json.loads(text)["tokens_per_second"] is None
    monkeypatch.setenv("LEDGER_LLM_LOG_DIR", str(tmp_path / "missing"))
    with server(response("Good work.")) as (api, calls):
        result = Composer(store, api).compose("rank_up", "member", {})
    assert "LLM performance log unavailable" in caplog.text
    assert len(calls) == 1 and result["llm_calls"][0]["completion_tokens"] == 96


def test_thread_isolation_and_rotation_across_writers(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_LLM_LOG_DIR", str(tmp_path))
    today = datetime.now(timezone.utc).date()
    expired = tmp_path / f"ledger-llm-{today - timedelta(days=30)}.jsonl"
    keep = tmp_path / f"ledger-llm-{today - timedelta(days=29)}.jsonl"
    unrelated = tmp_path / "other-2020-01-01.jsonl"
    for path in (expired, keep, unrelated):
        path.touch()

    def work(i):
        with metrics.capture("conversation") as batch:
            for engine in ("ledger-ai", "anomaly"):
                metrics.record(engine, f"model-{i}", "chat_completion", "success", 200, response("private"), 3.2)
            metrics.record("ledger-ai", f"model-{i}", "tokenize", "success", 200, {"count": 15}, 0.1)
        assert [r["engine"] for r in batch.calls] == ["ledger-ai", "anomaly"]
        assert all(r["model"] == f"model-{i}" for r in batch.calls)

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(work, range(10)))
    assert not expired.exists() and keep.exists() and unrelated.exists()
    logs = (tmp_path / f"ledger-llm-{today}.jsonl").read_text().splitlines()
    assert len(logs) == 30 and all(json.loads(line)["http_status"] == 200 for line in logs)


def test_new_process_appends_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_LLM_LOG_DIR", str(tmp_path))
    for label in ("before", "after"):
        subprocess.run([sys.executable, "-c",
            "import sys; from ledger.llm_metrics import record; "
            "record('ledger-ai', sys.argv[1], 'chat_completion', 'success', 200, {}, 1)", label], check=True)
    entries = [json.loads(line) for f in sorted(tmp_path.glob("*.jsonl")) for line in f.read_text().splitlines()]
    assert [row["model"] for row in entries] == ["before", "after"]


def test_invalid_usage_does_not_block_valid_avatar_prompt():
    payload = response("Useful prompt")
    payload["usage"] = ["invalid"]
    with server(payload) as (api, _):
        result = api.complete_with_usage([])
    assert result["content"] == "Useful prompt" and set(result["usage"].values()) == {None}


def test_compose_maps_configurable_host_path_for_every_ledger_client():
    root = Path(__file__).parents[1]
    services = yaml.safe_load((root / "compose.yaml").read_text())["services"]
    services.update(yaml.safe_load((root / "compose.anomaly.yaml").read_text())["services"])
    for name in ("web", "accounting", "delivery", "channels", "results", "interactive",
                 "suggestions", "engagement", "avatars", "anomaly", "knowledge"):
        service = services["ledger-" + name]
        assert {"type": "bind", "source": "${LEDGER_LLM_LOG_DIR:-/var/log/makerspace-ledger/}",
                "target": service["environment"]["LEDGER_LLM_LOG_DIR"]} in service["volumes"]
    assert services["ledger-suggestions"]["environment"]["LEDGER_SUGGESTIONS_IDLE_POLL_SECONDS"] == (
        "${LEDGER_SUGGESTIONS_IDLE_POLL_SECONDS:-30}")
