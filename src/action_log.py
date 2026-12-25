"""Append-only log of every write: logs/actions.jsonl (time, command, target, result). Never secrets.

Long text (file content, issue bodies, prompts) is not logged, only its length.
"""
import datetime
import json
from typing import Any, Dict, Optional

from pydantic import BaseModel
from src.paths import APP_DIR

LOG_PATH = APP_DIR / "logs" / "actions.jsonl"
# Fields that identify what a command acted on, in display order
TARGET_FIELDS = ("owner", "repo", "name", "number", "branch", "path", "tag", "run_id", "username", "new_owner",
                 "template", "file", "preset", "repos", "all_repos", "match_name", "match_topic", "match_visibility",
                 "match_language")
MAX_ARG_CHARS = 120


def describe_target(payload: BaseModel) -> str:
    """'me/app #12', 'me/app branch dev' or 'all repos (name api-*)'."""
    data = payload.model_dump()
    parts = []
    if data.get("owner") and data.get("repo"):
        parts.append(f"{data['owner']}/{data['repo']}")
    elif data.get("repo"):
        parts.append(str(data["repo"]))
    if data.get("number") is not None:
        parts.append(f"#{data['number']}")
    for key in ("name", "branch", "path", "tag", "run_id", "username", "new_owner", "template", "file", "preset"):
        if data.get(key) not in (None, "", []):
            parts.append(f"{key} {data[key]}")
    if data.get("repos"):
        parts.append("repos " + ",".join(data["repos"]))
    elif data.get("all_repos"):
        parts.append("all repos")
    filters = [f"{k[6:]} {data[k]}" for k in ("match_name", "match_topic", "match_visibility", "match_language")
               if data.get(k)]
    if filters:
        parts.append("(" + ", ".join(filters) + ")")
    return " ".join(parts)


def _short_args(payload: BaseModel) -> Dict[str, Any]:
    from src.commands import field_specs

    specs = {s.name: s for s in field_specs(type(payload))}
    args: Dict[str, Any] = {}
    for key, value in payload.model_dump(mode="json").items():
        spec = specs.get(key)
        if spec is not None and spec.secret:
            continue  # never written, not even masked
        if isinstance(value, str) and (len(value) > MAX_ARG_CHARS or (spec is not None and spec.multiline)):
            args[key] = f"<{len(value)} characters>"
        elif value not in (None, "", [], {}):
            args[key] = value
    return args


def _summary(result: Any) -> str:
    if isinstance(result, BaseModel):
        result = result.model_dump(mode="json")
    if isinstance(result, dict):
        if "summary" in result and isinstance(result["summary"], dict):
            return ", ".join(f"{k} {v}" for k, v in result["summary"].items()) or "no repositories"
        for key in ("status", "html_url", "path", "action"):
            if result.get(key):
                return str(result[key])
        return "ok"
    if isinstance(result, list):
        return f"{len(result)} items"
    return "ok"


def record(command_name: str, payload: BaseModel, result: Any = None, error: Optional[BaseException] = None) -> None:
    """Append one line; logging problems never break the command itself."""
    entry = {
        "time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "command": command_name,
        "target": describe_target(payload),
        "args": _short_args(payload),
        "result": "error" if error is not None else "ok",
        "detail": (str(error) or type(error).__name__)[:500] if error is not None else _summary(result),
    }
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def read_entries(limit: int = 200) -> list:
    if not LOG_PATH.exists():
        return []
    lines = LOG_PATH.read_text(encoding="utf-8").splitlines()[-limit:]
    return [json.loads(line) for line in lines if line.strip()]
