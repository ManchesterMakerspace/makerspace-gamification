"""One frozen input set, two sequential servers, recoverable maintenance."""
import http.client
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from ..llm_metrics import measure
from ..messages import ChatTransportError
from .cases import digest, query_call
from .evaluate import validate
from .report import OK, publish, save


class OutputExistsError(FileExistsError):
    """The requested run directory was already in use before preparation."""


def mock_reply(case, candidate):
    group = case["group"]
    content = "Try a small project in the workshop." if candidate else "Try a small project in the workshop!"
    message = {"role": "assistant", "content": content}
    if group in ("general", "beginner"):
        from ..suggestion_text import actions
        message["content"] = json.dumps([f"You could [[{i}]]." for i, _ in
                                         enumerate(actions(case["context"]["choices"]), 1)])
    elif group == "quest":
        disciplines = [] if case["context"]["kind"] == "individual" else [
            {"name": "Design", "expectation": "Show an annotated plan."},
            {"name": "Fabrication", "expectation": "Demonstrate the finished joint."}]
        message["content"] = json.dumps({"title": "Make a sample journal", "description": "Test two materials.",
            "criteria": "Show the results side by side.", "tool_ids": [], "shop_ids": [], "disciplines": disciplines})
    elif group == "knowledge":
        message["content"] = json.dumps({"status": "SKIP", "topic": "", "problem_context": "",
                                         "participants": [], "resolution_decision": "", "action_items": []})
    elif group == "conversation" and case["request"]["messages"][-1]["role"] == "tool":
        message["content"] = "The catalog lists a Band Saw."
    elif group == "conversation" and case["context"]["requires_query"]:
        message.update(content=None, tool_calls=[query_call()])
    if candidate and case["id"] == "beginner-01":
        message["content"] = '["Missing slots"]'
    return {"usage": {"prompt_tokens": 400, "completion_tokens": 16, "decode_ms": 180},
            "choices": [{"message": message, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}]}


def one(server, case):
    row = {"id": case["id"], "group": case["group"], "request_sha256": digest(case["request"])}
    started = time.perf_counter()
    try:
        data = server.send(case)
        elapsed = time.perf_counter()-started
    except (TimeoutError, ChatTransportError, OSError, http.client.HTTPException, ValueError) as exc:
        elapsed = time.perf_counter()-started
        timeout = isinstance(exc, TimeoutError) or elapsed >= case["deadline"] * .99
        status = getattr(exc, "http_status", None)
        return dict(row, status="timeout" if timeout else "transport failure",
                    reason=f"HTTP {status}" if status else type(exc).__name__, http_status=status,
                    elapsed_ms=round(1000*elapsed, 3))
    row.update(measure(data, elapsed, "chat_completion"))
    try:
        choice = data["choices"][0]
        message = choice["message"]
        row["finish_reason"] = choice.get("finish_reason")
        row["answer"] = message.get("content")
        if message.get("tool_calls"):
            row["answer"] = json.dumps(message, ensure_ascii=False, indent=2)
            row["tools"] = [call.get("function") for call in message["tool_calls"]]
        elif not isinstance(row["answer"], str):
            row["answer"] = json.dumps(message, ensure_ascii=False)
        row.update(validate(case, data))
    except (KeyError, IndexError, AttributeError, TypeError, ValueError):
        row.update(status="rejected", reason="Malformed response", answer=json.dumps(data, ensure_ascii=False))
    return row


def sweep(server, model, cases, concurrency, root):
    mode = "sequential" if concurrency == 1 else f"concurrent ×{concurrency}"
    rows = []
    run = {"mode": mode, "rows": rows}
    model["passes"].append(run)
    before = server.decode()
    started = time.perf_counter()
    executor = ThreadPoolExecutor(max_workers=concurrency)
    try:
        for row in executor.map(lambda case: one(server, case), cases):
            rows.append(row)
            with (root / "attempts.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"role": model["role"], "mode": mode, **row}) + "\n")
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    seconds = time.perf_counter()-started
    after = server.decode()
    run.update(seconds=seconds, requests_per_minute=60*sum(r["status"] in OK for r in rows)/seconds)
    if all(row.get("completion_tokens") is not None for row in rows):
        tokens = sum(row["completion_tokens"] for row in rows)
        run["output_tokens_per_second"] = tokens / seconds
        if before and after and after[1]-before[1] == len(rows) and after[0] > before[0]:
            # vLLM emits the first token at prefill. Only count subsequent tokens.
            run["decode_tokens_per_second"] = sum(max(r["completion_tokens"]-1, 0) for r in rows)/(after[0]-before[0])
            run["decode_source"] = "vLLM request_decode_time_seconds"
        elif all(r.get("decode_ms") and r.get("decode_tokens") is not None for r in rows):
            run["decode_tokens_per_second"] = 1000*sum(r["decode_tokens"] for r in rows)/sum(r["decode_ms"] for r in rows)
            run["decode_source"] = "response timings"
    if all(r["status"] in ("timeout", "transport failure") for r in rows):
        raise RuntimeError("No model requests completed")


def execute(host, dataset, root: Path, concurrency=1):
    cases = dataset["cases"]
    if not 20 <= len(cases) <= 50 or dataset["sha256"] != digest(cases):
        raise ValueError("Invalid dataset size or checksum")
    if not 1 <= concurrency <= 32:
        raise ValueError("Concurrency must be between 1 and 32")
    try:
        root.mkdir(parents=True, exist_ok=False, mode=0o700)
    except FileExistsError as exc:
        raise OutputExistsError(f"Benchmark output already exists at {root}") from exc
    print(f"Saving to {root.resolve()}", flush=True)
    save(root / "dataset.json", dataset)
    report = {"started": datetime.now(UTC).isoformat(), "simulated": host.simulated,
              "dataset": dataset, "models": [], "restoration": "no changes"}
    phase = "preparation"
    active = False
    try:
        report["host"] = host.prepare()
        phase = "drain"
        active = True
        host.pause(root)
        for role in ("baseline", "candidate"):
            phase = f"load {role}"
            print(phase, flush=True)
            model = {"role": role, "passes": [], **host.profiles[role]}
            report["models"].append(model)
            start = time.monotonic()
            with host.server(model) as server:
                model["startup_s"] = time.monotonic()-start
                phase = f"warm up {role}"
                start = time.monotonic()
                server.warmup()
                model["warmup_s"] = time.monotonic()-start
                phase = f"measure {role}"
                sweep(server, model, cases, 1, root)
                if concurrency > 1:
                    sweep(server, model, cases, concurrency, root)
                phase = f"unload {role}"
            save(root / (role + ".json"), model)
    except BaseException as exc:
        report["error"] = f"{phase} failed ({type(exc).__name__})"
        if isinstance(exc, RuntimeError):
            report["error"] += " " + str(exc)[:200]
        raise
    finally:
        try:
            if active:
                report["restoration"] = "recovery required"
                host.restore()
                report["restoration"] = "simulated" if host.simulated else "original model healthy, queues released"
        finally:
            publish(root, report)
    return report
