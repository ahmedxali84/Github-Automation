"""Phase 6 – the action log (logs/actions.jsonl) and dry runs."""
import json
from unittest.mock import patch

import pytest

from src import action_log, cli, run
from src.commands import COMMANDS, build_payload, execute, get_command
from src.mcp_server import MCPServer


@pytest.fixture
async def mcp(github):
    server = MCPServer(token="dummy")
    yield server
    await server.close()


async def call(mcp, command_name, as_dry_run=False, **args):
    command = get_command(command_name)
    return await execute(mcp, command, build_payload(command, args), dry_run=as_dry_run)


def entries():
    return action_log.read_entries()


def test_read_only_commands_are_marked():
    reads = {c.name for c in COMMANDS if not c.writes}
    assert {"list_repos", "get_pr", "read_file", "draft_issue", "review_pr", "explain_failure", "repo_report",
            "suggest_next_version", "get_run_logs"} <= reads
    assert {"create_repo", "delete_repo", "merge_pr", "set_repo_secret", "bulk_archive", "schedule_job",
            "logout"} <= {c.name for c in COMMANDS if c.writes}


async def test_writes_are_logged_reads_are_not(github, mcp):
    github.add_repo("app", {"a.py": "x"})
    await call(mcp, "list_repos")
    await call(mcp, "read_file", owner="me", repo="app", path="a.py")
    await call(mcp, "create_issue", owner="me", repo="app", title="Bug", body="long text " * 50)
    with pytest.raises(Exception):
        await call(mcp, "create_branch", owner="me", repo="nope", name="dev")
    log = entries()
    assert [e["command"] for e in log] == ["create_issue", "create_branch"]
    issue, failed = log
    assert issue["target"] == "me/app" and issue["result"] == "ok" and issue["detail"].endswith("/issues/1")
    assert issue["args"]["body"] == "<500 characters>" and issue["time"].endswith("Z")
    assert failed["result"] == "error" and "404" in failed["detail"] and failed["target"] == "me/nope name dev"


async def test_bulk_preview_is_not_logged_but_apply_is(github, mcp):
    github.add_repo("a", {"x": "1"})
    await call(mcp, "bulk_apply_labels", all_repos=True)
    assert entries() == []
    await call(mcp, "bulk_apply_labels", all_repos=True, dry_run=False, confirm=True)
    assert entries()[0]["command"] == "bulk_apply_labels" and entries()[0]["detail"] == "changed 1"
    assert entries()[0]["target"] == "preset standard all repos"


async def test_secrets_never_reach_the_action_log(github, mcp):
    github.add_repo("app", {"a.py": "x"})
    await call(mcp, "set_repo_secret", owner="me", repo="app", name="API_KEY", value="very-secret-value")
    text = action_log.LOG_PATH.read_text(encoding="utf-8")
    assert "very-secret-value" not in text and "value" not in entries()[0]["args"]
    assert entries()[0]["target"] == "me/app name API_KEY"


async def test_list_actions_newest_first(github, mcp):
    github.add_repo("app", {"a.py": "x"})
    await call(mcp, "create_label", owner="me", repo="app", name="one")
    await call(mcp, "create_label", owner="me", repo="app", name="two")
    actions = await call(mcp, "list_actions", limit=5)
    assert [a["target"] for a in actions] == ["me/app name two", "me/app name one"]


# ---------------------------------------------------------------------------
# Dry runs
# ---------------------------------------------------------------------------
async def test_dry_run_changes_nothing(github, mcp):
    app = github.add_repo("app", {"a.py": "x"})
    github.calls.clear()
    preview = await call(mcp, "write_file", as_dry_run=True, owner="me", repo="app", path="a.py", content="new")
    assert preview["would"] == "Update a.py in me/app" and preview["dry_run"]
    preview = await call(mcp, "write_file", as_dry_run=True, owner="me", repo="app", path="b.py", content="new")
    assert preview["would"] == "Create b.py in me/app"
    preview = await call(mcp, "delete_repo", as_dry_run=True, owner="me", repo="app")
    assert preview["would"] == "Delete the repository me/app permanently" and "Destructive" in preview["note"]
    # Reads still run normally in a dry run
    assert [r.name for r in await call(mcp, "list_repos", as_dry_run=True)] == ["app"]
    assert github.writes() == [] and app.files == {"a.py": "x"} and entries() == []


async def test_cli_dry_run_flag(github, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    github.add_repo("app", {"a.py": "x"})
    github.add_repo("b", {"x": "1"})
    with patch("builtins.input", lambda _: pytest.fail("a dry run never asks")):
        await run.main_async(["delete_repo", "me", "app", "--dry-run"])
        await run.main_async(["bulk_archive", "all_repos=true", "--dry-run"])
        await cli.main_async(["delete_branch", "me", "app", "main", "--dry-run"])
    out = capsys.readouterr().out
    assert "Delete the repository me/app permanently" in out and "Dry run" in out
    assert '"status": "would change"' in out and "Delete branch 'main' of me/app" in out
    assert "app" in github.repos and not github.repos["b"].archived and github.writes() == []


def test_help_mentions_dry_run(capsys):
    run.print_help()
    assert "--dry-run" in capsys.readouterr().out


async def test_scheduled_jobs_are_logged(github, monkeypatch):
    from src import scheduler
    from src.scheduler import Job

    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    github.add_repo("app", {"a.py": "x"})
    scheduler.save_jobs([Job(name="labels", command="apply_label_set", args={"owner": "me", "repo": "app"},
                             schedule="every 1 hours", created_at="2025-01-01T00:00:00")])
    await scheduler.run_jobs(["labels"])
    assert [e["command"] for e in entries()] == ["apply_label_set"]
    assert json.loads(json.dumps(entries()[0]))["result"] == "ok"
