"""python -m ledger.benchmark --help"""
import argparse
import json
import os
import signal
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .cases import digest, prepare
from .docker import ControlError, DockerHost, control, service_id
from .report import save
from .runner import execute, mock_reply


class Simulation:
    simulated = True

    def __init__(self):
        self.profiles = {role: {"model": "simulation-"+role} for role in ("baseline", "candidate")}

    def prepare(self):
        return {"hardware": "simulation"}

    def pause(self, root):
        pass

    @contextmanager
    def server(self, model):
        self.candidate = model["role"] == "candidate"
        yield self

    def warmup(self):
        pass

    def send(self, case):
        return mock_reply(case, self.candidate)

    def decode(self):
        return None

    def restore(self):
        pass


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def checked(path):
    data = load(path)
    cases = data["cases"]
    if (data["version"] != 1 or not 20 <= len(cases) <= 50 or data["sha256"] != digest(cases)
            or len({c["id"] for c in cases}) != len(cases)):
        raise ValueError("Invalid or modified dataset")
    for case in cases:
        body = case["request"]
        if (body["stream"] is not False or "model" in body or not 0 < case["deadline"] <= 300
                or not 0 < body["max_tokens"] <= 4096 or not body["messages"]):
            raise ValueError("Unexpected request settings")
        for message in body["messages"]:
            content = message.get("content")
            if isinstance(content, list):
                for item in content:
                    if item["type"] != "text" and (item["type"] != "image_url" or
                            not item["image_url"]["url"].startswith("data:image/png;base64,")):
                        raise ValueError("Only embedded PNG fixtures are supported")
    return data


def interrupted(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare Ledger chat models on one host")
    sub = parser.add_subparsers(dest="command", required=True)
    capture = sub.add_parser("capture", help="Start a bounded production sampler, replacing previous samples")
    capture.add_argument("--seconds", default=86400, type=int)
    build = sub.add_parser("prepare", help="Freeze production shapes plus fictional cases")
    build.add_argument("--constructed-only", action="store_true", help="Skip Docker and production sampling")
    build.add_argument("--count", type=int, default=50, choices=range(20, 51), metavar="20..50")
    build.add_argument("--output", type=Path, default=Path("ledger-benchmarks/cases.json"))
    check = sub.add_parser("check", help="Check Docker, fill the model cache and probe production without pausing")
    run = sub.add_parser("run", help="Run a live maintenance window with automatic restoration")
    demo = sub.add_parser("simulate", help="Exercise the runner and report offline, without Docker")
    recover = sub.add_parser("recover", help="Restore after interruption using the run directory")
    recover.add_argument("output", type=Path)
    for cmd in (check, run, demo):
        cmd.add_argument("--dataset", type=Path, required=cmd != demo)
    for cmd in (check, run):
        cmd.add_argument("--baseline", type=Path, help="Defaults to the current deployed image and cached model")
        cmd.add_argument("--candidate", type=Path, default=Path(__file__).with_name("qwen4.json"))
        cmd.add_argument("--startup-timeout", type=int, default=1200)
    for cmd in (run, demo):
        cmd.add_argument("--output", type=Path, help="A new directory for this run")
        cmd.add_argument("--concurrent", type=int, nargs="?", const=4, default=1, metavar="N",
                         help="Add a second pass at concurrency N (default 4 when supplied)")
    args = parser.parse_args(argv)
    if args.command == "capture":
        if not 1 <= args.seconds <= 604800:
            parser.error("Choose 1 second to 7 days")
        control(service_id("ledger-web"), "capture", str(args.seconds))
        print(f"Capturing anonymized request structure for up to {args.seconds} seconds.")
        return
    if args.command == "prepare":
        if args.output.exists():
            parser.error("Choose a new dataset path")
        lines = [] if args.constructed_only else control(service_id("ledger-web"), "finish").splitlines()
        data = prepare(args.count, [json.loads(line) for line in lines if line])
        if not args.constructed_only and not data["sampled"]:
            print("No eligible production samples found. All cases will be constructed.", file=sys.stderr)
        args.output.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        save(args.output, data)
        print(f"{args.output} · {args.count} cases · {data['sampled']} from production · {data['skipped']} unused")
        return
    if args.command == "recover":
        DockerHost().recover(args.output)
        print("Original model healthy and maintenance hold released.")
        return
    dataset = checked(args.dataset) if args.dataset else prepare(50)
    if args.command == "simulate":
        host = Simulation()
    else:
        if args.startup_timeout <= 0:
            parser.error("Choose a positive startup timeout")
        host = DockerHost(load(args.candidate), load(args.baseline) if args.baseline else None, args.startup_timeout)
    if args.command == "check":
        print(json.dumps({"host": host.prepare(), "profiles": host.profiles}, indent=2))
        return
    output = args.output or Path("ledger-benchmarks") / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    print(f"Saving to {output.resolve()}", flush=True)
    try:
        execute(host, dataset, output, args.concurrent)
    finally:
        if (output / "recovery.json").exists():
            print(f"Recovery required. Run the recover command for {output}", file=sys.stderr)
    print((output / "report.html").resolve())


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupted)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, interrupted)
    try:
        main()
    except ControlError as exc:
        sys.exit(str(exc))
