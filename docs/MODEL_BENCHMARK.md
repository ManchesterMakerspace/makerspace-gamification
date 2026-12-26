# Compare Ledger chat models

Run the harness on the Linux machine hosting the Ledger Compose project. The
default baseline is the running `ledger-ai` image and its cached weights. The
[example candidate](../ledger/benchmark/qwen4.json) runs
`Qwen/Qwen4-35B-A3B-FP8`. A benchmark never promotes a candidate.

**The live command temporarily delays AI replies.** It stops the production
model, tests each profile on its own, restores the original server, then
releases queued jobs. The test servers have separate local ports and temporary
keys. Only frozen fictionalized requests reach them. All comparisons use one
GPU. Avatar testing covers writing the visual prompt. Qwen-Image rendering is
a separate service.

## Set up the host

Run from the actual checkout, for example `/home/ledger/makerspace-gamification`.
The [Bash launcher](../scripts/ledger-benchmark.sh) finds its checkout even if
invoked from another directory. Relative arguments resolve there. It uses
`LEDGER_BENCHMARK_PYTHON` when set, then `.venv/bin/python`, then `python3`.

```bash
cd /home/ledger/makerspace-gamification
python3.12 -m venv .venv
.venv/bin/python -m pip install -e .
bash scripts/ledger-benchmark.sh --help
bash scripts/ledger-benchmark.sh simulate
```

The simulation constructs 50 requests and writes a local example with mock
replies and a deliberate candidate failure. It needs neither Docker nor a
database. Its timings are artificial. On Windows use `python -m ledger.benchmark simulate`
in a Python 3.12+ environment with the package installed.

For live use, deploy the updated Ledger app to **all** workers and web intake
using the [deployment procedure](DEPLOYMENT.md). The operator needs local Docker
and Compose access, a working NVIDIA container runtime and `nvidia-smi`.
Use the production checkout's Compose project, environment and overrides. Compose
reads the checkout's `.env`. The app containers must share the same writable
local `LEDGER_LLM_LOG_DIR` bind mount and support Linux directory locks.
Use one log directory per deployment. Keep the harness on the host outside
containers it may stop. Pause independent GPU applications, external vLLM
clients, ad hoc imports and deployment automation for the window.

All Ledger workers must use `http://ledger-ai:8000/v1`.
The original vLLM service must be running, with the supplied `vllm serve`
command layout, a working chat endpoint and idle request gauges on `/metrics`.
Check free space for both sets of weights and runtime images on Docker's data
volume. Export `HF_TOKEN` in the host shell only when a gated download requires
it. Keep credentials out of model profiles. The benchmark instances get a fresh
API key and run with `HF_HUB_OFFLINE=1`.

## Prepare one reusable case file

To include real traffic, start the sampler **before** the maintenance window.
It returns immediately. Let normal Ledger traffic run, then prepare the dataset.
The example collects for at most 24 hours. Starting another capture replaces
the previous sample file. Prepare ends capture early if it is still running.

```bash
bash scripts/ledger-benchmark.sh capture --seconds 86400
# Later, after representative traffic
bash scripts/ledger-benchmark.sh prepare --count 50 --output ledger-benchmarks/cases.json
```

Sampling is off by default. For supported calls it records the recognized
Ledger template variation, audience, request structure, approximate lengths,
action types and generation settings. It discards source text, names, member
IDs, images, tool arguments, replies and credentials before writing a sample.
It records an empty sample for unrecognized requests. The worker writes up to
about 1 MiB of samples to `.benchmark-samples.jsonl` in the shared log directory.
The sampler does not read historical performance logs or change their content.

Preparation uses the bundled Ledger matrix, templates and application prompt
builders with fictional makers, catalogs, tool results, conversation turns
and generated image fixtures. Production-derived cases reproduce request
patterns with substitutions. Custom remote policy prose and private source
wording are never replayed. Lengths and complexity are approximate. Distinct
samples supply up to half of each group, rounded up. Constructed examples fill
gaps. Check the printed production count and unused sample count. A zero
production count means the whole file is constructed. To intentionally use
only constructed cases, add `--constructed-only` to `prepare`.

| Workload | Cases in a 50-request pass |
| --- | ---: |
| Conversations, catalog tools and follow-ups | 12 |
| Checkout suggestions | 5 beginner and 5 general |
| Announcements and guidance | 4 each |
| Quest proposals and Slack knowledge summaries | 4 each |
| Avatar prompt composition | 6 |
| Image captions | 6 |

Counts from 20 through 50 scale proportionally. Keep the resulting file
unchanged for future runs. The harness verifies the case checksum, preserves
message order, settings, tool definitions, schemas and embedded images, and
changes only the model identifier in the HTTP body. Load only trusted datasets,
recovery journals and profiles from your own deployment.

## Check the host and run

```bash
bash scripts/ledger-benchmark.sh check --dataset ledger-benchmarks/cases.json
bash scripts/ledger-benchmark.sh run --dataset ledger-benchmarks/cases.json
```

`check` verifies the input, running app versions and shared mount, resolves
images, checks architecture and driver requirements, downloads missing model
files and checks the production chat endpoint. It leaves the queues open.
`run` repeats preparation automatically. Only loading the candidate during the
window proves that it actually works with this host and vLLM build.

For an additional pass with four requests in flight, use a new output path.

```bash
bash scripts/ledger-benchmark.sh run --dataset ledger-benchmarks/cases.json --concurrent 4
```

Each run creates a UTC timestamped directory under `ledger-benchmarks/` by
default. To name a run, add `--output ledger-benchmarks/comparison-01` once.
The harness creates that directory itself and refuses any existing path,
even an empty directory, before it prepares the host or pauses workers.

If you see `FileExistsError` or `Benchmark output already exists`, keep
the existing directory. An earlier attempt may have saved a partial report
even if preparation failed. Confirm the previous run has ended. If the
directory contains `recovery.json`, follow [maintenance and recovery](#maintenance-and-recovery)
before starting another run. Otherwise rerun the command without `--output`
to reuse the same dataset in a fresh directory.

`--startup-timeout` defaults to 1200 seconds per model startup. With all 50
cases, the default measures 100 calls across both models. The optional pass
brings that to 200. Each model starts fresh, gets a separate warm-up, runs
sequentially and optionally handles the concurrent pass before unloading.
Repeated inputs may benefit from prefix caching on the second pass. Compare
the same pass between models.

### Run without vision on a GB10

The supplied [Qwen4 recipe](https://recipes.vllm.ai/Qwen/Qwen4-35B-A3B)
requires an R595 or newer GB10 driver for the vision encoder. Check the
installed driver with `nvidia-smi --query-gpu=name,driver_version --format=csv,noheader`.
If the driver check failed, that attempt stopped before pausing workers
or changing the production model. Keep the original dataset and any partial
run directory. No repeat capture or preparation is needed.

For a text-only comparison, pass `--text-only` to both commands. The second
command runs only after the host check succeeds.

```bash
bash scripts/ledger-benchmark.sh check --text-only --dataset ledger-benchmarks/cases.json &&
  bash scripts/ledger-benchmark.sh run --text-only --dataset ledger-benchmarks/cases.json
```

This mode validates the original file and excludes whole requests that
contain images. With the standard 50 cases it preserves **44 identical
requests per model** in their original order, including avatar prompt
composition, and excludes six captions. At least 20 text requests must
remain. Both temporary servers use vLLM's
[`--language-model-only`](https://docs.vllm.ai/en/latest/cli/serve/) flag.
The production server configuration stays unchanged. Both runtime images
must support that flag and work with the host driver.

The HTML report labels the comparison as text only. The run's `dataset.json`
records the retained requests, their checksum, the original checksum and the
excluded IDs. Replaying that saved subset automatically keeps both temporary
servers in text-only mode. Use the original dataset for a full comparison.
To check the filtered report offline, use
`bash scripts/ledger-benchmark.sh simulate --text-only --dataset ledger-benchmarks/cases.json`.

### Troubleshoot capture failures

If capture reports `Docker exec failed (exit 1)`, run this read-only check
from the deployment checkout. It reports the error directly from the running
container and leaves any existing samples intact.

```bash
docker compose exec -T ledger-web python -m ledger.benchmark.control check
```

- **No module named ledger.benchmark** means the running image lacks the
  benchmark code. Pulling the checkout or restarting an existing container
  leaves its installed Python package unchanged. Rebuild and recreate the
  [Ledger application services](DEPLOYMENT.md#llm-performance-logs), including
  any enabled avatar worker. These steps leave the model server running.
- **Directory access or permission error** means the container cannot use
  the shared directory or its capture files. Check the actual mount and
  container identity with the commands below. Follow the
  [log directory setup](DEPLOYMENT.md#llm-performance-logs) for that dedicated
  host directory. The supplied app runs as UID 10001. If the mount source
  changed in `.env`, recreate all affected services.

```bash
docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/log/makerspace-ledger"}}{{.Source}} (writable={{.RW}}){{end}}{{end}}' "$(docker compose ps -q ledger-web)"
docker compose exec -T ledger-web id
docker compose exec -T ledger-web ls -lad /var/log/makerspace-ledger
```

When the check returns `{"version": 1, "held": false}`, retry capture.
If it still fails, check available space and inodes and the permissions on
any existing `.benchmark-capture` or `.benchmark-samples.jsonl` files. Repeating
`capture` replaces the previous sample file.

### Cached weights and future models

**Unloading removes the temporary server and releases GPU memory. Both sets
of model files stay on disk.** The downloader and both servers mount the
existing project’s `huggingface-cache` named volume at `/root/.cache/huggingface`.
The harness never prunes this volume, deletes snapshots or removes Docker images.
Subsequent comparisons can reuse cached files. A moving revision such as `main`
may resolve to newer weights. Use the revision SHA recorded in `results.json`
for repeat tests. Keep the same Compose project and Docker volume. Avoid
`docker compose down -v` if you need to retain these files.

Copy the example profile and edit `model`, `revision`, `image` and the `args`
array for another trusted vLLM-compatible chat model. You can override either
side with `--baseline FILE` and `--candidate FILE` on `check` and `run`.
The original production container remains the restoration target in either case.
Use a digest-pinned runtime image when repeating a comparison. The harness
controls the bind address, port, API key and served model name. Match context
limits, concurrency, thinking and cache settings where possible. Record any
required differences when interpreting the results.

For Qwen4 the supplied profile uses FP8 KV cache and Qwen4 parsers. Confirm
ARM64 image availability, driver support and available shared memory on the
target. In custom profiles `gb10_driver` specifies the minimum driver major
version for every GB10 run. Use `gb10_vision_driver` for a requirement
specific to the vision encoder. Only the latter is skipped with `--text-only`.

## Read the comparison

Open `report.html` locally. It is self-contained and includes the frozen
requests, image fixtures and raw answers side by side. `results.json` contains
the same evidence, profiles, runtime image IDs, revisions and comparisons.
`attempts.jsonl` records individual results as they finish in dataset order.
A completed model also gets a separate JSON file. Treat these artifacts as
operator files. The default directory is excluded from Git and Docker builds.

- Review failures and slower answers first. Compare median and nearest-rank
  95th-percentile latency, usable outcomes per minute, output tokens per second
  over wall time and decoding rate. Small workflow groups need human review.
  Different tokenizers, lengths and sampling can change token rates and answers.
- HTTP timing excludes offline validation and startup. Pass wall time includes
  local processing. Per-request decoding uses explicit provider timings when
  present. The pass can also use matching [vLLM decode histogram](https://docs.vllm.ai/en/latest/usage/metrics/)
  deltas and generated tokens after the first token of each request. Unavailable
  measurements display as `N/A`. Startup and warm-up are separate.
- The [DGX Spark shares GPU and system memory](https://docs.nvidia.com/dgx/dgx-spark/known-issues.html).
  The host samples compute-process GPU allocations at roughly half-second
  intervals plus polling overhead. It tracks available system RAM and swap
  separately. Short peaks can fall between samples. Do not sum shared memory
  and GPU allocations.
- Exact matches compare the original answer strings. Near matches use at least
  90% sequence similarity after case and whitespace normalization. Review
  highlighted changes in numbers, negations and tool arguments. A match does
  not guarantee truth or appropriateness.
- Validators check Ledger's response format and applicable workflow constraints.
  Tool arguments use an in-memory catalog. No live tool actions, database writes
  or Slack posts are made by the replay. Suggestion fallbacks appear separately.
  `repair needed` indicates that the real quest workflow would request a repair.
  No extra model calls are made to repair measured answers. A valid knowledge
  `SKIP` is counted separately. The operator judges quality and chooses whether
  to migrate.

## Maintenance and recovery

Preflight checks the shared mount and maintenance status on every running
Ledger worker, including `ledger-knowledge` when enabled.
The harness creates `recovery.json` before changing services. A hold on the
shared mount blocks new AI claims and allows admitted work to finish for up
to five minutes. Slack intake, opt-outs, accounting and removal processing
remain available. Some other delivery jobs wait with AI jobs. The harness
stops any running `ledger-image`, `ledger-anomaly` and `metabase-anomaly`
containers, checks for outstanding model requests, then stops `ledger-ai`.
Unknown GPU users cause an abort. Test traffic stays on an authenticated
loopback endpoint.

On completion, a handled interruption or failure, the harness removes its
temporary server, starts the original container if stopped, probes chat and
restarts the recorded optional services before releasing the hold. Normal
workers resume from their queues. Existing consent and expiry checks still
apply. A delayed arrival welcome can expire. Pending “right now” space
estimates are refreshed before delivery.

If a probe fails, the hold stays in effect. After a hard kill, host restart or
failed recovery, confirm the original benchmark process has ended and inspect
the run directory. Use the same checkout, project and container IDs.

```bash
bash scripts/ledger-benchmark.sh recover ledger-benchmarks/comparison-01
docker compose ps
docker compose logs --tail 50 ledger-ai
```

Retry recovery once the original service issue is resolved. A successful
recovery removes the journal. If the deployment was recreated, inspect the
journal and the current Compose services before intervening. Keep the hold
until the original backend has answered a chat request. A hard kill can leave
only `dataset.json`, the journal, individual attempts and completed model files.
