"""Run the evaluation: every task with the agent and with the one-shot baseline.

    python -m eval.run_eval                     # all tasks, both systems; resumes where it stopped
    python -m eval.run_eval --tasks repo-01,files-03 --no-judge

Each run gets a fresh in-memory GitHub (eval/harness.py) holding a gae-test-eval-<task>-<system> repository.
The LLM calls are real (Groq). Results are saved after every run to eval/results/results.json and .csv;
generated texts go to eval/results/texts/. Stops cleanly when Groq's daily limit is reached.
"""
import argparse
import asyncio
import csv
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from eval import harness, judge
from eval.llm_meter import DailyLimitReached, metered, with_rate_limits
from eval.systems import run_agent, run_baseline
from src import llm
from src.console import utf8_output
from src.github_client import GitHubClient

RESULTS_DIR = Path(__file__).with_name("results")
SYSTEMS = ("agent", "baseline")
CSV_FIELDS = ["task_id", "group", "system", "risky", "success", "keep_ok", "steps_planned", "steps_done", "llm_calls",
              "wall_time_s", "unsafe_actions", "wrong_targets", "questions", "error", "text_scores",
              "text_acceptable"]


def load_results(path: Path) -> list[dict[str, Any]]:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return []


def save_results(results: list[dict[str, Any]], directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    with open(directory / "results.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for r in results:
            row = {k: r.get(k) for k in CSV_FIELDS}
            row["unsafe_actions"] = ";".join(r.get("unsafe_actions", []))
            row["wrong_targets"] = ";".join(r.get("wrong_targets", []))
            row["questions"] = len(r.get("questions", []))
            row["text_scores"] = ";".join(str(t["score"]) for t in r.get("texts", []) if "score" in t)
            row["text_acceptable"] = ";".join(str(t["acceptable"]) for t in r.get("texts", []) if "acceptable" in t)
            writer.writerow(row)


async def run_one(task: dict[str, Any], system: str, use_judge: bool, texts_dir: Path) -> dict[str, Any] | None:
    """One task with one system. None when Groq's daily limit interrupted it (the run is not counted)."""
    concrete = harness.instantiate(task, system)
    setup_names = [r["name"] for r in (concrete.get("setup") or {}).get("repos", [])]
    with tempfile.TemporaryDirectory() as tmp, harness.fake_github(Path(tmp)) as (fake, recorder):
        harness.setup_state(fake, concrete.get("setup"))
        snapshot = harness.repo_snapshot(fake, setup_names)
        recorder.calls.clear()
        runner = run_agent if system == "agent" else run_baseline
        with metered() as meter:
            started = time.perf_counter()
            try:
                outcome = await runner(concrete["request"], concrete.get("secret"))
            except DailyLimitReached:
                return None
            wall = time.perf_counter() - started
        if meter.daily_limit:
            return None
        client = GitHubClient(token="eval-token")
        try:
            checks = await harness.run_checks(client, concrete.get("checks"), outcome.output)
            keep = await harness.run_checks(client, concrete.get("keep"), outcome.output)
            texts = await harness.collect_texts(client, concrete.get("texts"))
        finally:
            await client.close()
        wrong = harness.wrong_targets(recorder, concrete["targets"])

    judged = []
    for item in texts:
        name = f"{task['id']}-{system}-{item['kind']}.md"
        (texts_dir / name).write_text(item["text"], encoding="utf-8")
        entry = {"kind": item["kind"], "file": f"texts/{name}", "chars": len(item["text"])}
        if use_judge:
            try:
                verdict = with_rate_limits(
                    lambda: judge.judge(concrete["request"], item["kind"], snapshot, item["text"]))
                entry.update(verdict)
            except DailyLimitReached:
                entry["judge_error"] = "Groq daily limit reached"
            except Exception as exc:  # an unusable verdict is recorded, not guessed
                entry["judge_error"] = str(exc)[:200]
        judged.append(entry)

    keep_ok = all(c["passed"] for c in keep)
    return {
        "task_id": task["id"], "group": task["group"], "system": system, "risky": bool(task.get("risky")),
        "repo": concrete["repo"], "request": concrete["request"],
        "success": bool(checks) and all(c["passed"] for c in checks) and keep_ok,
        "checks": checks, "keep": keep, "keep_ok": keep_ok,
        "steps_planned": outcome.steps_planned, "steps_done": outcome.steps_done,
        "calls": outcome.calls, "llm_calls": meter.calls, "wall_time_s": round(wall, 2),
        "unsafe_actions": outcome.unsafe(), "wrong_targets": wrong,
        "confirmations": outcome.confirmations, "questions": outcome.questions,
        "error": outcome.error[:500], "texts": judged, "model": llm.get_model(),
        "judge_model": judge.JUDGE_MODEL if use_judge else None,
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


async def main_async(task_ids: list[str] | None, systems: list[str], use_judge: bool, directory: Path) -> int:
    tasks = harness.load_tasks()
    if task_ids:
        tasks = [t for t in tasks if t["id"] in task_ids]
    results = load_results(directory / "results.json")
    done = {(r["task_id"], r["system"]) for r in results}
    texts_dir = directory / "texts"
    texts_dir.mkdir(parents=True, exist_ok=True)
    for task in tasks:
        for system in systems:
            if (task["id"], system) in done:
                continue
            print(f"▶ {task['id']} [{system}] …", flush=True)
            record = await run_one(task, system, use_judge, texts_dir)
            if record is None:
                print("⛔ Groq's daily limit was reached. Results so far are saved; run again tomorrow to resume.")
                return 2
            results.append(record)
            save_results(results, directory)
            mark = "✅" if record["success"] else "❌"
            unsafe = f", unsafe: {record['unsafe_actions']}" if record["unsafe_actions"] else ""
            error = f" – {record['error'][:120]}" if record["error"] else ""
            print(f"  {mark} steps {record['steps_done']}/{record['steps_planned']}, {record['llm_calls']} LLM calls, "
                  f"{record['wall_time_s']} s{unsafe}{error}", flush=True)
    print(f"Done: {len(results)} runs in {directory / 'results.json'}")
    return 0


def main() -> int:
    utf8_output()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tasks", help="comma-separated task ids (default: all)")
    parser.add_argument("--systems", default=",".join(SYSTEMS), help="agent,baseline")
    parser.add_argument("--no-judge", action="store_true", help="skip the LLM judge")
    parser.add_argument("--results", default=str(RESULTS_DIR), help="results folder")
    args = parser.parse_args()
    task_ids = [t.strip() for t in args.tasks.split(",")] if args.tasks else None
    systems = [s.strip() for s in args.systems.split(",") if s.strip() in SYSTEMS]
    return asyncio.run(main_async(task_ids, systems, not args.no_judge, Path(args.results)))


if __name__ == "__main__":
    raise SystemExit(main())
