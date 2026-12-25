from unittest.mock import patch

import pytest

from src.agent import GroqAgent, parse_plan
from src.commands import COMMANDS, build_payload, execute, get_command
from src.github_client import RepoInfo
from src.mcp_server import CreateRepoOutput


@pytest.fixture
async def agent(github):
    a = GroqAgent(token="dummy")
    yield a
    await a.mcp.close()


def test_parse_plan_strips_fences_and_prose():
    assert parse_plan('```json\n{"tool": "get_repo", "args": {}}\n```') == {"tool": "get_repo", "args": {}}
    assert parse_plan('Sure! {"tool": "list_repos", "args": {"limit": 5}} Done.')["args"] == {"limit": 5}
    with pytest.raises(RuntimeError):
        parse_plan("no json here")


def test_system_prompt_documents_every_command():
    prompt = GroqAgent.system_prompt()
    for command in COMMANDS:
        assert command.name in prompt
    assert "readme_prompt" in prompt and "visibility" in prompt


async def _execute(agent, tool, args):
    command = get_command(tool)
    return await execute(agent.mcp, command, build_payload(command, args))


async def test_execute_builds_models(github, agent):
    result = await _execute(agent, "create_repo", {"name": "demo", "private": True})
    assert isinstance(result, CreateRepoOutput) and result.repo.private is True

    github.repos["demo"].private = True
    result = await _execute(agent, "update_repo", {"owner": "me", "repo": "demo", "description": "x"})
    assert isinstance(result, RepoInfo) and result.private is True

    # The old tool name still works and maps to generate_readmes
    result = await _execute(agent, "generate_and_push_readmes", {"owner": "me", "repo": "demo"})
    assert result.created_files == []  # create_repo already wrote a README


async def _handle(agent, plan_text, answer):
    with patch("src.llm.chat", lambda *a, **k: plan_text), patch("builtins.input", lambda _: answer):
        await agent.handle("do it")


async def test_delete_runs_only_after_yes(github, agent):
    github.add_repo("old")
    plan = '```json\n{"tool": "delete_repo", "args": {"owner": "me", "repo": "old", "confirm": true}}\n```'
    await _handle(agent, plan, "no")
    assert "old" in github.repos  # the LLM's own confirm=true is ignored
    await _handle(agent, plan, "YES")
    assert "old" not in github.repos


async def test_handle_reports_bad_args(github, agent, capsys):
    await _handle(agent, '{"tool": "list_repos", "args": {"visibility": "secret"}}', "")
    assert "Invalid arguments for list_repos" in capsys.readouterr().out


def test_agent_logs_in_when_no_token(github):
    with patch("src.agent.login", return_value="fresh") as ask:
        agent = GroqAgent()
    ask.assert_called_once()
    assert agent.mcp.token == "fresh"
