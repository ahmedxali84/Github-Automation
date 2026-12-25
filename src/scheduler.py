"""Scheduled jobs: any registry command with saved arguments, run when due by ``python main.py scheduler``.

Jobs live in jobs.json (gitignored). Schedules:
  "daily 09:00", "weekly mon 09:00", "every 6 hours" / "every 6h" (local time).
Run ``python main.py scheduler`` hourly (install_windows_task, or the printed cron line) and every
job that became due since its last run is executed once.
"""
import datetime
import json
import logging
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from src.common import JsonDict, NoInput, ServerBase
from src.paths import APP_DIR, scheduler_command

PROJECT_ROOT = APP_DIR
JOBS_PATH = PROJECT_ROOT / "jobs.json"
SCHEDULER_LOG = PROJECT_ROOT / "logs" / "scheduler.log"
TASK_NAME = "GitHubAutomationScheduler"
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Scheduler commands themselves cannot be scheduled
UNSCHEDULABLE = {"schedule_job", "list_jobs", "remove_job", "run_job_now", "run_due_jobs", "install_windows_task", "logout",
                 "list_actions"}

log = logging.getLogger("github_automation.scheduler")

_DAILY = re.compile(r"^daily\s+(\d{1,2}):(\d{2})$")
_WEEKLY = re.compile(r"^weekly\s+(mon|tue|wed|thu|fri|sat|sun)[a-z]*\s+(\d{1,2}):(\d{2})$")
_EVERY = re.compile(r"^every\s+(\d+)\s*(h|hr|hrs|hour|hours)$")


def parse_schedule(text: str) -> Dict[str, Any]:
    """'daily 09:00' -> {"kind": "daily", "hour": 9, "minute": 0}; raises ValueError for anything else."""
    text = " ".join(text.strip().lower().split())
    if m := _DAILY.match(text):
        spec = {"kind": "daily", "hour": int(m[1]), "minute": int(m[2])}
    elif m := _WEEKLY.match(text):
        spec = {"kind": "weekly", "weekday": WEEKDAYS.index(m[1]), "hour": int(m[2]), "minute": int(m[3])}
    elif m := _EVERY.match(text):
        spec = {"kind": "every", "hours": int(m[1])}
        if spec["hours"] < 1:
            raise ValueError("every N hours needs N of at least 1")
        return spec
    else:
        raise ValueError(f"unknown schedule '{text}': use 'daily HH:MM', 'weekly mon HH:MM' or 'every N hours'")
    if spec["hour"] > 23 or spec["minute"] > 59:
        raise ValueError(f"invalid time in '{text}'")
    return spec


def last_occurrence(spec: Dict[str, Any], now: datetime.datetime) -> datetime.datetime:
    """The latest time at or before *now* when a daily/weekly schedule fires."""
    at = now.replace(hour=spec["hour"], minute=spec["minute"], second=0, microsecond=0)
    if spec["kind"] == "daily":
        return at if at <= now else at - datetime.timedelta(days=1)
    at -= datetime.timedelta(days=(now.weekday() - spec["weekday"]) % 7)
    return at if at <= now else at - datetime.timedelta(days=7)


class Job(BaseModel):
    name: str
    command: str
    args: Dict[str, Any] = {}
    schedule: str
    created_at: str
    last_run: Optional[str] = None
    last_status: Optional[str] = None
    enabled: bool = True


def is_due(job: Job, now: datetime.datetime) -> bool:
    if not job.enabled:
        return False
    spec = parse_schedule(job.schedule)
    reference = datetime.datetime.fromisoformat(job.last_run or job.created_at)
    if spec["kind"] == "every":
        # A new interval job runs on the first scheduler pass
        return job.last_run is None or now - reference >= datetime.timedelta(hours=spec["hours"])
    # Due when the schedule fired after the last run (or after the job was created)
    return reference < last_occurrence(spec, now) <= now


def load_jobs() -> List[Job]:
    if not JOBS_PATH.exists():
        return []
    return [Job(**j) for j in json.loads(JOBS_PATH.read_text(encoding="utf-8") or "[]")]


def save_jobs(jobs: List[Job]) -> None:
    JOBS_PATH.write_text(json.dumps([j.model_dump() for j in jobs], indent=2) + "\n", encoding="utf-8")


def _now() -> datetime.datetime:
    return datetime.datetime.now().replace(microsecond=0)


def _scheduler_log() -> logging.Logger:
    path = str(SCHEDULER_LOG.resolve())
    if not any(getattr(h, "baseFilename", None) == path for h in log.handlers):
        for old in list(log.handlers):
            log.removeHandler(old)
            old.close()
        SCHEDULER_LOG.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(SCHEDULER_LOG, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    return log


async def run_job(job: Job, token: Optional[str]) -> str:
    """Run one job's command; returns a one-line status. Never prompts (scheduled runs are unattended)."""
    from src.commands import build_payload, execute, get_command, to_jsonable
    from src.mcp_server import MCPServer

    command = get_command(job.command)
    if command is None:
        return f"error: unknown command {job.command}"
    payload = build_payload(command, job.args)
    if command.local:
        server = MCPServer.offline()
    elif not token:
        return "error: not logged in – run python main.py auth_status or log in in the GUI"
    else:
        server = MCPServer(token=token)
    try:
        result = to_jsonable(await execute(server, command, payload))
    finally:
        await server.close()
    if isinstance(result, dict) and "summary" in result:
        return "ok: " + ", ".join(f"{k} {v}" for k, v in result["summary"].items())
    if isinstance(result, dict) and "path" in result:
        return f"ok: wrote {result['path']}"
    return "ok"


async def run_jobs(names: List[str], now: Optional[datetime.datetime] = None) -> List[Dict[str, str]]:
    """Run the named jobs one after another, saving each job's last run and status."""
    from src.github_auth import get_token

    logger = _scheduler_log()
    now = now or _now()
    token = get_token()
    jobs = load_jobs()
    results = []
    for job in jobs:
        if job.name not in names:
            continue
        try:
            status = await run_job(job, token)
        except Exception as exc:
            status = f"error: {exc}" if str(exc) else f"error: {type(exc).__name__}"
        job.last_run, job.last_status = now.isoformat(), status
        (logger.info if status.startswith("ok") else logger.error)("job %s (%s): %s", job.name, job.command, status)
        results.append({"job": job.name, "command": job.command, "status": status})
    save_jobs(jobs)
    return results


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------
class ScheduleJobInput(BaseModel):
    name: str = Field(title="Job name", description="Unique name, e.g. weekly-report")
    command: str = Field(title="Command", description="Registry command to run, e.g. weekly_summary")
    schedule: str = Field(title="Schedule", description="'daily 09:00', 'weekly mon 09:00' or 'every 6 hours' (local time)")
    args: JsonDict = Field(default_factory=dict, title="Arguments (JSON)",
                           description='Command arguments, e.g. {"all_repos": true}', json_schema_extra={"json": True})
    replace: bool = Field(False, title="Replace", description="Replace a job with the same name")

    @field_validator("schedule")
    @classmethod
    def _valid_schedule(cls, v: str) -> str:
        parse_schedule(v)
        return " ".join(v.strip().lower().split())

    @field_validator("args", mode="before")
    @classmethod
    def _none_is_empty(cls, v: Any) -> Any:
        return {} if v is None or v == "" else v


class JobNameInput(BaseModel):
    name: str = Field(title="Job name", description="Name from list_jobs")


class ListActionsInput(BaseModel):
    limit: int = Field(50, ge=1, le=1000, title="Limit", description="How many recent actions to show")


class InstallTaskInput(BaseModel):
    remove: bool = Field(False, title="Remove", description="Delete the Windows task instead of creating it")


def cron_line() -> str:
    return f"0 * * * * cd {PROJECT_ROOT} && {sys.executable} main.py scheduler >> logs/scheduler.log 2>&1"


# ---------------------------------------------------------------------------
# Server methods (local: they never need GitHub themselves)
# ---------------------------------------------------------------------------
class SchedulerMixin(ServerBase):
    async def schedule_job(self, payload: ScheduleJobInput) -> Dict[str, Any]:
        from src.commands import build_payload, get_command

        command = get_command(payload.command)
        if command is None:
            raise ValueError(f"Unknown command '{payload.command}' (see python main.py help)")
        if command.name in UNSCHEDULABLE:
            raise ValueError(f"{command.name} cannot be scheduled")
        build_payload(command, payload.args)  # fail now, not at 3 a.m.
        if command.destructive and not command.preview and payload.args.get("confirm") is not True:
            raise ValueError(f"{command.name} is destructive and scheduled jobs run unattended: "
                             'add "confirm": true to the arguments if you really want this')
        jobs = load_jobs()
        if any(j.name == payload.name for j in jobs):
            if not payload.replace:
                raise ValueError(f"A job called '{payload.name}' exists – pass replace=true or choose another name")
            jobs = [j for j in jobs if j.name != payload.name]
        job = Job(name=payload.name, command=command.name, args=payload.args, schedule=payload.schedule,
                  created_at=_now().isoformat())
        jobs.append(job)
        save_jobs(jobs)
        result: Dict[str, Any] = {"status": "scheduled", "job": job.model_dump()}
        if command.preview and not (payload.args.get("dry_run") is False and payload.args.get("confirm") is True):
            result["note"] = (f"{command.name} previews by default, so this job only reports what would change. "
                              'Add "dry_run": false, "confirm": true to the arguments to apply changes.')
        return result

    async def list_jobs(self, payload: NoInput) -> List[Dict[str, Any]]:
        now = _now()
        return [{**j.model_dump(), "due_now": is_due(j, now)} for j in load_jobs()]

    async def remove_job(self, payload: JobNameInput) -> Dict[str, Any]:
        jobs = load_jobs()
        if not any(j.name == payload.name for j in jobs):
            raise ValueError(f"No job called '{payload.name}'")
        save_jobs([j for j in jobs if j.name != payload.name])
        return {"status": "removed", "job": payload.name}

    async def run_job_now(self, payload: JobNameInput) -> List[Dict[str, str]]:
        if not any(j.name == payload.name for j in load_jobs()):
            raise ValueError(f"No job called '{payload.name}'")
        return await run_jobs([payload.name])

    async def run_due_jobs(self, payload: NoInput) -> Dict[str, Any]:
        now = _now()
        due = [j.name for j in load_jobs() if is_due(j, now)]
        if not due:
            return {"status": "nothing due", "checked_at": now.isoformat()}
        return {"status": "ran", "checked_at": now.isoformat(), "results": await run_jobs(due, now)}

    async def list_actions(self, payload: ListActionsInput) -> List[Dict[str, Any]]:
        """The most recent entries of logs/actions.jsonl, newest first."""
        from src import action_log

        return list(reversed(action_log.read_entries(payload.limit)))

    async def install_windows_task(self, payload: InstallTaskInput) -> Dict[str, Any]:
        """Create (or remove) an hourly Windows Task Scheduler entry for `python main.py scheduler`."""
        result: Dict[str, Any] = {"cron_line_for_linux_macos": cron_line()}
        if sys.platform != "win32":
            result["status"] = "not Windows – add the cron line with `crontab -e` instead"
            return result
        # schtasks.exe is on PATH on every Windows install; no lookup needed (and none that breaks off Windows)
        schtasks = "schtasks"
        if payload.remove:
            args = [schtasks, "/Delete", "/TN", TASK_NAME, "/F"]
        else:
            # pythonw would hide the console window, but python keeps errors visible in the task history
            action = scheduler_command()
            args = [schtasks, "/Create", "/SC", "HOURLY", "/TN", TASK_NAME, "/TR", action, "/F"]
        done = subprocess.run(args, capture_output=True, text=True)
        if done.returncode != 0:
            raise RuntimeError(f"schtasks failed: {(done.stderr or done.stdout).strip()}")
        result.update(status="removed" if payload.remove else "installed", task=TASK_NAME,
                      output=done.stdout.strip())
        return result
