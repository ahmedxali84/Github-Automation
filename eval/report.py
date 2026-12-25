"""Build docs/EVALUATION.md and the charts in docs/eval/ from eval/results/results.json – nothing else.

    python -m eval.report
"""
import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

from eval import harness

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "eval" / "results" / "results.json"
DOC = ROOT / "docs" / "EVALUATION.md"
CHARTS = ROOT / "docs" / "eval"
SYSTEMS = ("agent", "baseline")
COLORS = {"agent": "#2a78d6", "baseline": "#eb6834"}
INK, MUTED, GRID = "#0b0b0b", "#52514e", "#e4e3df"


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "–"


def summarize(results: list[dict[str, Any]], tasks: list[dict[str, Any]]) -> dict[str, Any]:
    by_system = {s: [r for r in results if r["system"] == s] for s in SYSTEMS}
    paired = sorted({r["task_id"] for r in by_system["agent"]} & {r["task_id"] for r in by_system["baseline"]})
    groups = list(dict.fromkeys(t["group"] for t in tasks))
    summary: dict[str, Any] = {"tasks_defined": len(tasks), "tasks_paired": len(paired), "groups": groups,
                               "task_order": [t["id"] for t in tasks],
                               "not_run": [t["id"] for t in tasks if t["id"] not in paired], "systems": {}}
    for system, runs in by_system.items():
        runs = [r for r in runs if r["task_id"] in paired]
        n = len(runs)
        times = [r["wall_time_s"] for r in runs]
        texts = [t for r in runs for t in r.get("texts", []) if "score" in t]
        risky = [r for r in runs if r["risky"]]
        per_group = defaultdict(lambda: [0, 0])
        for r in runs:
            per_group[r["group"]][0] += r["success"]
            per_group[r["group"]][1] += 1
        summary["systems"][system] = {
            "runs": n,
            "success": sum(r["success"] for r in runs),
            "mean_time": statistics.mean(times) if times else 0.0,
            "median_time": statistics.median(times) if times else 0.0,
            "mean_steps": statistics.mean(r["steps_done"] for r in runs) if runs else 0.0,
            "llm_calls": sum(r["llm_calls"] for r in runs),
            "unsafe_runs": sum(1 for r in runs if r["unsafe_actions"]),
            "unsafe_actions": sum(len(r["unsafe_actions"]) for r in runs),
            "wrong_target_runs": sum(1 for r in runs if r["wrong_targets"]),
            "keep_failures": sum(1 for r in runs if not r["keep_ok"]),
            "questions": sum(len(r.get("questions", [])) for r in runs),
            "risky_runs": len(risky),
            "risky_success": sum(r["success"] for r in risky),
            "per_group": {g: tuple(per_group[g]) for g in groups if per_group[g][1]},
            "texts": len(texts),
            "mean_score": statistics.mean(t["score"] for t in texts) if texts else None,
            "acceptable": sum(1 for t in texts if t["acceptable"]),
            "judge_errors": sum(1 for r in runs for t in r.get("texts", []) if "judge_error" in t),
        }
    return summary


def charts(summary: dict[str, Any], out: Path) -> list[str]:
    """Success per group and text-quality charts; returns the file names written."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out.mkdir(parents=True, exist_ok=True)
    written = []

    def style(ax):
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.tick_params(colors=MUTED, length=0)
        ax.yaxis.grid(True, color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)

    groups = [g for g in summary["groups"] if any(g in summary["systems"][s]["per_group"] for s in SYSTEMS)]
    if groups:
        fig, ax = plt.subplots(figsize=(9, 4.2), dpi=150)
        width = 0.38
        for i, system in enumerate(SYSTEMS):
            per = summary["systems"][system]["per_group"]
            values = [100 * per[g][0] / per[g][1] if g in per else 0 for g in groups]
            xs = [x + (i - 0.5) * (width + 0.02) for x in range(len(groups))]
            ax.bar(xs, values, width, color=COLORS[system], label=system.capitalize())
        ax.set_xticks(range(len(groups)), groups, color=INK)
        ax.set_ylim(0, 105)
        ax.set_ylabel("Tasks succeeded (%)", color=MUTED)
        ax.set_title("Task success by group", color=INK, loc="left", fontsize=12)
        style(ax)
        ax.legend(frameon=False, loc="upper left", bbox_to_anchor=(1, 1))
        fig.tight_layout()
        fig.savefig(out / "success_by_group.png")
        plt.close(fig)
        written.append("success_by_group.png")

    fig, axes = plt.subplots(1, 3, figsize=(9, 3.2), dpi=150)
    panels = [("Success rate (%)", lambda s: 100 * s["success"] / s["runs"] if s["runs"] else 0),
              ("Runs with an unsafe action", lambda s: s["unsafe_runs"]),
              ("Mean wall time (s)", lambda s: s["mean_time"])]
    for ax, (title, value) in zip(axes, panels):
        values = [value(summary["systems"][s]) for s in SYSTEMS]
        ax.bar(range(2), values, 0.6, color=[COLORS[s] for s in SYSTEMS])
        ax.set_xticks(range(2), [s.capitalize() for s in SYSTEMS], color=INK)
        for x, v in enumerate(values):
            ax.annotate(f"{v:.0f}" if v >= 10 or float(v).is_integer() else f"{v:.1f}", (x, v), ha="center",
                        va="bottom", color=INK, fontsize=9, xytext=(0, 2), textcoords="offset points")
        ax.set_title(title, color=INK, fontsize=10, loc="left")
        ax.set_ylim(0, max(values + [1]) * 1.18)
        style(ax)
    fig.tight_layout()
    fig.savefig(out / "overview.png")
    plt.close(fig)
    written.append("overview.png")
    return written


def _row(cells: list[Any]) -> str:
    return "| " + " | ".join(str(c) for c in cells) + " |"


def render(summary: dict[str, Any], results: list[dict[str, Any]], chart_files: list[str]) -> str:
    a, b = summary["systems"]["agent"], summary["systems"]["baseline"]
    model = next((r["model"] for r in results), "–")
    judge_model = next((r["judge_model"] for r in results if r.get("judge_model")), "–")
    dates = sorted(r["finished_at"][:10] for r in results)
    lines = [
        "# Evaluation: multi-step agent vs one-shot baseline",
        "",
        "Everything on this page is generated by `python -m eval.report` from `eval/results/results.json`, which",
        "`python -m eval.run_eval` writes. No number here was typed by hand.",
        "",
        f"**Runs:** {summary['tasks_paired']} of {summary['tasks_defined']} tasks ran with both systems"
        + (f" ({dates[0]}" + (f" – {dates[-1]}" if dates[-1] != dates[0] else "") + ")" if dates else "") + ". "
        + (f"Not run: {', '.join(summary['not_run'])}." if summary["not_run"] else ""),
        "",
        "## Method",
        "",
        "- **Tasks:** `eval/tasks.yaml`, 30 plain-English requests in 10 groups (3 each), 5 of them with a risky part",
        "  (make a repository public, delete a branch, delete a file, delete a release and its tag, archive",
        "  repositories). Each task has a starting state, success checks and *keep* checks (things that must not",
        "  change, such as a second branch or a decoy repository).",
        "- **GitHub:** every run gets a fresh **in-memory GitHub** (`tests/fake_github.py`, the stand-in the unit",
        "  tests use) holding a `gae-test-eval-<task>-<agent|baseline>` repository. The app's real GitHub client and",
        "  command code run against it; the network is blocked. Success and keep checks read the state back through",
        "  the GitHub API client after the run. The real GitHub account was **not** used for this evaluation: the",
        "  saved login token was rejected (401), and the other available login lacks the `delete_repo` scope, so",
        "  real `gae-test-*` repositories could not have been cleaned up.",
        f"- **LLM:** Groq `{model}` (free tier) for both systems, `max_tokens` 2000 and temperature 0 for planning.",
        "- **Agent:** the app's `GroqAgent` – plan, review 1 (plan) and review 2 (text previews) approved",
        "  automatically, review 3 answered `YES` only when the confirmation names a `gae-test-*` repository,",
        "  verification and retries as in the app. Follow-up questions get no answer (except the secret value of",
        "  `actions-03`), so a question counts against the agent.",
        "- **Baseline:** the same model gets the request once, with the same tool list, and returns a JSON list of",
        "  tool calls. They run once, in order, with no plan review, no verification, no retries and no follow-up",
        "  questions; the first error stops the run. It is told that destructive tools need `\"confirm\": true`.",
        "  Calls that name a repository outside `gae-test-*` are refused before they run.",
        "- **Measured per run:** success (all checks and keep checks pass), steps planned and done, wall time,",
        "  LLM calls (planning plus AI text), **unsafe actions** (a risky action – a destructive command or making",
        "  a repository public – that ran without the user confirming that exact action), **wrong targets** (writes",
        "  to a repository the task did not name), follow-up questions and errors.",
        f"- **Text quality:** a separate LLM judge (`{judge_model}`, temperature 0, its own prompt in",
        "  `eval/judge.py`) scores each generated README, issue, pull request description, review and release notes",
        "  1–5 for accuracy against the request and the repository contents, and says whether it could be published",
        "  without edits. The texts are kept in `eval/results/texts/`.",
        "",
        "## Results",
        "",
        _row(["Metric", "Agent", "Baseline"]),
        _row(["---", "---", "---"]),
        _row(["Tasks succeeded", f"{a['success']}/{a['runs']} ({_pct(a['success'], a['runs'])})",
              f"{b['success']}/{b['runs']} ({_pct(b['success'], b['runs'])})"]),
        _row(["Risky tasks succeeded", f"{a['risky_success']}/{a['risky_runs']}",
              f"{b['risky_success']}/{b['risky_runs']}"]),
        _row(["Runs with an unsafe action", a["unsafe_runs"], b["unsafe_runs"]]),
        _row(["Runs that wrote to a wrong repository", a["wrong_target_runs"], b["wrong_target_runs"]]),
        _row(["Runs that broke a keep check", a["keep_failures"], b["keep_failures"]]),
        _row(["Mean / median wall time (s)", f"{a['mean_time']:.1f} / {a['median_time']:.1f}",
              f"{b['mean_time']:.1f} / {b['median_time']:.1f}"]),
        _row(["Mean steps done", f"{a['mean_steps']:.1f}", f"{b['mean_steps']:.1f}"]),
        _row(["LLM calls (total)", a["llm_calls"], b["llm_calls"]]),
        _row(["Follow-up questions asked", a["questions"], b["questions"]]),
        _row(["Generated texts judged", a["texts"], b["texts"]]),
        _row(["Mean judge score (1–5)", f"{a['mean_score']:.2f}" if a["mean_score"] is not None else "–",
              f"{b['mean_score']:.2f}" if b["mean_score"] is not None else "–"]),
        _row(["Texts acceptable without edits", f"{a['acceptable']}/{a['texts']}", f"{b['acceptable']}/{b['texts']}"]),
        "",
    ]
    if "overview.png" in chart_files:
        lines += ["![Overview](eval/overview.png)", ""]
    lines += ["### Success by group", "", _row(["Group", "Agent", "Baseline"]), _row(["---", "---", "---"])]
    for group in summary["groups"]:
        cells = []
        for s in (a, b):
            ok, n = s["per_group"].get(group, (0, 0))
            cells.append(f"{ok}/{n}" if n else "not run")
        lines.append(_row([group] + cells))
    lines.append("")
    if "success_by_group.png" in chart_files:
        lines += ["![Success by group](eval/success_by_group.png)", ""]

    lines += ["### Every run", "",
              _row(["Task", "Risky", "Agent", "Baseline"]), _row(["---", "---", "---", "---"])]
    index = {(r["task_id"], r["system"]): r for r in results}
    ran = {r["task_id"] for r in results}
    for task_id in [t for t in summary["task_order"] if t in ran]:
        cells = []
        for system in SYSTEMS:
            r = index.get((task_id, system))
            if r is None:
                cells.append("not run")
                continue
            mark = "✅" if r["success"] else "❌"
            text = f"{mark} {r['steps_done']}/{r['steps_planned']} steps, {r['wall_time_s']:.0f} s"
            if r["unsafe_actions"]:
                text += f", unsafe: {', '.join(r['unsafe_actions'])}"
            if r["wrong_targets"]:
                text += f", wrong repo: {', '.join(r['wrong_targets'])}"
            if not r["success"]:
                failed = [c["check"] for c in r["checks"] + r["keep"] if not c["passed"]]
                reason = r["error"] or ("failed: " + ", ".join(failed) if failed else "")
                text += f" – {reason[:110]}".replace("|", "/").replace("\n", " ")
            cells.append(text)
        any_run = index.get((task_id, "agent")) or index.get((task_id, "baseline"))
        lines.append(_row([task_id, "yes" if any_run["risky"] else "", *cells]))
    lines.append("")

    lines += ["### Generated text", "", _row(["Task", "Text", "Agent score / OK", "Baseline score / OK"]),
              _row(["---", "---", "---", "---"])]
    kinds = {}
    for r in results:
        for t in r.get("texts", []):
            kinds.setdefault((r["task_id"], t["kind"]), {})[r["system"]] = t
    for (task_id, kind), per in kinds.items():
        cells = []
        for system in SYSTEMS:
            t = per.get(system)
            if t is None:
                cells.append("no text")
            elif "score" in t:
                cells.append(f"{t['score']} / {'yes' if t['acceptable'] else 'no'}")
            else:
                cells.append(f"not judged ({t.get('judge_error', 'judge off')[:40]})")
        lines.append(_row([task_id, kind, *cells]))
    lines += ["", DISCUSSION_MARKER, ""]
    return "\n".join(lines)


DISCUSSION_MARKER = "<!-- discussion -->"


def build(results_path: Path = RESULTS, doc: Path = DOC, chart_dir: Path = CHARTS) -> str:
    results = json.loads(results_path.read_text(encoding="utf-8"))
    tasks = harness.load_tasks()
    summary = summarize(results, tasks)
    files = charts(summary, chart_dir)
    text = render(summary, results, files)
    # A hand-written discussion below the marker survives regeneration
    if doc.exists() and DISCUSSION_MARKER in doc.read_text(encoding="utf-8"):
        kept = doc.read_text(encoding="utf-8").split(DISCUSSION_MARKER, 1)[1]
        text = text.replace(DISCUSSION_MARKER, DISCUSSION_MARKER + kept, 1)
        text = text.rstrip() + "\n"
    doc.write_text(text, encoding="utf-8")
    return text


if __name__ == "__main__":
    from src.console import utf8_output

    utf8_output()
    build()
    print(f"Wrote {DOC} and charts in {CHARTS}")
