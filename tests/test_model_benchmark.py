import json
import subprocess
import sys
import time
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest

from ledger import llm_metrics
from ledger.benchmark import control, docker, runner, sampler
from ledger.benchmark.__main__ import Simulation, checked, main
from ledger.benchmark.cases import MIX, build, digest, prepare, query_call, text_only_dataset
from ledger.benchmark.evaluate import similarity, validate
from ledger.benchmark.report import compare, save
from ledger.messages import ChatAPI, ChatTransportError


@pytest.mark.parametrize(("diagnostic", "guidance"), [
    ("ModuleNotFoundError: No module named 'ledger.benchmark'", "Rebuild and recreate"),
    ("/usr/local/bin/python: No module named ledger.benchmark.control", "Rebuild and recreate"),
    ("RuntimeError: The shared Ledger log directory must be readable and writable", "UID 10001"),
    ("PermissionError: [Errno 13] Permission denied", "LEDGER_LLM_LOG_DIR"),
    ("OSError: [Errno 30] Read-only file system", "read-only"),
    ("OSError: [Errno 28] No space left on device", "free space"),
    ("Unrecognized failure", "Check the container"),
])
def test_capture_diagnoses_failed_container_without_exposing_output(monkeypatch, diagnostic, guidance):
    container = "abc123" * 10 + "abcd"

    def fail(cmd, **kwargs):
        assert cmd == ["docker", "exec", container, "python", "-m", "ledger.benchmark.control", "capture", "86400"]
        return subprocess.CompletedProcess(cmd, 1, stdout="private sample", stderr="sensitive value\n" + diagnostic)

    monkeypatch.setattr(docker.subprocess, "run", fail)
    with pytest.raises(docker.ControlError) as error:
        docker.control(container, "capture", "86400")
    message = str(error.value)
    assert "capture" in message and "exit 1" in message and guidance in message
    assert f"docker exec {container} python -m ledger.benchmark.control check" in message
    assert "sensitive value" not in message and "private sample" not in message


def test_docker_diagnostics_remain_private_for_other_exec_commands(monkeypatch):
    def fail(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="private", stderr="PermissionError: private")

    monkeypatch.setattr(docker.subprocess, "run", fail)
    with pytest.raises(RuntimeError) as error:
        docker.docker("exec", "ai", "python3", "-c", "probe")
    assert str(error.value) == "Docker exec failed (exit 1)"


@pytest.fixture(scope="module")
def cases():
    return prepare(50)


def test_fixed_mix_reproducible_without_private_data(cases):
    assert Counter(case["group"] for case in cases["cases"]) == MIX
    assert len({digest(case["request"]) for case in cases["cases"]}) == 50
    assert prepare(50)["sha256"] == cases["sha256"]
    small = prepare(20)
    assert len(small["cases"]) == 20
    assert {case["group"] for case in small["cases"]} == set(MIX)
    assert all("model" not in case["request"] for case in cases["cases"])
    with pytest.raises(ValueError):
        prepare(51)


def test_validation_and_reporting_of_fallback_and_tool_calls(cases):
    suggestion = cases["cases"][12]
    original = runner.mock_reply(suggestion, False)
    good = validate(suggestion, original)
    assert good["status"] == "accepted" and "Band Saw" in good["rendered"]
    original["choices"][0]["message"]["content"] = '["Missing slot"]'
    assert validate(suggestion, original)["status"] == "fallback"
    chat = cases["cases"][0]
    data = runner.mock_reply(chat, False)
    assert validate(chat, data)["status"] == "accepted"
    data["choices"][0]["message"]["tool_calls"].append(query_call())
    assert validate(chat, data)["status"] == "fallback"
    data["choices"][0]["message"]["tool_calls"] = [query_call()]
    data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] = "delete"
    assert validate(chat, data)["status"] == "fallback"
    quest = build("quest", 0)
    bad = runner.mock_reply(quest, False)
    bad["choices"][0]["message"]["content"] = "{}"
    assert validate(quest, bad)["status"] == "repair needed"
    assert validate(quest, runner.mock_reply(quest, False))["status"] == "accepted"
    caption = build("caption", 0)
    data = runner.mock_reply(caption, False)
    data["choices"][0]["message"]["content"] = "x" * 501
    assert validate(caption, data)["status"] == "rejected"


def test_capture_never_writes_source_fields(tmp_path, monkeypatch, cases):
    monkeypatch.setenv("LEDGER_LLM_LOG_DIR", str(tmp_path))
    sample_file = tmp_path / control.SAMPLES
    body = deepcopy(cases["cases"][4]["request"])
    secret = "RavenPrivate abc123@example.org"
    body["messages"][1]["content"] = secret
    body["messages"][-1]["content"] = secret
    body["messages"][0]["content"] += secret
    body["tools"][0]["function"]["description"] = secret
    monkeypatch.setattr(ChatAPI, "_send", lambda *_: {"choices": [{"finish_reason": "stop",
                                                                    "message": {"content": secret}}]})
    api = ChatAPI("http://unused", "example")
    with llm_metrics.capture("conversation"):
        api.tool_response(body["messages"], body["tools"])
    assert not sample_file.exists()
    control.main("capture", "60")
    with llm_metrics.capture("conversation"):
        api.tool_response(body["messages"], body["tools"])
    sampler.observe("unknown", body, 15)
    sampler.observe("ticket_caption", {"stream": False, "messages": [
        {"role": "system", "content": secret},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": secret}}]}],
        "max_tokens": 128, "temperature": .2}, 10)
    control.main("finish")
    saved = sample_file.read_text()
    assert secret not in saved and "example.org" not in saved and "image_url" not in saved
    samples = [json.loads(line) for line in saved.splitlines()]
    assert samples[0]["followup"] and samples[1] is None
    data = prepare(20, samples)
    assert data["sampled"] == 2 and data["skipped"] == 1
    assert secret not in json.dumps(data)
    assert [m["role"] for m in data["cases"][0]["request"]["messages"]] == ["system", "user", "assistant", "tool"]
    sampler.observe("conversation", body, 15)
    assert sample_file.read_text() == saved


@pytest.mark.parametrize("kind,group", [("checkout_suggestion", "beginner"), ("checkout_suggestion", "general"),
                                        ("guidance", "guidance"), ("avatar_prompt", "avatar"),
                                        ("rank_up", "announcement"), ("quest_proposal", "quest"),
                                        ("knowledge_summary", "knowledge")])
def test_shape_matches_real_ledger_builder(kind, group):
    case = build(group, 0)
    sample = sampler.shape(kind, case["request"], case["deadline"])
    assert sample["group"] == group
    new = build(group, 0, sample)
    assert new["request"]["messages"][0] == case["request"]["messages"][0]
    assert new["request"]["max_tokens"] == case["request"]["max_tokens"]


def test_hold_preserves_work_and_opt_out(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_LLM_LOG_DIR", str(tmp_path))
    (tmp_path / control.HOLD).write_text("fixture")
    calls = []

    class Worker:
        def step(self, collection, **filters):
            calls.append((collection, filters))
            return True

    worker = Worker()
    for kind in ("conversation", "avatar_generate", "suggestion_render", "message"):
        assert not control.step(worker, "ledger_outbox", kinds=[kind])
    assert not control.step(worker, "ledger_inbox", kinds=["engagement"])
    assert calls == []
    assert control.step(worker, "ledger_inbox", exclude=["engagement"])
    assert "command" in calls[-1][1]["exclude"]
    assert control.step(worker, "ledger_outbox", kinds=["remove", "invite", "intro_maintain"])
    assert "remove" in calls[-1][1]["kinds"]
    with pytest.raises(ChatTransportError):
        ChatAPI("http://unused", "x").complete([])
    with pytest.raises(RuntimeError):
        control.release(tmp_path, "other")
    control.release(tmp_path, "fixture")
    assert control.step(worker, "ledger_outbox", kinds=["conversation"])


@pytest.mark.skipif(sys.platform != "linux", reason="Compose hosts use Linux directory locking")
def test_drain_waits_for_admitted_job(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_LLM_LOG_DIR", str(tmp_path))
    with control.admission() as allowed:
        assert allowed
        thread = Thread(target=control.hold, args=(tmp_path, "fixture", 4))
        thread.start()
        for _ in range(100):
            if (tmp_path / control.HOLD).exists():
                break
            time.sleep(.01)
        assert (tmp_path / control.HOLD).exists() and thread.is_alive()
        with control.admission() as nested:
            assert nested
    thread.join(2)
    assert not thread.is_alive()
    with control.admission() as allowed:
        assert not allowed


def test_compare_flags_meaningful_near_matches():
    text = "You should visit the makerspace next Saturday and join one of the 12 open activities."
    assert similarity(text, text)[0] == "identical"
    other = text.replace("should", "should not").replace("12", "14")
    assert similarity(text, other) == ("near match", ["numbers changed", "negations changed"])
    assert similarity("", "")[0] == "unavailable"
    assert "candidate failed or missing" in compare({"status": "accepted"}, {"status": "timeout"})["flags"]


@pytest.mark.parametrize("command", ["run", "simulate"])
@pytest.mark.parametrize("artifact", [None, "report.html", "recovery.json"])
def test_used_output_is_preserved_before_host_preparation(tmp_path, cases, monkeypatch, capsys, command, artifact):
    path = tmp_path / "comparison 01"
    path.mkdir()
    if artifact:
        (path / artifact).write_text("previous run")
    dataset = tmp_path / "cases.json"
    save(dataset, cases)
    for host in (docker.DockerHost, Simulation):
        monkeypatch.setattr(host, "prepare", lambda self: pytest.fail("output collision must stop before preparation"))
    with pytest.raises(SystemExit) as failure:
        main([command, "--dataset", str(dataset), "--output", str(path)])
    captured = capsys.readouterr()
    assert failure.value.code == 2 and "Saving to" not in captured.out
    assert "already exists" in captured.err and str(path) in captured.err
    if artifact == "recovery.json":
        assert "previous run has ended" in captured.err and "ledger-benchmark.sh recover" in captured.err
        assert "omit --output" not in captured.err
    else:
        assert "omit --output" in captured.err
    assert {f.name: f.read_text() for f in path.iterdir()} == ({artifact: "previous run"} if artifact else {})


def test_text_only_simulation_replays_the_same_44_frozen_requests(cases, tmp_path, capsys):
    dataset = deepcopy(cases)
    for group in ("conversation", "caption"):
        next(c for c in dataset["cases"] if c["group"] == group)["source"] = "fictionalized production"
    dataset.update(sampled=2, skipped=3, sha256=digest(dataset["cases"]))
    path = tmp_path / "cases.json"
    save(path, dataset)
    original = path.read_bytes()
    root = tmp_path / "text"
    main(["simulate", "--dataset", str(path), "--text-only", "--output", str(root), "--concurrent", "2"])
    assert "44 prompts per model" in capsys.readouterr().err
    assert path.read_bytes() == original
    subset = checked(root / "dataset.json")
    expected = [c for c in dataset["cases"] if c["group"] != "caption"]
    assert len(expected) == 44 and subset["cases"] == expected
    assert subset["source_sha256"] == dataset["sha256"] and subset["sha256"] == digest(expected)
    assert subset["sampled"] == 1 and subset["skipped"] == 4
    assert subset["excluded_image_ids"] == [f"caption-{i:02d}" for i in range(1, 7)]
    assert text_only_dataset(subset) == subset
    results = json.loads((root / "results.json").read_text(encoding="utf-8"))
    assert results["dataset"] == subset
    assert [m["role"] for m in results["models"]] == ["baseline", "candidate"]
    for model in results["models"]:
        assert len(model["passes"]) == 2
        for run in model["passes"]:
            assert [(r["id"], r["request_sha256"]) for r in run["rows"]] == [
                (c["id"], digest(c["request"])) for c in expected]
    html = (root / "report.html").read_text(encoding="utf-8")
    assert "Text only" in html and "6 image prompts excluded" in html and "data:image/png" not in html


def test_text_only_filters_by_actual_content_and_checks_source_first(cases, tmp_path):
    dataset = deepcopy(cases)
    image = next(c for c in dataset["cases"] if c["group"] == "caption")
    image["group"] = "conversation"
    dataset["cases"][0]["request"]["messages"].append(
        {"role": "user", "content": [{"type": "text", "text": "Keep this."}]})
    path = tmp_path / "cases.json"
    save(path, dataset)
    with pytest.raises(ValueError, match="modified dataset"):
        main(["check", "--dataset", str(path), "--text-only"])
    dataset["sha256"] = digest(dataset["cases"])
    subset = text_only_dataset(dataset)
    assert image["id"] in subset["excluded_image_ids"]
    assert dataset["cases"][0] in subset["cases"]
    with pytest.raises(ValueError, match="at least 20"):
        text_only_dataset(prepare(20))


@pytest.mark.parametrize("command", ["check", "run"])
def test_older_gb10_keeps_full_vision_guard_and_accepts_explicit_text_only(
        command, cases, tmp_path, monkeypatch, capsys):
    path = tmp_path / "cases.json"
    save(path, cases)
    args = [command, "--dataset", str(path)]
    monkeypatch.setattr(docker.platform, "system", lambda: "Linux")
    monkeypatch.setattr(docker.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(docker.subprocess, "check_output", lambda *a, **kw: "NVIDIA GB10, 580.99, GPU-0")
    monkeypatch.setattr(docker, "docker", lambda *a, **kw: pytest.fail("Should not contact Docker"))
    if command == "run":
        args.extend(["--output", str(tmp_path / "full")])
    with pytest.raises(docker.DriverError, match="580.99.*R595.*--text-only"):
        main(args)
    if command == "run":
        assert not (tmp_path / "full" / "recovery.json").exists()
        args[-1] = str(tmp_path / "text")

    def reached_preflight():
        raise RuntimeError("driver check passed")

    monkeypatch.setattr(docker.memory, "processes", reached_preflight)
    with pytest.raises(RuntimeError, match="driver check passed"):
        main([*args, "--text-only"])
    assert "44 prompts per model" in capsys.readouterr().err

    # Replaying a saved subset must use the same mode as the original run.
    subset = tmp_path / "subset.json"
    save(subset, text_only_dataset(cases))
    args[2] = str(subset)
    if command == "run":
        args[-1] = str(tmp_path / "replay")
    with pytest.raises(RuntimeError, match="driver check passed"):
        main(args)
    assert "44 prompts per model" in capsys.readouterr().err


def test_check_rejects_inconsistent_text_only_metadata(cases, tmp_path):
    path = tmp_path / "cases.json"
    subset = text_only_dataset(cases)
    save(path, {**cases, "text_only": True, "excluded_image_ids": [], "source_sha256": cases["sha256"]})
    with pytest.raises(ValueError, match="Image request in a text-only dataset"):
        checked(path)
    save(path, {**subset, "excluded_image_ids": [subset["cases"][0]["id"]]})
    with pytest.raises(ValueError, match="text-only dataset metadata"):
        checked(path)
    subset.pop("excluded_image_ids")
    save(path, subset)
    with pytest.raises(ValueError, match="text-only dataset metadata"):
        checked(path)


def test_text_only_still_enforces_unconditional_driver_floor_for_both_profiles():
    for spec in ({"candidate": {"gb10_driver": 595}}, {"baseline": {"gb10_driver": 595}}):
        host = docker.DockerHost(**spec, text_only=True)
        with pytest.raises(docker.DriverError, match="R595"):
            host.check_driver("NVIDIA GB10, 580.99, GPU-0")
        host.check_driver("NVIDIA GB10, 595.01, GPU-0")
        host.check_driver("NVIDIA H100, 580.99, GPU-0")


def test_complete_simulation_pairs_exact_inputs_and_no_html_injection(tmp_path):
    path = tmp_path / "run"
    dataset = prepare(20)
    dataset["cases"][0]["request"]["messages"][-1]["content"] = "</pre><script>alert(1)</script>"
    dataset["sha256"] = digest(dataset["cases"])
    report = runner.execute(Simulation(), dataset, path, concurrency=3)
    assert checked(path / "dataset.json") == dataset
    left, right = report["models"]
    for a, b in zip(left["passes"], right["passes"], strict=True):
        assert len(a["rows"]) == len(b["rows"]) == 20
        assert [r["request_sha256"] for r in a["rows"]] == [r["request_sha256"] for r in b["rows"]]
        assert a["summary"]["all"]["outcomes"].keys() <= {"accepted", "skipped"}
        assert b["summary"]["all"]["outcomes"]["fallback"] == 1
        assert a["decode_tokens_per_second"] == pytest.approx(16/.18)
    assert len((path / "attempts.jsonl").read_text().splitlines()) == 80
    html = (path / "report.html").read_text(encoding="utf-8")
    assert "SIMULATION" in html and "candidate failed" in html and "<script>" not in html
    assert "data:image/png;base64," in html
    assert json.loads((path / "results.json").read_text(encoding="utf-8"))["restoration"] == "simulated"
    dataset["cases"].pop()
    save(tmp_path / "changed.json", dataset)
    with pytest.raises(ValueError):
        checked(tmp_path / "changed.json")


@pytest.mark.parametrize("failure", ["load", "interrupt", "recovery"])
def test_failure_restores_or_marks_recovery(tmp_path, failure):
    events = []

    class Host(Simulation):
        @contextmanager
        def server(self, model):
            role = model["role"]
            events.append(role)
            with super().server(model) as server:
                if role == "candidate":
                    if failure == "load":
                        raise RuntimeError()
                    if failure == "interrupt":
                        raise KeyboardInterrupt()
                yield server

        def restore(self):
            events.append("restore")
            if failure == "recovery":
                raise RuntimeError()

    path = tmp_path / failure
    with pytest.raises(KeyboardInterrupt if failure == "interrupt" else RuntimeError):
        runner.execute(Host(), prepare(20), path)
    assert events == ["baseline", "candidate", "restore"]
    saved = json.loads((path / "results.json").read_text(encoding="utf-8"))
    assert len(saved["models"][0]["passes"][0]["rows"]) == 20
    assert saved["restoration"] == ("recovery required" if failure == "recovery" else "simulated")


def test_http_transport_forwards_body_and_extracts_metrics():
    posted = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            posted.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"SKIP"},"finish_reason":"stop"}],'
                             b'"usage":{"completion_tokens":2,"decode_ms":200}}')

    case = build("announcement", 0)
    with HTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = Thread(target=http.handle_request, daemon=True)
        thread.start()
        server = docker.Server(f"http://127.0.0.1:{http.server_port}", "example", "local", Event())
        row = runner.one(server, case)
        thread.join(3)
    assert row["status"] == "accepted"
    assert row["decode_tokens_per_second"] == 10
    assert posted == [{**case["request"], "model": "example"}]


def test_docker_restore_order_and_cache_retention(monkeypatch, tmp_path):
    actions = []

    def fake(*args, **kwargs):
        actions.append(args)
        return "test-id" if args[0] == "ps" else ""

    monkeypatch.setattr(docker, "docker", fake)
    host = docker.DockerHost()
    host.journal = tmp_path / "recovery.json"
    host.state = {"temporary": "bench", "owner": "abc", "web": "web", "stopped": ["extra", "ai"],
                  "ai": "ai", "original": "model"}
    save(host.journal, host.state)
    monkeypatch.setattr(host, "healthy", lambda *_: actions.append(("healthy",)))
    host.restore()
    assert actions[1:5] == [("rm", "-f", "test-id"), ("start", "ai"), ("healthy",), ("start", "extra")]
    assert actions[-1][-2:] == ("release", "abc")
    assert not host.journal.exists()
    assert not any("volume" in cmd or "prune" in cmd or "-v" in cmd for cmd in actions)


def test_model_profile_prefetch_uses_named_cache(monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append(args)
        if args[0] == "image":
            return '[{"Id":"sha256:test","Architecture":"arm64"}]'
        return "a" * 40

    monkeypatch.setattr(docker, "docker", fake)
    host = docker.DockerHost()
    host.cache, host.arch = "ledger_huggingface-cache", "arm64"
    spec = json.loads(Path(docker.__file__).with_name("qwen4.json").read_text())
    profile = host.profile(spec)
    assert profile["revision"] == "a"*40
    assert host.cache+":"+docker.CACHE in calls[-1]
    assert "download" in calls[-1]
    assert docker.metric('vllm:num_requests_running{model_name="Qwen"} 0.0', "vllm:num_requests_running") == 0
    assert docker.metric("", "missing") is None


def test_candidate_launch_mounts_the_same_cache_and_removes_only_the_server(monkeypatch):
    commands = []

    def fake(*args, **kwargs):
        commands.append(args)
        return {"run": "candidate-id", "port": "127.0.0.1:31000", "inspect": "true",
                "ps": "candidate-id", "rm": ""}[args[0]]

    @contextmanager
    def monitor(model):
        model["memory"] = {}
        yield Event()

    monkeypatch.setattr(docker, "docker", fake)
    monkeypatch.setattr(docker.memory, "processes", dict)
    monkeypatch.setattr(docker.memory, "monitor", monitor)
    monkeypatch.setattr(docker.memory, "system", dict)
    monkeypatch.setattr(docker.Server, "get", lambda *_: '{"data":[{"id":"next"}]}')
    host = docker.DockerHost()
    host.state = {"owner": "fixture", "temporary": "only-this-container"}
    host.cache = "project_huggingface-cache"
    model = {"model": "next", "image_id": "sha256:fixture", "args": [], "revision": "a"*40}
    with host.server(model) as server:
        assert server.url == "http://127.0.0.1:31000"
    assert host.cache+":"+docker.CACHE in commands[0] and "HF_HUB_OFFLINE=1" in commands[0]
    assert commands[-1] == ("rm", "-f", "candidate-id")
    assert not any("volume" in c or "prune" in c for c in commands)


def test_failed_probe_keeps_recovery_journal_and_hold(monkeypatch, tmp_path):
    host = docker.DockerHost()
    host.journal = tmp_path / "recovery.json"
    host.state = {"temporary": "bench", "owner": "abc", "web": "web", "stopped": ["extra", "ai"],
                  "ai": "ai", "original": "original-model"}
    save(host.journal, host.state)
    commands = []

    def fail(*args):
        raise RuntimeError("probe failed")

    def fake(*args, **kwargs):
        commands.append(args)
        return ""

    monkeypatch.setattr(host, "healthy", fail)
    monkeypatch.setattr(docker, "docker", fake)
    with pytest.raises(RuntimeError, match="probe failed"):
        host.restore()
    assert host.journal.exists() and commands[-1] == ("start", "ai")
    assert not any("release" in c for c in commands)


def test_memory_sampler_marks_unsupported_gpu_counter(monkeypatch):
    model = {}
    monkeypatch.setattr(docker.memory, "processes", lambda: {12: None})
    monkeypatch.setattr(docker.memory, "system", lambda: {"available_mib": 32000, "swap_mib": 12})
    with docker.memory.monitor(model, interval=.01) as inference:
        inference.set()
        for _ in range(100):
            if model["memory"]["samples"]:
                break
            time.sleep(.01)
    assert "inference_gpu_mib" not in model["memory"]
    assert model["memory"]["min_available_mib"] == 32000


def test_warmup_is_separate_and_matched_decode_measurement(tmp_path):
    class Host(Simulation):
        def __init__(self):
            super().__init__()
            self.measurements = iter([(0, 0), (2, 2)])

        def decode(self):
            return next(self.measurements)

    host = Host()
    host.candidate = False
    model = {"passes": [], "role": "baseline"}
    runner.sweep(host, model, [build("avatar", 0), build("caption", 1)], 1, tmp_path)
    assert model["passes"][0]["decode_tokens_per_second"] == 15
    assert len(model["passes"][0]["rows"]) == 2


@pytest.mark.parametrize("text_only", [False, True])
def test_preflight_and_maintenance_use_production_image_without_replacing_it(monkeypatch, tmp_path, text_only):
    shared = {"Destination": "/var/log/makerspace-ledger", "Source": "/custom/logs", "RW": True}

    def service(ident, name):
        return {"Id": ident, "Config": {"Labels": {"com.docker.compose.project": "test",
                                                   "com.docker.compose.service": name},
                                        "Env": ["LEDGER_LLM_BASE_URL=http://ledger-ai:8000/v1"]},
                "Mounts": [shared]}

    web = service("web", "ledger-web")
    ai = service("ai", "ledger-ai")
    ai["Mounts"] = [{"Type": "volume", "Name": "test-cache", "Destination": docker.CACHE, "RW": True}]
    ai["Image"] = "sha256:production"
    ai["Config"]["Cmd"] = ["vllm", "serve", "nvidia/current", "--served-model-name", "alias",
                           "--host", "0.0.0.0", "--port", "8000", "--max-num-seqs", "4"]
    services = [web, ai, service("interactive", "ledger-interactive"), service("image", "ledger-image"),
                service("knowledge", "ledger-knowledge")]
    commands = []

    def fake(*args, **kwargs):
        commands.append(args)
        if args[0] == "compose":
            return "web"
        if args[0] == "inspect":
            return json.dumps([web] if args == ("inspect", "web") else services)
        if args[0] == "ps":
            return " ".join(s["Id"] for s in services) if args[1] == "-q" else ""
        if args[0] == "image":
            return json.dumps([{"Architecture": "arm64", "Id": args[-1]}])
        if args[0] == "run":
            return "b" * 40
        if args[-1] == "check":
            return '{"version":1,"held":false}'
        if args[-1] == "idle":
            return "vllm:num_requests_running 0\nvllm:num_requests_waiting 0"
        return ""

    monkeypatch.setattr(docker.platform, "system", lambda: "Linux")
    monkeypatch.setattr(docker.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(docker, "docker", fake)
    monkeypatch.setattr(docker.subprocess, "check_output", lambda *a, **kw: "NVIDIA GB10, 595.10, GPU-0")
    monkeypatch.setattr(docker.memory, "processes", dict)
    host = docker.DockerHost({"model": "example/next", "image": "vllm:next", "args": [], "gb10_vision_driver": 595},
                             text_only=text_only)
    info = host.prepare()
    assert ("exec", "knowledge", "python", "-m", "ledger.benchmark.control", "check") in commands
    assert info["cache_volume"] == "test-cache"
    assert info["production"]["args"] == ["--max-num-seqs", "4"]
    assert host.profiles["baseline"]["model"] == "nvidia/current"
    flags = ["--language-model-only"] if text_only else []
    assert host.profiles["baseline"]["args"] == ["--max-num-seqs", "4", *flags]
    assert host.profiles["candidate"]["args"] == flags
    assert host.original == "alias"
    assert all(c[0] != "stop" for c in commands)
    host.pause(tmp_path)
    assert [c[-1] for c in commands if c[0] == "stop"] == ["image", "ai"]
    assert host.journal.exists()
    host.restore()
    assert [c[-1] for c in commands if c[0] == "start"] == ["ai", "image"]
    assert commands[-1][-2] == "release"
    assert not host.journal.exists()
