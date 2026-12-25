"""Phase 2 commands – repos, branches, files and collaborators – against the fake GitHub."""
import base64
import datetime
import json
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from src import run
from src.agent import GroqAgent
from src.commands import COMMANDS, GROUPS, build_payload, confirm_message, execute, field_specs, get_command
from src.mcp_server import MCPServer
from tests.fake_github import _sha


@pytest.fixture
async def mcp(github):
    server = MCPServer(token="dummy")
    yield server
    await server.close()


async def call(mcp, command_name, **args):
    """Run a command the way every front end does: registry -> input model -> MCPServer."""
    command = get_command(command_name)
    return await execute(mcp, command, build_payload(command, args))


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
def test_every_command_has_a_group_and_groups_have_commands():
    assert {c.group for c in COMMANDS} == set(GROUPS)


def test_field_specs_pick_widgets():
    specs = {s.name: s for s in field_specs(get_command("upload_file").input_model)}
    assert specs["local_path"].file and specs["local_path"].required
    specs = {s.name: s for s in field_specs(get_command("protect_branch").input_model)}
    assert specs["require_status_checks"].kind == "list" and specs["require_status_checks"].default == []
    assert specs["require_pr_reviews"].kind == "int" and specs["enforce_admins"].kind == "bool"
    specs = {s.name: s for s in field_specs(get_command("create_repo").input_model)}
    assert specs["license_template"].choices_from == "list_licenses"
    assert specs["description"].multiline
    specs = {s.name: s for s in field_specs(get_command("write_file").input_model)}
    assert specs["content"].multiline
    specs = {s.name: s for s in field_specs(get_command("add_collaborator").input_model)}
    assert specs["permission"].choices == ["pull", "triage", "push", "maintain", "admin"]


def test_confirm_message_names_the_target():
    command = get_command("delete_branch")
    payload = build_payload(command, {"owner": "me", "repo": "app", "name": "dev"})
    assert confirm_message(command, payload) == "Delete branch 'dev' of me/app"
    command = get_command("remove_collaborator")
    payload = build_payload(command, {"owner": "me", "repo": "app", "username": "bob"})
    assert "bob" in confirm_message(command, payload) and "me/app" in confirm_message(command, payload)


DESTRUCTIVE_ARGS = {
    "delete_repo": {},
    "archive_repo": {},
    "transfer_repo": {"new_owner": "org"},
    "delete_branch": {"name": "dev"},
    "unprotect_branch": {"branch": "main"},
    "delete_file": {"path": "a.txt"},
    "remove_collaborator": {"username": "bob"},
    "delete_label": {"name": "bug"},
    "merge_pr": {"number": 1},
    "delete_tag": {"tag": "v1"},
    "delete_release": {"tag": "v1"},
    "delete_repo_secret": {"name": "TOKEN"},
    # Bulk commands preview by default; applying (dry_run=false) needs confirm
    "bulk_archive": {"repos": "app", "dry_run": False},
    "cleanup_merged_branches": {"repos": "app", "dry_run": False},
}


def test_destructive_table_is_complete():
    assert set(DESTRUCTIVE_ARGS) == {c.name for c in COMMANDS if c.destructive}


@pytest.mark.parametrize("name", sorted(DESTRUCTIVE_ARGS))
async def test_destructive_commands_refuse_without_confirm(github, mcp, name):
    repo = github.add_repo("app", {"a.txt": "hi"})
    repo.heads["dev"] = {"a.txt": "hi"}
    repo.protection["main"] = {}
    repo.collaborators["bob"] = "push"
    github.calls.clear()
    args = dict(DESTRUCTIVE_ARGS[name])
    if "owner" in get_command(name).input_model.model_fields:
        args.update(owner="me", repo="app")
    with pytest.raises(ValueError, match="confirm"):
        await call(mcp, name, **args)
    assert github.writes() == []  # nothing was changed on GitHub


# ---------------------------------------------------------------------------
# Repos
# ---------------------------------------------------------------------------
async def test_create_repo_adds_gitignore_and_license(github, mcp):
    result = await call(mcp, "create_repo", name="demo", gitignore_template="Python", license_template="MIT")
    files = github.repos["demo"].files
    assert result.readme == "README.md" and result.extra_files == [".gitignore", "LICENSE"]
    assert files[".gitignore"].startswith("__pycache__/")
    assert f"Copyright (c) {datetime.date.today().year} me" in files["LICENSE"]
    # Created empty – the files are ours, not GitHub's auto_init
    assert github.calls_to("POST", "/user/repos")[0][2]["auto_init"] is False


async def test_create_repo_without_readme_still_adds_templates(github, mcp):
    result = await call(mcp, "create_repo", name="demo", readme="false", gitignore="Node")
    assert result.readme is None and set(github.repos["demo"].files) == {".gitignore"}


async def test_create_repo_unknown_template_fails_before_creating(github, mcp):
    with pytest.raises(ValueError, match="Unknown .gitignore template 'Pyton'"):
        await call(mcp, "create_repo", name="demo", gitignore_template="Pyton")
    with pytest.raises(ValueError, match="Unknown license"):
        await call(mcp, "create_repo", name="demo", license_template="nope")
    assert "demo" not in github.repos


async def test_template_lists(github, mcp):
    assert await call(mcp, "list_gitignore_templates") == ["Node", "Python"]
    licenses = await call(mcp, "list_licenses")
    assert [item.key for item in licenses] == ["mit", "apache-2.0"]


async def test_fork_repo(github, mcp):
    github.add_repo("app", {"a.txt": "hi"})
    fork = await call(mcp, "fork_repo", owner="me", repo="app", name="app-copy")
    assert fork.name == "app-copy" and github.repos["app-copy"].files == {"a.txt": "hi"}


async def test_archive_and_unarchive(github, mcp):
    github.add_repo("app", {"a.txt": "hi"})
    assert (await call(mcp, "archive_repo", owner="me", repo="app", confirm=True)).archived is True
    with pytest.raises(Exception, match="archived"):
        await call(mcp, "write_file", owner="me", repo="app", path="a.txt", content="x")
    assert (await call(mcp, "unarchive_repo", owner="me", repo="app")).archived is False


async def test_transfer_repo(github, mcp):
    github.add_repo("app")
    result = await call(mcp, "transfer_repo", owner="me", repo="app", new_owner="acme", yes=True)
    assert result.owner == "acme" and "app" not in github.repos


async def test_topics_replace_and_normalise(github, mcp):
    github.add_repo("app").topics = ["old", "stale"]
    assert await call(mcp, "set_topics", owner="me", repo="app", topics="Python, CLI tools,python") == ["python", "cli-tools"]
    assert github.repos["app"].topics == ["python", "cli-tools"]  # replaced, not merged
    assert await call(mcp, "get_topics", owner="me", repo="app") == ["python", "cli-tools"]
    assert await call(mcp, "set_topics", owner="me", repo="app", topics="") == []
    with pytest.raises(ValidationError, match="invalid topic"):
        build_payload(get_command("set_topics"), {"owner": "me", "repo": "app", "topics": "c++"})


# ---------------------------------------------------------------------------
# Branches
# ---------------------------------------------------------------------------
async def test_create_and_list_branches(github, mcp):
    repo = github.add_repo("app", {"a.txt": "main"})
    created = await call(mcp, "create_branch", owner="me", repo="app", name="dev")
    assert created.name == "dev" and repo.heads["dev"] == {"a.txt": "main"}

    repo.heads["dev"]["b.txt"] = "dev only"
    await call(mcp, "create_branch", owner="me", repo="app", name="feature/x", from_branch="dev")
    assert "b.txt" in repo.heads["feature/x"]

    branches = await call(mcp, "list_branches", owner="me", repo="app")
    assert [b.name for b in branches] == ["dev", "feature/x", "main"]


async def test_delete_branch(github, mcp):
    repo = github.add_repo("app", {"a.txt": "x"})
    repo.heads["dev"] = {}
    result = await call(mcp, "delete_branch", owner="me", repo="app", name="dev", confirm=True)
    assert result["status"] == "deleted" and "dev" not in repo.heads


async def test_delete_refuses_default_branch_even_when_protected(github, mcp):
    repo = github.add_repo("app", {"a.txt": "x"})
    await call(mcp, "protect_branch", owner="me", repo="app", branch="main")
    github.calls.clear()
    with pytest.raises(ValueError, match="default branch"):
        await call(mcp, "delete_branch", owner="me", repo="app", name="main", confirm=True)
    assert "main" in repo.heads and github.calls_to("DELETE") == []


async def test_delete_refuses_protected_branch(github, mcp):
    repo = github.add_repo("app", {"a.txt": "x"})
    repo.heads["release"] = {}
    await call(mcp, "protect_branch", owner="me", repo="app", branch="release")
    with pytest.raises(ValueError, match="protected"):
        await call(mcp, "delete_branch", owner="me", repo="app", name="release", confirm=True)
    assert "release" in repo.heads


async def test_rename_and_set_default_branch(github, mcp):
    repo = github.add_repo("app", {"a.txt": "x"})
    repo.heads["dev"] = {"b.txt": "y"}
    assert (await call(mcp, "rename_branch", owner="me", repo="app", old="dev", new="develop")).name == "develop"
    assert "develop" in repo.heads and "dev" not in repo.heads
    info = await call(mcp, "set_default_branch", owner="me", repo="app", name="develop")
    assert info.default_branch == "develop" and repo.files == {"b.txt": "y"}


async def test_protect_get_and_unprotect_branch(github, mcp):
    github.add_repo("app", {"a.txt": "x"})
    assert (await call(mcp, "get_branch_protection", owner="me", repo="app", branch="main")).protected is False

    rules = await call(mcp, "protect_branch", owner="me", repo="app", branch="main",
                       require_pr_reviews="2", require_status_checks="ci, lint", enforce_admins="true")
    body = github.calls_to("PUT", "/protection")[0][2]
    assert body["required_pull_request_reviews"] == {"required_approving_review_count": 2}
    assert body["required_status_checks"] == {"strict": True, "contexts": ["ci", "lint"]}
    assert body["restrictions"] is None and body["allow_force_pushes"] is False
    assert rules.required_approving_review_count == 2 and rules.required_status_checks == ["ci", "lint"]
    assert rules.enforce_admins is True

    fetched = await call(mcp, "get_branch_protection", owner="me", repo="app", branch="main")
    assert fetched == rules
    assert (await call(mcp, "unprotect_branch", owner="me", repo="app", branch="main", confirm=True)).protected is False
    assert github.repos["app"].protection == {}


async def test_protect_without_reviews_or_checks(github, mcp):
    github.add_repo("app", {"a.txt": "x"})
    rules = await call(mcp, "protect_branch", owner="me", repo="app", branch="main", reviews=0)
    body = github.calls_to("PUT", "/protection")[0][2]
    assert body["required_pull_request_reviews"] is None and body["required_status_checks"] is None
    assert rules.required_approving_review_count is None


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------
async def test_list_files(github, mcp):
    github.add_repo("app", {"README.md": "# app", "src/main.py": "print(1)", "src/lib/util.py": ""})
    root = await call(mcp, "list_files", owner="me", repo="app")
    assert [(f.path, f.type) for f in root] == [("README.md", "file"), ("src", "dir")]
    src = await call(mcp, "list_files", owner="me", repo="app", path="/src/")
    assert [(f.path, f.type) for f in src] == [("src/lib", "dir"), ("src/main.py", "file")]


async def test_read_file(github, mcp):
    repo = github.add_repo("app", {"src/main.py": "print('hé')\n"})
    repo.heads["dev"] = {"src/main.py": "print('dev')\n"}
    result = await call(mcp, "read_file", owner="me", repo="app", path="src/main.py")
    assert result.content == "print('hé')\n" and result.sha == _sha("print('hé')\n")
    assert (await call(mcp, "read_file", owner="me", repo="app", path="src/main.py", branch="dev")).content == "print('dev')\n"


async def test_read_file_clear_errors(github, mcp):
    github.add_repo("app", {"logo.png": b"\x89PNG\r\n\x1a\n\0\0", "big.txt": "x" * 50, "src/a.py": ""})
    with pytest.raises(ValueError, match="binary file"):
        await call(mcp, "read_file", owner="me", repo="app", path="logo.png")
    github.max_content = 10
    with pytest.raises(ValueError, match="too large"):
        await call(mcp, "read_file", owner="me", repo="app", path="big.txt")
    with pytest.raises(ValueError, match="directory"):
        await call(mcp, "read_file", owner="me", repo="app", path="src")


async def test_write_file_creates_then_updates_with_the_right_sha(github, mcp):
    github.add_repo("app", {"a.txt": "old"})
    created = await call(mcp, "write_file", owner="me", repo="app", path="notes/new.md", content="# New\n")
    assert created.action == "created" and github.repos["app"].files["notes/new.md"] == "# New\n"
    put = github.calls_to("PUT", "/contents/notes/new.md")[0][2]
    assert "sha" not in put and put["message"] == "Create notes/new.md"

    updated = await call(mcp, "write_file", owner="me", repo="app", path="a.txt", content="new", message="Tweak")
    put = github.calls_to("PUT", "/contents/a.txt")[0][2]
    assert updated.action == "updated" and put["sha"] == _sha("old") and put["message"] == "Tweak"
    assert base64.b64decode(put["content"]).decode() == "new"
    assert github.repos["app"].files["a.txt"] == "new"

    # Default message for an update
    await call(mcp, "write_file", owner="me", repo="app", path="a.txt", content="newer")
    assert github.calls_to("PUT", "/contents/a.txt")[1][2]["message"] == "Update a.txt"


async def test_write_file_to_branch(github, mcp):
    repo = github.add_repo("app", {"a.txt": "main"})
    repo.heads["dev"] = {"a.txt": "dev"}
    await call(mcp, "write_file", owner="me", repo="app", path="a.txt", content="changed", branch="dev")
    assert repo.heads["dev"]["a.txt"] == "changed" and repo.files["a.txt"] == "main"
    assert github.calls_to("PUT", "/contents/a.txt")[0][2]["sha"] == _sha("dev")


async def test_delete_file(github, mcp):
    github.add_repo("app", {"a.txt": "bye", "b.txt": "stay"})
    result = await call(mcp, "delete_file", owner="me", repo="app", path="a.txt", confirm=True)
    body = github.calls_to("DELETE", "/contents/a.txt")[0][2]
    assert result.action == "deleted" and body == {"message": "Delete a.txt", "sha": _sha("bye")}
    assert github.repos["app"].files == {"b.txt": "stay"}
    with pytest.raises(ValueError, match="not found"):
        await call(mcp, "delete_file", owner="me", repo="app", path="a.txt", confirm=True)


async def test_upload_file(github, mcp, tmp_path):
    github.add_repo("app", {"a.txt": "x"})
    (tmp_path / "notes.txt").write_bytes(b"hello\n")  # uploaded byte for byte
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\0\xff")

    result = await call(mcp, "upload_file", owner="me", repo="app", local_path=str(tmp_path / "notes.txt"))
    assert result.path == "notes.txt" and github.repos["app"].files["notes.txt"] == "hello\n"
    assert github.calls_to("PUT", "/contents/notes.txt")[0][2]["message"] == "Upload notes.txt"

    await call(mcp, "upload_file", owner="me", repo="app", file=str(tmp_path / "logo.png"), to="assets\\logo.png")
    assert github.repos["app"].files["assets/logo.png"] == b"\x89PNG\0\xff"

    with pytest.raises(ValueError, match="Local file not found"):
        await call(mcp, "upload_file", owner="me", repo="app", local_path=str(tmp_path / "missing.txt"))


# ---------------------------------------------------------------------------
# Collaborators
# ---------------------------------------------------------------------------
async def test_collaborator_flow(github, mcp):
    repo = github.add_repo("app")
    invited = await call(mcp, "add_collaborator", owner="me", repo="app", username="bob", permission="maintain")
    assert invited["status"] == "invited"
    assert github.calls_to("PUT", "/collaborators/bob")[0][2] == {"permission": "maintain"}

    pending = await call(mcp, "list_invitations", owner="me", repo="app")
    assert [(i.invitee, i.permission) for i in pending] == [("bob", "maintain")]
    await call(mcp, "cancel_invitation", owner="me", repo="app", username="BOB")
    assert repo.invitations == {}

    invited = await call(mcp, "add_collaborator", owner="me", repo="app", user="carol")
    await call(mcp, "cancel_invitation", owner="me", repo="app", id=str(invited["invitation_id"]))
    assert repo.invitations == {}

    repo.collaborators["dave"] = "push"
    assert (await call(mcp, "add_collaborator", owner="me", repo="app", username="dave", permission="admin"))["status"] == "updated"
    collaborators = await call(mcp, "list_collaborators", owner="me", repo="app")
    assert ("dave", "admin") in [(c.login, c.permission) for c in collaborators]

    await call(mcp, "remove_collaborator", owner="me", repo="app", username="dave", confirm=True)
    assert "dave" not in repo.collaborators


async def test_cancel_invitation_needs_a_target(github, mcp):
    github.add_repo("app")
    with pytest.raises(ValidationError, match="invitation_id or username"):
        build_payload(get_command("cancel_invitation"), {"owner": "me", "repo": "app"})
    with pytest.raises(ValueError, match="No pending invitation"):
        await call(mcp, "cancel_invitation", owner="me", repo="app", username="ghost")


async def test_add_collaborator_rejects_unknown_permission():
    with pytest.raises(ValidationError):
        build_payload(get_command("add_collaborator"), {"owner": "me", "repo": "app", "username": "b", "permission": "owner"})


# ---------------------------------------------------------------------------
# Front ends
# ---------------------------------------------------------------------------
def test_help_lists_every_command_with_arguments(capsys):
    run.print_help()
    out = capsys.readouterr().out
    for command in COMMANDS:
        assert command.name in out
    assert "delete_branch <owner> <repo> <name> [confirm=]  [destructive]" in out
    assert "\nBranches\n" in out and "\nCollaborators\n" in out

    run.print_help("protect_branch")
    out = capsys.readouterr().out
    assert "require_status_checks" in out and "comma-separated list" in out


async def test_main_help_word(capsys):
    await run.main_async(["help"])
    assert "write_file <owner> <repo> <path> <content>" in capsys.readouterr().out
    await run.main_async(["help", "upload_file"])
    assert "local_path" in capsys.readouterr().out


async def test_run_py_new_commands(github, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    github.add_repo("app", {"a.txt": "x"})
    await run.main_async(["set_topics", "me", "app", "topics=cli,python"])
    await run.main_async(["write_file", "me", "app", "docs/x.md", "content=Hello", "b=main"])
    await run.main_async(["read_file", "me", "app", "docs/x.md"])
    out = capsys.readouterr().out
    assert github.repos["app"].topics == ["cli", "python"]
    assert json.loads(out[out.rindex('{\n  "path"'):])["content"] == "Hello"


async def test_run_py_destructive_needs_yes(github, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    github.add_repo("app", {"a.txt": "x"}).heads["dev"] = {}
    prompts = []
    monkeypatch.setattr("builtins.input", lambda text: prompts.append(text) or "no")
    await run.main_async(["delete_branch", "me", "app", "dev"])
    assert "dev" in github.repos["app"].heads
    assert "Delete branch 'dev' of me/app" in prompts[0]
    monkeypatch.setattr("builtins.input", lambda _: "YES")
    await run.main_async(["delete_branch", "me", "app", "dev"])
    assert "dev" not in github.repos["app"].heads


def test_agent_prompt_lists_new_tools():
    prompt = GroqAgent.system_prompt()
    for name in ("protect_branch", "write_file", "add_collaborator", "set_topics"):
        assert name in prompt
    assert "- delete_file(owner, repo, path, message?, branch?) [destructive]: Delete a file in a new commit" in prompt


async def test_agent_destructive_needs_yes(github, capsys):
    github.add_repo("app", {"a.txt": "x"})
    agent = GroqAgent(token="dummy")
    plan = '{"tool": "delete_file", "args": {"owner": "me", "repo": "app", "path": "a.txt", "confirm": true}}'
    try:
        with patch("src.llm.chat", lambda *a, **k: plan), patch("builtins.input", lambda _: "no"):
            await agent.handle("delete a.txt")
        assert "a.txt" in github.repos["app"].files
        assert "Delete file 'a.txt' from me/app" in capsys.readouterr().out
        with patch("src.llm.chat", lambda *a, **k: plan), patch("builtins.input", lambda _: "YES"):
            await agent.handle("delete a.txt")
        assert "a.txt" not in github.repos["app"].files
    finally:
        await agent.mcp.close()
