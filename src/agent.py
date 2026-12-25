"""Plain-English agent: one request becomes an ordered plan of registry commands.

    request ──LLM──> plan ──review 1 (approve / edit / cancel)──> for each step:
        resolve {{stepN.field}} references to earlier results
        review 2: preview generated text before it is written
        review 3: destructive steps need YES (bulk steps: preview first, then YES)
        run (temporary errors retried up to 3 times), verify by reading GitHub again
        stop at the first failed step and report what was and was not done

The agent keeps a short memory of the session ("now add a dev branch to it").
The UI is pluggable: ConsoleUI for the terminal, the GUI's Assistant tab brings its own.
"""
import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, ValidationError

from src import llm
from src.commands import (
    Command, build_payload, confirm_message, describe_commands_compact, execute, field_specs, format_validation_error,
    get_command, to_jsonable,
)
from src.github_auth import get_token, start_device_flow
from src.github_client import GitHubAPIError
from src.mcp_server import MCPServer

MAX_RETRIES = 3
RETRY_DELAY = 2.0
MAX_STEPS = 12
MEMORY_TURNS = 6
# Groq's free tier counts prompt + max_tokens against 8,000 tokens per minute
PLAN_MAX_TOKENS = 2000
# Text longer than this (or any multiline field) is shown before it is written
PREVIEW_MIN_CHARS = 200
REFERENCE = re.compile(r"\{\{\s*step(\d+)(?:\.([\w.\-]+))?\s*\}\}")


def parse_plan(text: str) -> Dict[str, Any]:
    """Parse the LLM's JSON plan, tolerating ``` fences and stray prose around it."""
    try:
        plan = llm.parse_json(text)
    except RuntimeError as exc:
        raise RuntimeError(f"Failed to parse LLM JSON plan. {exc}") from None
    if not isinstance(plan, dict):
        raise RuntimeError(f"LLM plan is not a JSON object: {text}")
    return plan


@dataclass
class Step:
    tool: str
    args: Dict[str, Any]
    note: str = ""
    status: str = "pending"  # pending, running, done, failed, skipped, cancelled
    detail: str = ""
    result: Any = None


@dataclass
class Plan:
    steps: List[Step] = field(default_factory=list)
    question: Optional[str] = None
    summary: str = ""
    request: str = ""  # the request (with follow-up answers) this plan was made from


def plan_from_json(data: Dict[str, Any]) -> Plan:
    """Accept {"steps": [...]} as well as the older single-call {"tool": ..., "args": ...}."""
    raw_steps = data.get("steps")
    if raw_steps is None and data.get("tool"):
        raw_steps = [{"tool": data["tool"], "args": data.get("args") or {}}]
    steps = []
    for item in raw_steps or []:
        if not isinstance(item, dict):
            continue
        args = dict(item.get("args") or {})
        # The LLM can never confirm a destructive action by itself
        args.pop("confirm", None)
        steps.append(Step(tool=str(item.get("tool") or ""), args=args, note=str(item.get("note") or "")))
    return Plan(steps=steps, question=data.get("question") or None, summary=str(data.get("summary") or ""))


def references(value: Any) -> List[Tuple[int, Optional[str]]]:
    if isinstance(value, str):
        return [(int(n), path) for n, path in REFERENCE.findall(value)]
    if isinstance(value, list):
        return [r for v in value for r in references(v)]
    if isinstance(value, dict):
        return [r for v in value.values() for r in references(v)]
    return []


def _lookup(result: Any, path: Optional[str]) -> Any:
    value = to_jsonable(result)
    for part in (path or "").split("."):
        if not part:
            continue
        if isinstance(value, list) and part.isdigit():
            value = value[int(part)]
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            raise KeyError(part)
    return value


def resolve(value: Any, results: Dict[int, Any]) -> Any:
    """Replace {{stepN.path}} with values from earlier results; a whole-string reference keeps its type."""
    if isinstance(value, list):
        return [resolve(v, results) for v in value]
    if isinstance(value, dict):
        return {k: resolve(v, results) for k, v in value.items()}
    if not isinstance(value, str) or "{{" not in value:
        return value

    def get(number: int, path: Optional[str]) -> Any:
        if number not in results:
            raise ValueError(f"refers to step {number}, which has not run")
        try:
            return _lookup(results[number], path)
        except (KeyError, IndexError):
            raise ValueError(f"step {number} has no '{path}' in its result") from None

    whole = REFERENCE.fullmatch(value.strip())
    if whole:
        return get(int(whole.group(1)), whole.group(2))
    return REFERENCE.sub(lambda m: str(get(int(m.group(1)), m.group(2))), value)


def is_temporary(exc: BaseException) -> bool:
    if isinstance(exc, GitHubAPIError):
        return exc.status_code >= 500 or exc.status_code == 429
    return isinstance(exc, (httpx.TransportError, asyncio.TimeoutError))


# ---------------------------------------------------------------------------
# User interaction
# ---------------------------------------------------------------------------
class ConsoleUI:
    """Terminal prompts. Every method may block; the agent calls them in a worker thread."""

    def say(self, text: str) -> None:
        print(text)

    def ask(self, question: str, secret: bool = False) -> str:
        if secret:
            import getpass
            return getpass.getpass(f"❓ {question} (hidden): ")
        return input(f"❓ {question} ")

    def review_plan(self, plan: Plan, text: str) -> str:
        """Return "approve", "cancel" or a plain-English change to the plan."""
        print(text)
        answer = input("Approve this plan? [Y]es / [n]o / or type a change: ").strip()
        if answer.lower() in ("", "y", "yes", "ok", "approve", "a"):
            return "approve"
        if answer.lower() in ("n", "no", "cancel", "c", "stop"):
            return "cancel"
        return answer

    def preview_text(self, title: str, text: str) -> bool:
        print(f"\n── Preview: {title} ──\n{text}\n── end of preview ──")
        return input("Write this? [Y/n]: ").strip().lower() in ("", "y", "yes")

    def confirm(self, message: str) -> bool:
        print(f"⚠️  DESTRUCTIVE ACTION REQUESTED: {message}")
        return input("Type 'YES' to confirm: ").strip().upper() == "YES"

    def progress(self, index: int, step: Step) -> None:
        icon = {"running": "⏳", "done": "✅", "failed": "❌", "skipped": "⏭️", "cancelled": "🚫"}.get(step.status, "•")
        print(f"{icon} Step {index}: {step.tool} {step.detail}".rstrip())


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------
class GroqAgent:
    def __init__(self, token: Optional[str] = None, ui: Any = None):
        token = token or get_token()
        if not token:
            print("🔐  No GitHub token found – starting OAuth device flow…")
            token = start_device_flow()
        # A single MCPServer instance reuses the same GitHub token.
        self.mcp = MCPServer(token=token)
        self.ui = ui or ConsoleUI()
        self.memory: List[str] = []  # short summaries of earlier requests in this session
        self.context: Dict[str, Any] = {}  # last owner / repo / issue / PR touched
        self._sleep = asyncio.sleep

    @staticmethod
    def system_prompt(session: str = "") -> str:
        # Tool docs come from the command registry, so new commands appear automatically.
        return (
            "You are an assistant that turns plain-English GitHub requests into a plan of tool calls. "
            "Return **only** valid JSON:\n"
            '{"summary": "one line", "steps": [{"tool": "<tool name>", "args": {...}, "note": "why"}]}\n'
            "Steps run in order. A later step can use an earlier result with {{stepN.field}}, e.g. "
            "{{step1.repo.name}}, {{step2.number}} or {{step1.html_url}} (N counts from 1). "
            "Use only these tools and arguments:\n"
            f"{describe_commands_compact()}\n\n"
            "Rules:\n"
            "- Leave out optional arguments the user did not mention.\n"
            "- owner defaults to the logged-in user: leave it out unless the user names another owner.\n"
            "- If a required value (for example which repository) is unknown and the session context does not "
            'answer it, return {"question": "<what you need to know>"} instead of guessing.\n'
            "- Never set confirm yourself – destructive tools are confirmed by the user.\n"
            "- Never put secret values (tokens, passwords) in args; leave them out and the user is asked.\n"
            "- For an AI-written README use create_repo's readme_prompt or generate_readmes' user_prompt.\n"
            f"- At most {MAX_STEPS} steps.\n"
            + (f"\nSession context:\n{session}\n" if session else "")
        )

    def _session_text(self) -> str:
        lines = []
        if self.context.get("owner") and self.context.get("repo"):
            lines.append(f"Last repository: {self.context['owner']}/{self.context['repo']} "
                         "(\"it\" / \"the repo\" means this one)")
        for key in ("issue", "pr", "branch"):
            if self.context.get(key):
                lines.append(f"Last {key}: {self.context[key]}")
        if self.memory:
            lines.append("Earlier in this session:\n" + "\n".join(f"- {m}" for m in self.memory[-MEMORY_TURNS:]))
        return "\n".join(lines)

    async def _llm_plan(self, user_prompt: str) -> Dict[str, Any]:
        """Ask Groq for a JSON plan."""
        raw = await asyncio.to_thread(llm.chat, self.system_prompt(self._session_text()), user_prompt, PLAN_MAX_TOKENS, 0.0)
        return parse_plan(raw)

    async def _ui(self, method: str, *args: Any) -> Any:
        # UI calls may block (input(), a GUI dialog) – keep them off the event loop
        return await asyncio.to_thread(getattr(self.ui, method), *args)

    # -- planning ------------------------------------------------------------
    async def _owner(self) -> str:
        return await self.mcp._login()

    async def _complete_step(self, index: int, step: Step) -> Optional[str]:
        """Fill the default owner and ask for missing required values. Returns an error message or None."""
        command = get_command(step.tool)
        if command is None:
            return f"unknown tool '{step.tool}'"
        step.tool = command.name
        fields = command.input_model.model_fields
        if "owner" in fields and not step.args.get("owner"):
            step.args["owner"] = await self._owner()
        specs = {s.name: s for s in field_specs(command.input_model)}
        for _ in range(len(fields) + 1):
            # References are resolved at run time; validate the rest now
            probe = {k: v for k, v in step.args.items() if not references(v)}
            try:
                build_payload(command, probe)
                return None
            except ValidationError as exc:
                missing = [e["loc"][0] for e in exc.errors() if e["type"] == "missing" and e["loc"]]
                missing = [m for m in missing if m not in step.args]
                others = [e for e in exc.errors() if e["type"] != "missing" and (not e["loc"] or e["loc"][0] in probe)]
                if others or not missing:
                    if not others:
                        return None  # only referenced fields are "missing"
                    return f"Invalid arguments for {command.name}: {format_validation_error(exc)}"
                name = missing[0]
                spec = specs.get(name)
                label = spec.help if spec and spec.help else name
                answer = (await self._ui("ask", f"Step {index} ({command.name}) needs {name} – {label}:",
                                         bool(spec and spec.secret))).strip()
                if not answer:
                    return f"{command.name} needs {name}"
                step.args[name] = answer
            except ValueError as exc:  # unknown argument
                return str(exc)
        return f"could not complete the arguments of {command.name}"

    def plan_text(self, plan: Plan) -> str:
        lines = [f"📋 Plan{': ' + plan.summary if plan.summary else ''}"]
        for i, step in enumerate(plan.steps, 1):
            command = get_command(step.tool)
            secret = {s.name for s in field_specs(command.input_model) if s.secret} if command else set()
            shown = []
            for key, value in step.args.items():
                if key in secret:
                    value = "***"
                elif isinstance(value, str) and len(value) > 80:
                    value = value[:77] + "…"
                shown.append(f"{key}={json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value}")
            flags = ""
            if command and command.preview:
                flags = "  [preview first]"
            elif command and command.destructive:
                flags = "  [destructive – asks YES]"
            lines.append(f"  {i}. {step.tool}({', '.join(shown)}){flags}")
            if step.note:
                lines.append(f"       {step.note}")
            if command and command.destructive and not references(step.args):
                # Name the exact target already in the plan
                try:
                    lines.append(f"       ⚠️  {confirm_message(command, build_payload(command, step.args))}")
                except (ValidationError, ValueError, KeyError):
                    pass
        return "\n".join(lines)

    async def make_plan(self, request: str) -> Optional[Plan]:
        """Plan a request, asking follow-up questions; None if the request cannot be planned."""
        prompt = request
        for _ in range(3):
            plan = plan_from_json(await self._llm_plan(prompt))
            if plan.question and not plan.steps:
                answer = (await self._ui("ask", plan.question)).strip()
                if not answer:
                    return None
                prompt = f"{prompt}\n\nQuestion: {plan.question}\nAnswer: {answer}"
                continue
            break
        else:
            self.ui.say("❓ Could not work out a plan – please rephrase the request.")
            return None
        if not plan.steps:
            self.ui.say("❓ Could not determine a tool from the prompt.")
            return None
        if len(plan.steps) > MAX_STEPS:
            self.ui.say(f"❌ The plan has {len(plan.steps)} steps; split the request (at most {MAX_STEPS}).")
            return None
        for i, step in enumerate(plan.steps, 1):
            problem = await self._complete_step(i, step)
            if problem:
                self.ui.say(f"❌ {problem}")
                return None
        plan.request = prompt
        return plan

    # -- running ---------------------------------------------------------------
    async def _run_with_retries(self, command: Command, payload: BaseModel) -> Any:
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return await execute(self.mcp, command, payload)
            except Exception as exc:
                if attempt == MAX_RETRIES or not is_temporary(exc):
                    raise
                await self._sleep(RETRY_DELAY * attempt)
        raise AssertionError("unreachable")

    async def _verify(self, command: Command, payload: BaseModel, result: Any) -> Optional[str]:
        """Read GitHub again after a write; returns a problem or None."""
        client, p = self.mcp.client, payload
        try:
            if command.name == "create_repo":
                await client.get_repo(result.repo.owner, result.repo.name)
            elif command.name == "create_branch":
                await client.get_branch(p.owner, p.repo, p.name)
            elif command.name in ("write_file", "upload_file", "add_workflow"):
                if await client.file_sha(p.owner, p.repo, result.path, getattr(p, "branch", None)) is None:
                    return f"{result.path} is not there"
            elif command.name == "create_issue":
                await client.request("GET", f"/repos/{p.owner}/{p.repo}/issues/{result.number}")
            elif command.name == "create_pr":
                await client.request("GET", f"/repos/{p.owner}/{p.repo}/pulls/{result.number}")
            elif command.name == "create_release":
                await client.request("GET", f"/repos/{p.owner}/{p.repo}/releases/{result.id}")
            elif command.name == "delete_branch":
                try:
                    await client.get_branch(p.owner, p.repo, p.name)
                    return f"branch {p.name} still exists"
                except GitHubAPIError as exc:
                    if exc.status_code != 404:
                        raise
        except GitHubAPIError as exc:
            return f"could not read it back ({exc.status_code})"
        return None

    async def _preview_generated(self, command: Command, payload: BaseModel, step: Step) -> bool:
        """Review 2: show text the step is about to write (AI drafts passed on, file content, bodies)."""
        specs = {s.name: s for s in field_specs(command.input_model)}
        for name, value in payload.model_dump().items():
            spec = specs.get(name)
            if not isinstance(value, str) or not value or (spec and spec.secret):
                continue
            generated = bool(references(step.args.get(name)))
            if generated or (spec and spec.multiline and len(value) >= PREVIEW_MIN_CHARS) or name == "content":
                title = f"{command.name} → {name}"
                if not await self._ui("preview_text", title, value):
                    return False
        return True

    def _remember(self, command: Command, payload: BaseModel, result: Any) -> None:
        data = payload.model_dump()
        if data.get("owner") and data.get("repo"):
            self.context.update(owner=data["owner"], repo=data["repo"])
        if command.name == "create_repo":
            self.context.update(owner=result.repo.owner, repo=result.repo.name)
        if command.name == "create_issue":
            self.context["issue"] = f"#{result.number}"
        if command.name == "create_pr":
            self.context["pr"] = f"#{result.number}"
        if command.name == "create_branch":
            self.context["branch"] = data["name"]

    async def _run_step(self, index: int, step: Step, results: Dict[int, Any]) -> bool:
        command = get_command(step.tool)
        step.status = "running"
        await self._ui("progress", index, step)
        try:
            args = resolve(step.args, results)
            payload = build_payload(command, args)
        except ValidationError as exc:
            return await self._fail(index, step, f"invalid arguments: {format_validation_error(exc)}")
        except ValueError as exc:
            return await self._fail(index, step, str(exc))

        if command.writes and not await self._preview_generated(command, payload, step):
            step.status, step.detail = "cancelled", "you declined the preview"
            await self._ui("progress", index, step)
            return False

        try:
            if command.preview:
                preview = await self._run_with_retries(command, payload.model_copy(update={"dry_run": True, "confirm": False}))
                changes = [r.repo for r in preview.results if r.status == "would change"]
                listing = "\n".join(f"  {r.repo}: {r.status} {r.detail}" for r in preview.results)
                await self._ui("say", f"🔎 Preview of step {index}:\n{listing or '  (no repositories)'}")
                if not changes:
                    step.status, step.detail, step.result = "done", "nothing to change", preview
                    results[index] = preview
                    await self._ui("progress", index, step)
                    return True
                if not await self._ui("confirm", f"{confirm_message(command, payload)}: {', '.join(changes)}"):
                    step.status, step.detail = "cancelled", "not confirmed"
                    await self._ui("progress", index, step)
                    return False
                payload = payload.model_copy(update={"dry_run": False, "confirm": True, "repos": changes,
                                                     "all_repos": False})
            elif command.destructive:
                if not await self._ui("confirm", confirm_message(command, payload)):
                    step.status, step.detail = "cancelled", "not confirmed"
                    await self._ui("progress", index, step)
                    return False
                payload.confirm = True
            result = await self._run_with_retries(command, payload)
        except Exception as exc:
            return await self._fail(index, step, str(exc) or type(exc).__name__)

        problem = await self._verify(command, payload, result) if command.writes else None
        if problem:
            return await self._fail(index, step, f"ran, but the check failed: {problem}")
        results[index] = result
        step.status, step.result = "done", result
        step.detail = _short(result)
        self._remember(command, payload, result)
        await self._ui("progress", index, step)
        return True

    async def _fail(self, index: int, step: Step, message: str) -> bool:
        step.status, step.detail = "failed", message
        await self._ui("progress", index, step)
        return False

    async def run_plan(self, plan: Plan) -> Dict[str, Any]:
        results: Dict[int, Any] = {}
        for i, step in enumerate(plan.steps, 1):
            if not await self._run_step(i, step, results):
                for later in plan.steps[i:]:
                    later.status = "skipped"
                break
        done = [f"{i}. {s.tool}" for i, s in enumerate(plan.steps, 1) if s.status == "done"]
        not_done = [f"{i}. {s.tool} ({s.status}{': ' + s.detail if s.detail and s.status != 'skipped' else ''})"
                    for i, s in enumerate(plan.steps, 1) if s.status != "done"]
        return {"done": done, "not_done": not_done, "results": {i: to_jsonable(r) for i, r in results.items()}}

    async def handle(self, user_prompt: str) -> Optional[Dict[str, Any]]:
        """Plan → review → run → report, for one request."""
        try:
            plan = await self.make_plan(user_prompt)
        except Exception as exc:  # the LLM call failed (no key, rate limit, network) or gave no JSON
            self.ui.say(f"❌ Could not plan the request: {exc}")
            return None
        if plan is None:
            return None
        for _ in range(5):
            decision = await self._ui("review_plan", plan, self.plan_text(plan))
            if decision == "approve":
                break
            if decision == "cancel":
                self.ui.say("🚫 Action cancelled by user.")
                self.memory.append(f"{user_prompt!r}: plan cancelled")
                return None
            # Edit: re-plan with the requested change
            edited = await self.make_plan(f"{plan.request}\n\nPrevious plan:\n{self.plan_text(plan)}\n\n"
                                          f"Change the plan: {decision}")
            if edited is None:
                return None
            plan = edited
        else:
            return None
        report = await self.run_plan(plan)
        if report["not_done"]:
            self.ui.say("⚠️  Stopped. Done: " + (", ".join(report["done"]) or "nothing") +
                        "\n   Not done: " + "; ".join(report["not_done"]))
        else:
            self.ui.say("✅ Action completed. Result summary:")
            self.ui.say(json.dumps(report["results"], indent=2, default=str)[:4000])
        self.memory.append(f"{user_prompt!r}: " + ("done " + ", ".join(report["done"]) if report["done"] else "nothing done")
                           + (f"; stopped at {report['not_done'][0]}" if report["not_done"] else ""))
        return report

    # Kept for callers that run one known tool call
    async def _execute(self, tool: str, args: Dict[str, Any]) -> Any:
        """Build the tool's input model from *args* and invoke its MCPServer coroutine."""
        command = get_command(tool)
        if command is None:
            raise RuntimeError(f"Unsupported tool: {tool}")
        return await execute(self.mcp, command, build_payload(command, args))

    async def run_interactive(self) -> None:
        """Simple REPL that reads user prompts until they type 'exit'; memory lasts for the session."""
        print("🚀 Groq-Agent ready. Type your GitHub request, or 'exit' to quit.")
        try:
            while True:
                user_input = input("\n> ")
                if user_input.strip().lower() in {"exit", "quit"}:
                    break
                if user_input.strip():
                    await self.handle(user_input)
        finally:
            await self.mcp.close()


def _short(result: Any) -> str:
    data = to_jsonable(result)
    if isinstance(data, dict):
        for key in ("html_url", "status", "path", "name", "title"):
            if isinstance(data.get(key), str):
                return data[key]
        if isinstance(data.get("repo"), dict) and data["repo"].get("html_url"):
            return data["repo"]["html_url"]
        if isinstance(data.get("summary"), dict):
            return ", ".join(f"{k} {v}" for k, v in data["summary"].items())
    if isinstance(data, list):
        return f"{len(data)} items"
    return ""


if __name__ == "__main__":
    # Entry point for `python -m src.agent` or `python src/agent.py`
    from src.console import utf8_output

    utf8_output()
    asyncio.run(GroqAgent().run_interactive())
