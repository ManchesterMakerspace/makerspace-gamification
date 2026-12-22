"""Host-side monitoring for a single, otherwise idle GPU."""
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread


def processes():
    # Query PIDs even when FB memory is unsupported on unified-memory hosts.
    result = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory",
                             "--format=csv,noheader,nounits"], capture_output=True, text=True,
                            check=True, timeout=6)
    rows = {}
    for line in result.stdout.splitlines():
        if line.strip():
            pid, value = map(str.strip, line.split(",", 1))
            rows[int(pid)] = int(value) if value.isdigit() else None
    return rows


def idle(timeout=30):
    end = time.monotonic() + timeout
    while processes():
        if time.monotonic() >= end:
            raise RuntimeError("GPU still has compute processes. Stop competing jobs before benchmarking.")
        time.sleep(.5)


def system():
    fields = {k: int(v.split()[0]) / 1024 for k, v in
              (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
    return {"available_mib": fields["MemAvailable"], "swap_mib": fields["SwapTotal"]-fields["SwapFree"]}


@contextmanager
def monitor(model, interval=.5):
    values = model["memory"] = {"source": "nvidia-smi compute processes and /proc/meminfo",
                                "interval_s": interval, "before": system(), "samples": 0, "missed": 0}
    stop = Event()
    inference = Event()

    def sample():
        while not stop.is_set():
            try:
                key = "inference_gpu_mib" if inference.is_set() else "load_gpu_mib"
                usage = processes()
                if usage and None not in usage.values():
                    values[key] = max(values.get(key, 0), sum(usage.values()))
                state = system()
                values["min_available_mib"] = min(values.get("min_available_mib", float("inf")), state["available_mib"])
                values["max_swap_mib"] = max(values.get("max_swap_mib", 0), state["swap_mib"])
                values["samples"] += 1
            except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                values["missed"] += 1
            stop.wait(interval)
    thread = Thread(target=sample, daemon=True)
    thread.start()
    try:
        yield inference
    finally:
        stop.set()
        thread.join()
