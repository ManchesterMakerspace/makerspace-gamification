"""Self-contained local comparison with the same evidence available as JSON."""
import json
import math
from collections import Counter
from html import escape
from statistics import median

from .evaluate import similarity

OK = ("accepted", "skipped")


def display(value):
    return "N/A" if value is None else escape(str(round(value, 2) if isinstance(value, float) else value))


def pretty(value):
    return escape(json.dumps(value, indent=2, ensure_ascii=False))


def aggregate(rows):
    def values(key):
        return [r[key] for r in rows if r.get(key) is not None]
    times = sorted(values("elapsed_ms"))
    return {"completed": len(rows), "outcomes": dict(Counter(r["status"] for r in rows)),
            "median_ms": median(times) if times else None,
            "p95_ms": times[math.ceil(.95*len(times))-1] if times else None,
            **{k: median(values(k)) if values(k) else None
               for k in ("tokens_per_second", "decode_tokens_per_second")}}


def compare(left, right):
    match, flags = similarity(left.get("answer"), right.get("answer"))
    if left.get("tools") != right.get("tools"):
        flags.append("tool names or arguments changed")
    if left.get("status") in OK and right.get("status") not in OK:
        flags.append("candidate failed or missing")
    if left.get("status") == "accepted" and right.get("status") == "skipped":
        flags.append("candidate skipped")
    if right.get("elapsed_ms", 0) > left.get("elapsed_ms", math.inf):
        flags.append("candidate slower")
    return {"match": match, "flags": flags}


def summary(report):
    report["regressions"] = []
    if len(report["models"]) == 2:
        left, right = report["models"]
        for key in ("load_gpu_mib", "inference_gpu_mib", "max_swap_mib"):
            old, new = (m.get("memory", {}).get(key) for m in (left, right))
            if old is not None and new is not None and new > old:
                report["regressions"].append(f"{key} increased by {new-old:.1f} MiB")
        for old, new in zip(left["passes"], right["passes"]):
            for key in ("requests_per_minute", "output_tokens_per_second", "decode_tokens_per_second"):
                if old.get(key) and key in new and new[key] < old[key]:
                    report["regressions"].append(f"{old['mode']} {key} down {1-new[key]/old[key]:.1%}")
    for model in report["models"]:
        for run in model.get("passes", []):
            rows = run["rows"]
            groups = sorted({r["group"] for r in rows})
            run["summary"] = {"all": aggregate(rows), **{
                g: aggregate([r for r in rows if r["group"] == g]) for g in groups}}
    report["comparison"] = {}
    for model in report["models"]:
        for run in model.get("passes", []):
            key = run["mode"]
            report["comparison"].setdefault(key, {})
            for row in run["rows"]:
                report["comparison"][key].setdefault(row["id"], {})[model["role"]] = row
    for pairs in report["comparison"].values():
        for key, pair in pairs.items():
            pairs[key] = compare(pair.get("baseline", {}), pair.get("candidate", {}))


def table(headers, rows):
    return ("<table><thead><tr>" + "".join(f"<th>{escape(h)}</th>" for h in headers) +
            "</tr></thead><tbody>" + "".join("<tr>" + "".join(f"<td>{display(x)}</td>" for x in row)
                                             + "</tr>" for row in rows) + "</tbody></table>")


def render_row(row):
    if not row:
        return "<section>Missing result</section>"
    measurements = " · ".join(f"{display(row.get(k))} {u}" for k, u in
                              (("elapsed_ms", "ms"), ("tokens_per_second", "tok/s"),
                               ("decode_tokens_per_second", "decode tok/s")))
    content = (f'<section><b>{display(row["status"])}</b> · {measurements}'
               f'<p>{display(row.get("reason", ""))}</p><pre>{display(row.get("answer"))}</pre>')
    if "rendered" in row:
        content += f'<strong>Ledger output</strong><pre>{display(row["rendered"])}</pre>'
    return content + "</section>"


def prompt(case):
    request = case["request"]
    out = ["<details><summary>Frozen Ledger request and settings</summary>"]
    for message in request["messages"]:
        if isinstance(message.get("content"), list):
            for item in message["content"]:
                url = item.get("image_url", {}).get("url", "")
                if url.startswith("data:image/png;base64,"):
                    out.append(f'<img src="{escape(url, quote=True)}" alt="Fictional caption input">')
    return "".join(out) + "<pre>" + pretty(request) + "</pre></details>"


STYLE = """body{max-width:1200px;margin:3em auto;padding:0 1em;font:16px/1.55 system-ui;color:#192d3c}
h1,h2{color:#075659}table{border-collapse:collapse;width:100%;margin:1em 0;font-variant-numeric:tabular-nums}
th,td{padding:.5em;text-align:left;border-bottom:1px solid #cfdfe3}th{background:#e0eff1}
summary{cursor:pointer;color:#126871}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:.9em}
article{border-top:2px solid #507c81;margin:1.6em 0}div{display:grid;grid-template-columns:1fr 1fr;gap:1rem}
section{min-width:0;background:#f1f6f7;padding:1em}strong{color:#944111}
@media(max-width:700px){div{display:block}table{display:block;overflow:auto}}"""


def html(report):
    dataset = report["dataset"]
    title = ("SIMULATION · " if report["simulated"] else "") + "Ledger model comparison"
    if dataset.get("text_only"):
        title += " · Text only"
    parts = ['<!doctype html><html lang="en"><meta charset="utf-8">',
             '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:">',
             f'<title>{title}</title><style>{STYLE}</style><body><h1>{title}</h1>',
             (f'<p>{display(report["started"])} · {len(dataset["cases"])} prompts · '
              f'{dataset["sampled"]} fictionalized production samples · {dataset["skipped"]} unused samples</p>'),
             f'<p>Restoration <b>{display(report["restoration"])}</b> · {display(report.get("error", ""))}</p>']
    if dataset.get("text_only"):
        parts.append(f'<p>{len(dataset["excluded_image_ids"])} image prompts excluded from both models. '
                     'This comparison does not measure vision.</p>')
    if report["simulated"]:
        parts.append("<strong>Synthetic replies and timings. Use this report to check the harness only.</strong>")
    elif report.get("host", {}).get("cache_volume"):
        parts.append("<p>Persistent weights cache <code>" + display(report["host"]["cache_volume"])
                     + "</code>. Unloading the models leaves their files in this Docker volume.</p>")
    if report["regressions"]:
        parts.append("<h2>Changes to review</h2><ul>" + "".join(
            "<li>" + display(flag.replace("_", " ")) + "</li>" for flag in report["regressions"]) + "</ul>")
    hardware, throughput, details = [], [], {}
    for model in report["models"]:
        role = model["role"]
        memory = model.get("memory", {})
        hardware.append([role, model["model"], model.get("startup_s"), model.get("warmup_s"),
                         memory.get("load_gpu_mib"), memory.get("inference_gpu_mib"),
                         memory.get("min_available_mib"), memory.get("max_swap_mib")])
        for run in model.get("passes", []):
            mode = run["mode"]
            details[(mode, role)] = {r["id"]: r for r in run["rows"]}
            throughput.append([role, mode, run.get("seconds"), run.get("requests_per_minute"),
                               run.get("output_tokens_per_second"), run.get("decode_tokens_per_second")])
    parts.extend([table(["Role", "Model", "Load s", "Warm-up s", "GPU load peak MiB", "GPU inference peak MiB",
                         "Min available MiB", "Peak swap MiB"], hardware),
                  ("<p>GPU peaks are sampled across compute processes. Host memory includes shared allocations. "
                   "N/A indicates unavailable data. Lower available memory means less headroom.</p>"),
                  table(["Role", "Pass", "Seconds", "Usable/min", "Output tok/s", "Decode tok/s"], throughput),
                  "<details><summary>Hardware, sampling, model revisions and runtime settings</summary><pre>",
                  pretty({"host": report.get("host"), "dataset": dataset["sha256"],
                          "models": [{k:v for k,v in m.items() if k != "passes"} for m in report["models"]]}),
                  "</pre></details>"])
    for mode, comparisons in report["comparison"].items():
        parts.append(f"<h2>{display(mode)}</h2>")
        rows = []
        for model in report["models"]:
            for run in model["passes"]:
                if run["mode"] != mode:
                    continue
                for group, data in run["summary"].items():
                    rows.append([group, model["role"], data["completed"], data["median_ms"], data["p95_ms"],
                                 data["tokens_per_second"], data["decode_tokens_per_second"],
                                 ", ".join(f"{k} {v}" for k, v in data["outcomes"].items())])
        parts.append(table(["Workflow", "Role", "N", "Median ms", "P95 ms", "Median tok/s",
                            "Median decode tok/s", "Outcomes"], sorted(rows)))
        parts.append("<p>Percentiles include attempted requests. Small groups are descriptive. "
                     "Near matches have ≥90% sequence similarity after case and whitespace normalization "
                     "(words for answers over 3,000 characters). Similarity does not establish factual agreement.</p>")
        counts = Counter(v["match"] for v in comparisons.values())
        parts.append("<p>" + " · ".join(f"{n} {label}" for label,n in counts.items()) + "</p>")
        for case in dataset["cases"]:
            key = case["id"]
            comparison = comparisons.get(key, {"match": "incomplete", "flags": []})
            parts.extend([f'<article><h3>{display(key)} · {display(case["source"])} · {display(comparison["match"])}</h3>',
                          "<strong>" + display(" · ".join(comparison["flags"])) + "</strong>", prompt(case),
                          "<div><b>Baseline</b><b>Candidate</b></div><div>",
                          *(render_row(details.get((mode, role), {}).get(key)) for role in ("baseline", "candidate")),
                          "</div></article>"])
    return "".join(parts) + "</body></html>"


def save(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(value if isinstance(value, str) else json.dumps(value, indent=2, allow_nan=False),
                   encoding="utf-8")
    tmp.replace(path)


def publish(root, report):
    summary(report)
    save(root / "results.json", report)
    save(root / "report.html", html(report))
