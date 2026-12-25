"""Building blocks shared by every command module: list/JSON fields, confirm fields, base inputs."""
import json
from typing import Annotated, Any, Dict, List
from urllib.parse import quote

from pydantic import BaseModel, BeforeValidator, Field

from src.github_client import GitHubClient, MissingScopeError, missing_scopes


def _split_list(value: Any) -> Any:
    # "a, b,c" (CLI, prompt, LLM) -> ["a", "b", "c"]
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


def _parse_json(value: Any) -> Any:
    # JSON fields arrive as text from the CLI and prompt; empty text means "not given"
    if isinstance(value, str):
        return json.loads(value) if value.strip() else None
    return value


# A list of strings that also accepts one comma-separated string
StrList = Annotated[List[str], BeforeValidator(_split_list)]
# A JSON object / array that also accepts its text form
JsonDict = Annotated[Dict[str, Any], BeforeValidator(_parse_json)]
JsonList = Annotated[List[Dict[str, Any]], BeforeValidator(_parse_json)]


def _confirm(what: str):
    return Field(False, title="Confirm", description=f"Must be true – {what}")


def _branch_field(what: str = "Branch to use"):
    return Field(None, title="Branch (optional)", description=f"{what}; empty = the default branch")


def _require_confirm(payload: BaseModel, action: str) -> None:
    if not getattr(payload, "confirm", False):
        raise ValueError(f"{action} requires explicit confirm=True")


def _text(title: str, description: str, default: Any = None, **extra: Any):
    """A multiline text field (issue bodies, comments, release notes)."""
    return Field(default, title=title, description=description, json_schema_extra={"multiline": True, **extra})


def qname(value: str) -> str:
    """URL-encode one path segment (label names contain spaces and colons)."""
    return quote(value, safe="")


class NoInput(BaseModel):
    pass


class RepoIdentifier(BaseModel):
    owner: str = Field(title="Owner", description="Owner username or organisation")
    repo: str = Field(title="Repo", description="Repository name")


class NumberInput(RepoIdentifier):
    number: int = Field(ge=1, title="Number", description="Issue or pull request number")


class ServerBase:
    """What every command mixin can rely on: the shared GitHub client."""

    client: GitHubClient

    async def _default_branch(self, owner: str, repo: str) -> str:
        return (await self.client.get_repo(owner, repo)).default_branch

    async def _ensure_scopes(self, *needed: str) -> None:
        """Fail early with a "log in again" message when the token lacks a scope."""
        missing = missing_scopes(await self.client.get_scopes(), list(needed))
        if missing:
            raise MissingScopeError(missing)

    async def _login(self) -> str:
        """The logged-in user's login (cached for the server's lifetime)."""
        if not getattr(self, "_login_cache", None):
            self._login_cache = (await self.client.request("GET", "/user"))["login"]
        return self._login_cache

    @staticmethod
    def _ai_json(system: str, user: str, max_tokens: int = 2000) -> Any:
        """Ask the LLM for a JSON answer and parse it (runs in a worker thread)."""
        from src import llm

        return llm.parse_json(llm.chat(system, user, max_tokens, 0.2))


def drop_none(data: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in data.items() if v is not None}
