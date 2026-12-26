"""Host-only Docker lifecycle. Production containers are stopped and started by ID, never replaced."""
import json
import os
import platform
import re
import secrets
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from ..messages import ChatAPI
from . import memory
from .report import save

CACHE = "/root/.cache/huggingface"
WORKERS = {"ledger-accounting", "ledger-delivery", "ledger-engagement", "ledger-results",
           "ledger-avatars", "ledger-interactive", "ledger-channels", "ledger-suggestions", "ledger-knowledge",
           "ledger-web"}
EXTRAS = {"ledger-anomaly", "metabase-anomaly", "ledger-image"}
LABEL = "org.makerspace.ledger.benchmark"

# This helper runs in the model's image. Keep downloads in the named production
# cache, independent of the lifetime of the helper and either benchmark server.
PREFETCH = """
import json, pathlib, sys
from huggingface_hub import snapshot_download
model, revision, mode = sys.argv[1:]
path = pathlib.Path(snapshot_download(model, revision=revision, local_files_only=mode == 'cached',
    ignore_patterns=['*.gguf', '*.pth', 'original/*', 'onnx/*']))
if not (path/'config.json').is_file() or not (path/'tokenizer_config.json').is_file():
    raise RuntimeError('Incomplete model configuration')
index = path/'model.safetensors.index.json'
shards = set(json.loads(index.read_text())['weight_map'].values()) if index.exists() else {'model.safetensors'}
if not shards or any(not (path/name).stat().st_size for name in shards):
    raise RuntimeError('Incomplete model weights')
print(path.name)
"""

PROBE = """
import json, os, sys, urllib.request
url='http://127.0.0.1:8000'
headers={'Authorization':'Bearer '+os.environ['VLLM_API_KEY'], 'Content-Type':'application/json'}
def request(path, body=None):
    req=urllib.request.Request(url+path, data=json.dumps(body).encode() if body else None, headers=headers)
    return urllib.request.urlopen(req, timeout=30).read()
if sys.argv[1]=='idle':
    print(request('/metrics').decode())
else:
    response=json.loads(request('/v1/chat/completions',dict(model=sys.argv[1],messages=[dict(role='user',content='Reply OK.')],
        max_tokens=32,temperature=0,chat_template_kwargs={'enable_thinking':False})))
    if not response['choices'][0]['message']['content'].strip():
        raise RuntimeError('Empty health response')
"""


class DriverError(RuntimeError):
    """The GB10 host driver is too old for the selected benchmark profiles."""


class ControlError(RuntimeError):
    """Safe operator guidance for a failed benchmark command inside Ledger."""


def control_error(container, operation, result):
    # Old images cannot return structured errors. Match known diagnostics but
    # never forward arbitrary output, which can include credentials or samples.
    stderr = result.stderr
    if "No module named" in stderr and "ledger.benchmark" in stderr:
        detail = ("The running image is missing the Ledger benchmark module. "
                  "Rebuild and recreate ledger-web and the Ledger workers from the updated checkout.")
    elif "Read-only file system" in stderr:
        detail = "The shared log mount is read-only. Check the Compose volume and recreate the affected services."
    elif "The shared Ledger log directory" in stderr or "PermissionError:" in stderr:
        detail = ("Check the host directory mounted at /var/log/makerspace-ledger (LEDGER_LLM_LOG_DIR). "
                  "The container user (default UID 10001) needs read, write and directory search access.")
    elif "No space left on device" in stderr:
        detail = "Check free space and inodes on the filesystem containing LEDGER_LLM_LOG_DIR."
    elif "Workers did not drain" in stderr:
        detail = "Workers did not finish their active jobs before the drain timeout."
    elif "different maintenance window" in stderr or ("FileExistsError:" in stderr and operation == "hold"):
        detail = "Another maintenance window owns the hold. Check its recovery journal before proceeding."
    else:
        detail = "Check the container and its shared log mount."
    target = "docker exec " + container if re.fullmatch(r"[0-9a-f]{12,64}", container) else "docker compose exec -T ledger-web"
    return ControlError(f"Ledger benchmark {operation} failed (Docker exec exit {result.returncode}). "
                        f"{detail}\nRead-only check: {target} python -m ledger.benchmark.control check")


def docker(*args, timeout=90, extra=None):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, check=False,
                            timeout=timeout, env={**os.environ, **(extra or {})})
    if result.returncode:
        if args[0] == "exec" and args[2:5] == ("python", "-m", "ledger.benchmark.control"):
            raise control_error(args[1], args[5], result)
        # Do not echo inspect output, environment, download URLs or server diagnostics.
        raise RuntimeError(f"Docker {args[0]} failed (exit {result.returncode})")
    return result.stdout.strip()


def service_id(name):
    result = docker("compose", "ps", "--quiet", name)
    if len(result.split()) != 1:
        raise RuntimeError(f"Expected one running {name} container")
    return result


def check_gpu(containers):
    """Reject competing compute processes without touching unrelated containers."""
    pids = set(memory.processes())
    if not pids:
        return
    for ident in containers:
        rows = docker("top", ident, "-eo", "pid").splitlines()[1:]
        pids.difference_update(int(row.strip()) for row in rows if row.strip())
    if pids:
        raise RuntimeError("Unexpected GPU workload. Stop it separately and retry.")


def control(web, *args):
    return docker("exec", web, "python", "-m", "ledger.benchmark.control", *args, timeout=340)


def mounted(info, target):
    return next(item for item in info["Mounts"] if item["Destination"] == target and item["RW"])


def field(args, key, default=None):
    return args[args.index(key)+1] if key in args else default


def metric(text, name):
    values = [float(line.rsplit(" ", 1)[1]) for line in text.splitlines()
              if line.startswith((name+"{", name+" "))]
    return sum(values) if values else None


class Server:
    def __init__(self, url, model, key, inference):
        self.url, self.model, self.key, self.inference = url, model, key, inference
        self.local = build_opener(ProxyHandler({}))

    def get(self, path):
        req = Request(self.url+path, headers={"Authorization": "Bearer "+self.key})
        with self.local.open(req, timeout=5) as response:
            return response.read().decode()

    def send(self, case):
        api = ChatAPI(self.url+"/v1", self.model, self.key, deadline=case["deadline"], engine="benchmark")
        return api._send(self.url+"/v1/chat/completions", dict(case["request"], model=self.model))

    def warmup(self):
        response = self.send({"deadline": 120, "request": {"messages": [{"role": "user", "content":
            "Reply with the word ready."}], "temperature": 0, "max_tokens": 32, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False}}})
        ChatAPI.parse_response(response)
        self.inference.set()

    def decode(self):
        try:
            data = self.get("/metrics")
            total, count = (metric(data, "vllm:request_decode_time_seconds_"+k) for k in ("sum", "count"))
            if total is not None and count is not None:
                return total, count
        except (OSError, ValueError):
            pass
        return None


class DockerHost:
    simulated = False

    def __init__(self, candidate=None, baseline=None, startup_timeout=1200, *, text_only=False):
        self.candidate, self.baseline = candidate, baseline
        self.startup_timeout = startup_timeout
        self.text_only = text_only
        self.state = None

    def check_driver(self, gpu):
        if "GB10" not in gpu:
            return
        version = gpu.split(",")[1].strip()
        major = int(version.split(".")[0])
        specs = (self.candidate or {}, self.baseline or {})
        required = max(p.get("gb10_driver", 0) for p in specs)
        vision = max(p.get("gb10_vision_driver", 0) for p in specs)
        if major < required:
            raise DriverError(f"GB10 driver {version} detected. The selected profiles require R{required} or newer.")
        if not self.text_only and major < vision:
            raise DriverError(f"GB10 driver {version} detected. Vision requires R{vision} or newer. "
                              "Use --text-only on both check and run to exclude image prompts.")

    def profile(self, spec, current=False):
        model, image, args = spec["model"], spec["image"], spec["args"]
        if (not re.fullmatch(r"[\w.-]+/[\w.-]+", model) or not image or image.startswith("-")
                or not isinstance(args, list) or not all(isinstance(s, str) for s in args)
                or any(s.split("=")[0] in ("--api-key", "--hf-token", "--revision", "--served-model-name",
                                          "--host", "--port", "--model") for s in args)):
            raise ValueError("Invalid model profile. Check weights, image and reserved options.")
        if not current:
            try:
                docker("image", "inspect", image)
            except RuntimeError:
                docker("pull", image, timeout=3600)
        info = json.loads(docker("image", "inspect", image))[0]
        if info["Architecture"] != self.arch:
            raise ValueError("Model image does not match host architecture")
        print(f"Checking cached weights for {model}", flush=True)
        revision = docker("run", "--rm", "--entrypoint", "python3", "-e", "HF_TOKEN",
                          "-v", self.cache+":"+CACHE, info["Id"], "-c", PREFETCH, model,
                          spec.get("revision", "main"), "cached" if current else "download",
                          timeout=10800).splitlines()[-1]
        if not re.fullmatch("[a-f0-9]{40}", revision):
            raise ValueError("Could not resolve model revision")
        return {"model": model, "image": image, "image_id": info["Id"], "revision": revision, "args": args}

    def prepare(self):
        if platform.system() != "Linux":
            raise RuntimeError("Live benchmarks require the local Linux GPU host")
        self.arch = {"aarch64": "arm64", "x86_64": "amd64"}[platform.machine()]
        gpu = subprocess.check_output(["nvidia-smi", "--query-gpu=name,driver_version,uuid",
                                       "--format=csv,noheader"], text=True, timeout=10).strip()
        if len(gpu.splitlines()) != 1:
            raise RuntimeError("Expected one GPU")
        self.check_driver(gpu)
        memory.processes()
        web = self.web = service_id("ledger-web")
        info = json.loads(docker("inspect", web))[0]
        project = info["Config"]["Labels"]["com.docker.compose.project"]
        ids = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={project}").split()
        services = json.loads(docker("inspect", *ids))
        shared = mounted(info, "/var/log/makerspace-ledger")["Source"]
        self.extras = []
        ai = None
        for item in services:
            name = item["Config"]["Labels"]["com.docker.compose.service"]
            if name == "ledger-ai":
                if ai:
                    raise RuntimeError("Multiple production model servers")
                ai = item
            elif name in EXTRAS:
                self.extras.append(item["Id"])
            elif name in WORKERS:
                base = next((s.partition("=")[2] for s in item["Config"]["Env"]
                             if s.startswith("LEDGER_LLM_BASE_URL=")), "")
                if base.rstrip("/") != "http://ledger-ai:8000/v1":
                    raise RuntimeError("Expected all Ledger services to use the local Compose chat backend")
                if mounted(item, "/var/log/makerspace-ledger")["Source"] != shared:
                    raise RuntimeError("Workers do not share their log mount")
                check = json.loads(control(item["Id"], "check"))
                if check != {"version": 1, "held": False}:
                    raise RuntimeError("Update workers or recover the existing maintenance window")
        if not ai or ai["Config"]["Cmd"][:2] != ["vllm", "serve"]:
            raise RuntimeError("Expected a running Ledger vLLM Compose service")
        self.ai = ai["Id"]
        check_gpu([self.ai, *self.extras])
        mount = mounted(ai, CACHE)
        if mount["Type"] != "volume":
            raise RuntimeError("Expected a persistent Hugging Face volume")
        self.cache = mount["Name"]
        cmd = ai["Config"]["Cmd"]
        self.original = field(cmd, "--served-model-name", cmd[2])
        options = cmd[3:]
        revision = field(options, "--revision", "main")
        for flag in ("--host", "--served-model-name", "--port", "--revision"):
            if flag in options:
                pos = options.index(flag)
                del options[pos:pos+2]
        original = self.profile({"model": cmd[2], "image": ai["Image"], "revision": revision,
                                 "args": options}, current=True)
        self.profiles = {"baseline": self.profile(self.baseline) if self.baseline else original,
                         "candidate": self.profile(self.candidate)}
        if self.text_only:
            # Only the two temporary servers change. Keep the production launch record intact.
            for role, profile in self.profiles.items():
                args = [arg for arg in profile["args"] if arg not in ("--language-model-only", "--no-language-model-only")]
                self.profiles[role] = {**profile, "args": [*args, "--language-model-only"]}
        # Downloads may take hours. Abort if the services changed under us.
        latest = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={project}").split()
        if set(ids) != set(latest):
            raise RuntimeError("Compose services changed during preparation. Run the check again.")
        self.healthy(self.ai, self.original, timeout=60)
        return {"gpu": gpu, "architecture": self.arch, "cache_volume": self.cache, "production": original}

    def pause(self, root):
        owner = secrets.token_hex(12)
        self.state = {"owner": owner, "web": self.web, "ai": self.ai, "original": self.original,
                      "stopped": [], "temporary": "ledger-benchmark-"+owner}
        self.journal = root / "recovery.json"
        save(self.journal, self.state)
        control(self.web, "hold", owner)
        check_gpu([self.ai, *self.extras])
        for ident in self.extras:
            self.stop(ident)
        metrics = docker("exec", self.ai, "python3", "-c", PROBE, "idle")
        if any(metric(metrics, "vllm:num_requests_"+k) != 0 for k in ("running", "waiting")):
            raise RuntimeError("Production model is busy or cannot verify idle state")
        self.stop(self.ai)
        memory.idle()

    def stop(self, ident):
        self.state["stopped"].append(ident)
        save(self.journal, self.state)
        docker("stop", "--timeout", "90", ident, timeout=110)

    def healthy(self, ident, model, timeout=None):
        deadline = time.monotonic() + (timeout or self.startup_timeout)
        while True:
            try:
                docker("exec", ident, "python3", "-c", PROBE, model, timeout=40)
                return
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Original model did not answer the health probe") from None
                time.sleep(5)

    def remove_temporary(self):
        # Match both our unique label and our exact container name. Never delete volumes.
        ids = docker("ps", "-aq", "--filter", "label="+LABEL+"="+self.state["owner"],
                     "--filter", "name=^/"+self.state["temporary"]+"$").split()
        for ident in ids:
            docker("rm", "-f", ident)

    @contextmanager
    def server(self, model):
        key = secrets.token_urlsafe(32)
        name = self.state["temporary"]
        memory.idle()
        try:
            with memory.monitor(model) as inference:
                ident = docker("run", "-d", "--name", name, "--label", LABEL+"="+self.state["owner"],
                               "--gpus", "all", "--ipc", "host", "-p", "127.0.0.1::8000",
                               "-v", self.cache+":"+CACHE, "-e", "HF_HUB_OFFLINE=1", "-e", "VLLM_API_KEY",
                               "--entrypoint", "vllm", model["image_id"], "serve", model["model"],
                               "--revision", model["revision"], "--host", "0.0.0.0", "--port", "8000",
                               *model["args"], extra={"VLLM_API_KEY": key})
                endpoint = docker("port", ident, "8000/tcp")
                if not re.fullmatch(r"127\.0\.0\.1:\d+", endpoint):
                    raise RuntimeError("Benchmark server must be loopback-only")
                server = Server("http://"+endpoint, model["model"], key, inference)
                deadline = time.monotonic()+self.startup_timeout
                while time.monotonic() < deadline:
                    if docker("inspect", "-f", "{{.State.Running}}", ident) != "true":
                        raise RuntimeError("Benchmark model failed to start")
                    try:
                        ids = [v["id"] for v in json.loads(server.get("/v1/models"))["data"]]
                        if model["model"] not in ids:
                            raise RuntimeError("Unexpected served model")
                        break
                    except (OSError, ValueError):
                        time.sleep(3)
                else:
                    raise TimeoutError("Benchmark model startup timed out")
                check_gpu([ident])
                yield server
                check_gpu([ident])
        finally:
            self.remove_temporary()
        memory.idle()
        model["memory"]["after"] = memory.system()

    def restore(self):
        if not self.state:
            return
        state = self.state
        self.remove_temporary()
        if state["ai"] in state["stopped"]:
            docker("start", state["ai"])
        self.healthy(state["ai"], state["original"])
        for ident in state["stopped"]:
            if ident != state["ai"]:
                docker("start", ident)
        control(state["web"], "release", state["owner"])
        self.journal.unlink(missing_ok=True)

    def recover(self, root: Path):
        self.journal = root / "recovery.json"
        self.state = json.loads(self.journal.read_text(encoding="utf-8"))
        if self.state["web"] != service_id("ledger-web"):
            raise RuntimeError("Compose deployment changed. Inspect recovery.json before manual recovery.")
        self.restore()
