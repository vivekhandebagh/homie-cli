"""Write results as JSON and a Markdown report."""

import json
import time
from pathlib import Path

from .scenarios import Result


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, dict):
        return ", ".join(f"{k}: {_fmt(x)}" for k, x in v.items())
    if isinstance(v, list):
        return ", ".join(_fmt(x) for x in v)
    return str(v)


def write(out_dir: Path, results: list[Result], cluster_info: dict, cost: float, started: float) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "started": started,
        "finished": time.time(),
        "cluster": cluster_info,
        "cost_usd": round(cost, 2),
        "scenarios": [
            {"name": r.name, "title": r.title, "ok": r.ok, "error": r.error, "seconds": round(r.seconds, 1),
             "checks": [{"check": c, "ok": ok, "detail": d} for c, ok, d in r.checks],
             "metrics": r.metrics, "runs": r.runs}
            for r in results
        ],
    }
    (out_dir / "results.json").write_text(json.dumps(data, indent=1, default=str))

    passed = sum(r.ok for r in results)
    lines = [
        f"# homie stress test: {passed}/{len(results)} scenarios passed",
        "",
        f"- **When:** {time.strftime('%Y-%m-%d %H:%M', time.localtime(started))} "
        f"({(time.time() - started) / 60:.0f} min)",
        f"- **Provider:** {cluster_info.get('provider')}" + (f", cost ≈ ${cost:.2f}" if cost else ""),
        "- **Workers:**",
    ]
    for name, desc in (cluster_info.get("workers") or {}).items():
        lines.append(f"  - {name}: {desc}")
    lines += ["", "| Scenario | Result | Time | Key numbers |", "|---|---|---|---|"]
    keys = ["to_first_start_s", "median_start_s", "makespan_s", "utilization", "recovery_s", "detected_after_s",
            "steps_redone", "zombie_stopped_after_heal_s", "extra_attempts", "dataset_mb", "steps_per_s"]
    for r in results:
        found = {k: r.metrics[k] for k in keys if k in r.metrics}
        lines.append(f"| {r.title} | {'✅ pass' if r.ok else '❌ fail'} | {r.seconds:.0f}s | {_fmt(found)} |")
    for r in results:
        lines += ["", f"## {'✅' if r.ok else '❌'} {r.title}", ""]
        if r.error:
            lines += ["```", r.error[:2000], "```", ""]
        for c, ok, d in r.checks:
            lines.append(f"- {'✓' if ok else '✗'} {c}" + (f" — `{d[:200]}`" if d and not ok else ""))
        if r.metrics:
            lines += ["", "| Metric | Value |", "|---|---|"]
            for k, v in r.metrics.items():
                lines.append(f"| {k} | {_fmt(v)} |")
        if r.runs:
            lines += ["", f"Runs: {', '.join(r.runs)}"]
    path = out_dir / "report.md"
    path.write_text("\n".join(lines) + "\n")
    return path
