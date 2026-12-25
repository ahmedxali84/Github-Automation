import inspect
import json
from typing import Optional

import pytest
from pydantic import BaseModel, Field

from src import cli, commands, run
from src.commands import COMMANDS, Command, build_payload, describe_commands, get_command
from src.mcp_server import MCPServer


def test_every_command_maps_to_an_mcp_coroutine():
    names = [c.name for c in COMMANDS]
    assert len(names) == len(set(names))
    for command in COMMANDS:
        assert inspect.iscoroutinefunction(getattr(MCPServer, command.method)), command.name
        assert issubclass(command.input_model, BaseModel)
        for target in command.aliases.values():
            assert target in command.input_model.model_fields, (command.name, target)


def test_destructive_commands():
    assert {c.name for c in COMMANDS if c.destructive} == {
        "delete_repo", "archive_repo", "transfer_repo", "delete_branch", "unprotect_branch",
        "delete_file", "remove_collaborator", "delete_label", "merge_pr",
        "delete_tag", "delete_release", "delete_repo_secret", "bulk_archive", "cleanup_merged_branches",
    }
    for command in COMMANDS:
        if command.destructive:
            # Every destructive command has a confirm field and says exactly what it will do
            assert "confirm" in command.input_model.model_fields, command.name
            assert command.confirm and command.aliases.get("yes") == "confirm", command.name


def test_build_payload_resolves_aliases():
    payload = build_payload(get_command("generate_readmes"), {"owner": "o", "repo": "r", "prompt": "p", "folders": "false", "pr": "true"})
    assert payload.user_prompt == "p" and payload.folder_readmes is False and payload.create_pr is True
    payload = build_payload(get_command("create_repo"), {"name": "n", "readme": "false"})
    assert payload.auto_init is False
    with pytest.raises(ValueError, match="Unknown argument"):
        build_payload(get_command("get_repo"), {"owner": "o", "repo": "r", "colour": "red"})


def test_new_command_shows_up_everywhere(monkeypatch):
    class PingInput(BaseModel):
        target: str = Field(description="What to ping")
        loud: bool = Field(False, description="Shout")
        times: Optional[int] = Field(None, description="How often")

    monkeypatch.setattr(commands, "COMMANDS", COMMANDS + [Command("ping", PingInput, "ping", "Ping something")])
    monkeypatch.setattr(cli, "COMMANDS", commands.COMMANDS)

    assert "- ping: Ping something" in describe_commands() and "target (string, required)" in describe_commands()
    args = cli.build_parser().parse_args(["ping", "x", "--loud", "--times", "3"])
    assert (args.target, args.loud, args.times) == ("x", True, 3)
    assert commands.get_command("ping").input_model is PingInput


# ---------------------------------------------------------------------------
# Front ends end-to-end against the fake GitHub
# ---------------------------------------------------------------------------
async def test_run_py_key_value_args(github, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    await run.main_async(["create_repo", "demo", "description=Hi", "readme=false"])
    out = json.loads(capsys.readouterr().out)
    assert out["repo"]["name"] == "demo" and out["readme"] is None
    assert github.repos["demo"].files == {}

    await run.main_async(["generate_readmes", "me", "demo", "prompt=", "folders=false"])
    assert "README.md" in github.repos["demo"].files


async def test_run_py_delete_asks_for_yes(github, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    github.add_repo("old")
    monkeypatch.setattr("builtins.input", lambda _: "nope")
    await run.main_async(["delete_repo", "me", "old"])
    assert "old" in github.repos
    await run.main_async(["delete_repo", "me", "old", "confirm=true"])
    assert "old" not in github.repos


async def test_cli_flags(github, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    with pytest.MonkeyPatch.context() as m:
        m.setattr("src.llm.chat", lambda *a, **k: "# AI")
        await cli.main_async(["create_repo", "demo", "--readme-prompt", "Be brief"])
    assert github.repos["demo"].files["README.md"] == "# AI\n"

    await cli.main_async(["create_repo", "bare", "--no-readme", "-p"])
    assert github.repos["bare"].files == {} and github.repos["bare"].private

    await cli.main_async(["update_repo", "me", "bare", "--visibility", "public"])
    assert github.repos["bare"].private is False
    capsys.readouterr()
