"""GitHub Actions: workflows, runs, logs, AI failure explanations, workflow templates and secrets."""
import asyncio
import base64
import io
import re
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, SecretStr, field_validator

from src.common import JsonDict, RepoIdentifier, ServerBase, _branch_field, _confirm, _require_confirm, qname
from src.github_client import FileCommit, GitHubAPIError

TEMPLATE_DIR = Path(__file__).parent / "templates" / "workflows"
WORKFLOW_TEMPLATES = ("python-ci", "node-ci", "lint", "pages", "release-on-tag")
# What get_run_logs shows of each failing step
LOG_TAIL_LINES = 80
MAX_STEP_LOG_CHARS = 8_000
MAX_LOG_ZIP_BYTES = 50 * 1024 * 1024
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z ")
# Terminal colour codes in Actions logs, e.g. "\x1b[36;1m"
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SECRET_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

EXPLAIN_SYSTEM = (
    "You are a CI expert. You get a failed GitHub Actions run: the workflow, the failing jobs and steps, "
    "and the end of each failing step's log. Explain the most likely cause and how to fix it. Answer with JSON "
    'only: {"cause": "...", "fix": "...", "details": "..."}. cause: one or two plain sentences. fix: concrete '
    "steps (commands or file changes). details: optional extra context. If the logs do not show the cause, "
    "say so and suggest what to check."
)


class WorkflowInfo(BaseModel):
    id: int
    name: str
    path: str
    state: str


class RunInfo(BaseModel):
    id: int
    name: Optional[str] = None
    workflow_id: Optional[int] = None
    head_branch: Optional[str] = None
    event: Optional[str] = None
    status: Optional[str] = None
    conclusion: Optional[str] = None
    run_attempt: int = 1
    html_url: Optional[str] = None
    created_at: Optional[str] = None


class StepInfo(BaseModel):
    number: int
    name: str
    status: Optional[str] = None
    conclusion: Optional[str] = None


class JobInfo(BaseModel):
    id: int
    name: str
    status: Optional[str] = None
    conclusion: Optional[str] = None
    html_url: Optional[str] = None
    steps: List[StepInfo] = []


class RunDetails(RunInfo):
    jobs: List[JobInfo] = []


class StepLog(BaseModel):
    job: str
    step: Optional[str] = None
    log_tail: str


class RunLogs(BaseModel):
    run_id: int
    conclusion: Optional[str] = None
    failed_steps: List[StepLog] = []
    note: Optional[str] = None


class FailureExplanation(BaseModel):
    run_id: int
    workflow: Optional[str] = None
    html_url: Optional[str] = None
    failing_steps: List[str] = []
    cause: str
    fix: str
    details: Optional[str] = None


class SecretInfo(BaseModel):
    name: str
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


def _run(data: Dict[str, Any]) -> RunInfo:
    return RunInfo(**{k: data.get(k) for k in RunInfo.model_fields if data.get(k) is not None})


def _job(data: Dict[str, Any]) -> JobInfo:
    return JobInfo(id=data["id"], name=data.get("name", ""), status=data.get("status"),
                   conclusion=data.get("conclusion"), html_url=data.get("html_url"),
                   steps=[StepInfo(number=s["number"], name=s.get("name", ""), status=s.get("status"),
                                   conclusion=s.get("conclusion")) for s in data.get("steps") or []])


def _norm(name: str) -> str:
    # Log zips replace characters such as "/" or ":" in job names; compare letters and digits only
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _clean_lines(text: str) -> List[str]:
    """Log lines without the byte-order mark, timestamps and colour codes."""
    return [TIMESTAMP.sub("", ANSI.sub("", line)) for line in text.lstrip("\ufeff").splitlines()]


def _tail(text: str, lines: int = LOG_TAIL_LINES) -> str:
    cleaned = _clean_lines(text)
    tail = "\n".join(cleaned[-lines:])
    return tail[-MAX_STEP_LOG_CHARS:]


def _error_tail(text: str, lines: int = LOG_TAIL_LINES) -> str:
    """The lines up to the last ##[error] (or the end), so the tail shows what failed."""
    cleaned = _clean_lines(text)
    errors = [i for i, line in enumerate(cleaned) if "##[error]" in line]
    end = errors[-1] + 1 if errors else len(cleaned)
    return "\n".join(cleaned[max(0, end - lines):end])[-MAX_STEP_LOG_CHARS:]


def failing_step_logs(archive: bytes, jobs: List[JobInfo], lines: int = LOG_TAIL_LINES) -> List[StepLog]:
    """Find the log text of every failed step inside a run's log zip.

    The zip holds ``<job>/<n>_<step>.txt`` per step and/or ``<n>_<job>.txt`` per job.
    """
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        files = {name: zf.read(name).decode("utf-8", errors="replace") for name in zf.namelist() if name.endswith(".txt")}
    found: List[StepLog] = []
    for job in jobs:
        if job.conclusion not in ("failure", "timed_out", "cancelled"):
            continue
        folder_files = {name: text for name, text in files.items()
                        if "/" in name and _norm(name.split("/", 1)[0]) == _norm(job.name)}
        failed = [s for s in job.steps if s.conclusion in ("failure", "timed_out", "cancelled")]
        for step in failed:
            match = next((text for name, text in folder_files.items()
                          if name.rsplit("/", 1)[-1].startswith(f"{step.number}_")), None)
            if match is not None:
                found.append(StepLog(job=job.name, step=step.name, log_tail=_tail(match, lines)))
        if any(log.job == job.name for log in found):
            continue
        # Newer zips: one file per job at the top level, "<n>_<job name>.txt"
        whole = next((text for name, text in files.items()
                      if "/" not in name and _norm(re.sub(r"^\d+_", "", name[:-4])) == _norm(job.name)), None)
        if whole is not None:
            found.append(StepLog(job=job.name, step=failed[0].name if failed else None, log_tail=_error_tail(whole, lines)))
    return found


def workflow_template(name: str) -> str:
    return (TEMPLATE_DIR / f"{name}.yml").read_text(encoding="utf-8")


def encrypt_secret(public_key_b64: str, value: str) -> str:
    """Encrypt a secret for GitHub with the repository's public key (libsodium sealed box)."""
    from nacl.public import PublicKey, SealedBox

    box = SealedBox(PublicKey(base64.b64decode(public_key_b64)))
    return base64.b64encode(box.encrypt(value.encode("utf-8"))).decode("ascii")


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------
RunStatus = Literal["completed", "in_progress", "queued", "success", "failure", "cancelled", "skipped", "timed_out"]


class ListRunsInput(RepoIdentifier):
    workflow: Optional[str] = Field(None, title="Workflow (optional)", description="Workflow file name (ci.yml) or ID")
    branch: Optional[str] = Field(None, title="Branch (optional)", description="Only runs on this branch")
    status: Optional[RunStatus] = Field(None, title="Status (optional)", description="e.g. failure, success, in_progress")
    limit: int = Field(20, ge=1, title="Limit", description="Maximum number of runs to return")

    @field_validator("status", mode="before")
    @classmethod
    def _blank(cls, v: Any) -> Any:
        return (v.strip() or None) if isinstance(v, str) else v


class RunIdInput(RepoIdentifier):
    run_id: int = Field(ge=1, title="Run ID", description="Run ID from list_workflow_runs")


class RunLogsInput(RunIdInput):
    lines: int = Field(LOG_TAIL_LINES, ge=5, le=1000, title="Lines", description="Log lines to show per failing step")


class TriggerWorkflowInput(RepoIdentifier):
    workflow: str = Field(title="Workflow", description="Workflow file name (e.g. ci.yml) or ID")
    ref: Optional[str] = _branch_field("Branch or tag to run on")
    inputs: Optional[JsonDict] = Field(None, title="Inputs (optional, JSON)",
                                       description='workflow_dispatch inputs as JSON, e.g. {"env": "staging"}',
                                       json_schema_extra={"json": True})


class AddWorkflowInput(RepoIdentifier):
    template: Literal["python-ci", "node-ci", "lint", "pages", "release-on-tag"] = Field(
        title="Template",
        description="python-ci (pytest on 3.10-3.13), node-ci, lint (ruff/flake8), pages (static site), release-on-tag",
    )
    branch: Optional[str] = _branch_field("Branch to commit to")
    overwrite: bool = Field(False, title="Overwrite", description="Replace the workflow file if it exists")


class SetSecretInput(RepoIdentifier):
    name: str = Field(title="Secret name", description="e.g. PYPI_TOKEN (letters, digits, underscores)")
    value: SecretStr = Field(title="Value", description="The secret value; it is encrypted before it leaves this computer",
                             json_schema_extra={"secret": True})

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        v = v.strip().upper()
        if not SECRET_NAME.match(v) or v.startswith("GITHUB_"):
            raise ValueError("use letters, digits and underscores, not starting with a digit or GITHUB_")
        return v


class DeleteSecretInput(RepoIdentifier):
    name: str = Field(title="Secret name", description="Secret to delete")
    confirm: bool = _confirm("workflows can no longer use the secret")


# ---------------------------------------------------------------------------
# Server methods
# ---------------------------------------------------------------------------
class ActionsMixin(ServerBase):
    def _actions(self, p: RepoIdentifier) -> str:
        return f"/repos/{p.owner}/{p.repo}/actions"

    async def list_workflows(self, payload: RepoIdentifier) -> List[WorkflowInfo]:
        data = await self.client.paginate(f"{self._actions(payload)}/workflows")
        return [WorkflowInfo(id=w["id"], name=w["name"], path=w["path"], state=w["state"]) for w in data]

    async def list_workflow_runs(self, payload: ListRunsInput) -> List[RunInfo]:
        url = f"{self._actions(payload)}/workflows/{qname(payload.workflow)}/runs" if payload.workflow \
            else f"{self._actions(payload)}/runs"
        params = {k: v for k, v in (("branch", payload.branch), ("status", payload.status)) if v}
        return [_run(r) for r in await self.client.paginate(url, params=params, limit=payload.limit)]

    async def _jobs(self, payload: RunIdInput) -> List[JobInfo]:
        data = await self.client.paginate(f"{self._actions(payload)}/runs/{payload.run_id}/jobs")
        return [_job(j) for j in data]

    async def get_run(self, payload: RunIdInput) -> RunDetails:
        run = await self.client.request("GET", f"{self._actions(payload)}/runs/{payload.run_id}")
        return RunDetails(**_run(run).model_dump(), jobs=await self._jobs(payload))

    async def trigger_workflow(self, payload: TriggerWorkflowInput) -> Dict[str, Any]:
        ref = payload.ref or await self._default_branch(payload.owner, payload.repo)
        body: Dict[str, Any] = {"ref": ref}
        if payload.inputs:
            body["inputs"] = {k: str(v) if not isinstance(v, str) else v for k, v in payload.inputs.items()}
        url = f"{self._actions(payload)}/workflows/{qname(payload.workflow)}/dispatches"
        try:
            await self.client.request("POST", url, json=body)
        except GitHubAPIError as exc:
            if exc.status_code == 422:
                raise ValueError(f"GitHub refused to start '{payload.workflow}' – it needs an 'on: workflow_dispatch' "
                                 f"trigger and valid inputs ({exc})") from None
            raise
        return {"status": "triggered", "workflow": payload.workflow, "ref": ref,
                "note": "The run appears in list_workflow_runs after a few seconds."}

    async def _run_action(self, payload: RunIdInput, action: str, status: str) -> Dict[str, Any]:
        try:
            await self.client.request("POST", f"{self._actions(payload)}/runs/{payload.run_id}/{action}")
        except GitHubAPIError as exc:
            if exc.status_code in (403, 409):
                raise ValueError(f"GitHub refused to {action.replace('-', ' ')} run {payload.run_id}: {exc}") from None
            raise
        return {"status": status, "run_id": payload.run_id}

    async def rerun_run(self, payload: RunIdInput) -> Dict[str, Any]:
        return await self._run_action(payload, "rerun", "re-run requested")

    async def rerun_failed_jobs(self, payload: RunIdInput) -> Dict[str, Any]:
        return await self._run_action(payload, "rerun-failed-jobs", "re-run of failed jobs requested")

    async def cancel_run(self, payload: RunIdInput) -> Dict[str, Any]:
        return await self._run_action(payload, "cancel", "cancel requested")

    async def get_run_logs(self, payload: RunLogsInput) -> RunLogs:
        run = await self.client.request("GET", f"{self._actions(payload)}/runs/{payload.run_id}")
        jobs = await self._jobs(payload)
        result = RunLogs(run_id=payload.run_id, conclusion=run.get("conclusion"))
        if not any(j.conclusion in ("failure", "timed_out", "cancelled") for j in jobs):
            result.note = (f"No failed job in run {payload.run_id} (status {run.get('status')}, "
                           f"conclusion {run.get('conclusion')}).")
            return result
        try:
            archive = await self.client.download(f"{self._actions(payload)}/runs/{payload.run_id}/logs")
        except GitHubAPIError as exc:
            if exc.status_code in (404, 410):
                result.note = "The logs of this run have expired or were deleted."
                return result
            raise
        if len(archive) > MAX_LOG_ZIP_BYTES:
            result.note = f"The log archive is {len(archive) // 2**20} MB – open the run on github.com instead."
            return result
        result.failed_steps = failing_step_logs(archive, jobs, payload.lines)
        if not result.failed_steps:
            result.note = "Could not find the failing step's log in the archive – open the run on github.com."
        return result

    async def explain_failure(self, payload: RunIdInput) -> FailureExplanation:
        run = await self.client.request("GET", f"{self._actions(payload)}/runs/{payload.run_id}")
        logs = await self.get_run_logs(RunLogsInput(owner=payload.owner, repo=payload.repo, run_id=payload.run_id))
        if not logs.failed_steps:
            raise ValueError(logs.note or f"Run {payload.run_id} has no failing step to explain")
        excerpt = "\n\n".join(f"### Job '{s.job}', step '{s.step}'\n{s.log_tail}" for s in logs.failed_steps)
        user = (f"Workflow: {run.get('name')} (event {run.get('event')}, branch {run.get('head_branch')})\n\n"
                f"Failing steps and the end of their logs:\n\n{excerpt}")
        data = await asyncio.to_thread(self._ai_json, EXPLAIN_SYSTEM, user, 1500)
        if not isinstance(data, dict) or not data.get("cause"):
            raise RuntimeError("The AI did not return an explanation")
        return FailureExplanation(
            run_id=payload.run_id, workflow=run.get("name"), html_url=run.get("html_url"),
            failing_steps=[f"{s.job} › {s.step}" for s in logs.failed_steps],
            cause=str(data["cause"]).strip(), fix=str(data.get("fix") or "").strip(),
            details=str(data["details"]).strip() if data.get("details") else None,
        )

    async def add_workflow(self, payload: AddWorkflowInput) -> FileCommit:
        await self._ensure_scopes("workflow")
        path = f".github/workflows/{payload.template}.yml"
        if not payload.overwrite and await self.client.file_sha(payload.owner, payload.repo, path, payload.branch):
            raise ValueError(f"{path} already exists in {payload.owner}/{payload.repo} – pass overwrite=true to replace it")
        return await self._commit_file(payload.owner, payload.repo, path, workflow_template(payload.template),
                                       f"ci: add {payload.template} workflow", payload.branch)

    # Secrets ----------------------------------------------------------------
    async def list_repo_secrets(self, payload: RepoIdentifier) -> List[SecretInfo]:
        data = await self.client.paginate(f"{self._actions(payload)}/secrets")
        return [SecretInfo(**{k: s.get(k) for k in SecretInfo.model_fields}) for s in data]

    async def set_repo_secret(self, payload: SetSecretInput) -> Dict[str, Any]:
        key = await self.client.request("GET", f"{self._actions(payload)}/secrets/public-key")
        encrypted = encrypt_secret(key["key"], payload.value.get_secret_value())
        await self.client.request("PUT", f"{self._actions(payload)}/secrets/{payload.name}",
                                  json={"encrypted_value": encrypted, "key_id": key["key_id"]})
        # The value is never returned or logged
        return {"status": "saved", "secret": payload.name, "repo": f"{payload.owner}/{payload.repo}"}

    async def delete_repo_secret(self, payload: DeleteSecretInput) -> Dict[str, Any]:
        _require_confirm(payload, "Deleting a secret")
        await self.client.request("DELETE", f"{self._actions(payload)}/secrets/{qname(payload.name)}")
        return {"status": "deleted", "secret": payload.name, "repo": f"{payload.owner}/{payload.repo}"}
