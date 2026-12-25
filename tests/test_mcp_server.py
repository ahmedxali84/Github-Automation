import pytest

from src import github_auth
from src.mcp_server import DeleteRepoInput, MCPServer, UpdateRepoInput


@pytest.fixture
async def mcp(github):
    server = MCPServer(token="dummy")
    yield server
    await server.close()


async def test_update_repo_keeps_visibility(github, mcp):
    github.add_repo("proj", {"main.py": ""}).private = True
    repo = await mcp.update_repo(UpdateRepoInput(owner="me", repo="proj", description="New text"))

    assert repo.private is True and repo.description == "New text"
    assert "private" not in github.calls_to("PATCH", "/repos/me/proj")[0][2]


async def test_update_repo_changes_visibility(github, mcp):
    github.add_repo("proj")
    repo = await mcp.update_repo(UpdateRepoInput(owner="me", repo="proj", visibility="private"))
    assert repo.private is True
    repo = await mcp.update_repo(UpdateRepoInput(owner="me", repo="proj", visibility="public"))
    assert repo.private is False


def test_update_input_accepts_legacy_private_and_blank_visibility():
    assert UpdateRepoInput(owner="o", repo="r", private="true").visibility == "private"
    assert UpdateRepoInput(owner="o", repo="r", private=False).visibility == "public"
    assert UpdateRepoInput(owner="o", repo="r", visibility="").visibility is None
    assert UpdateRepoInput(owner="o", repo="r", private="").visibility is None


async def test_delete_repo_passes_confirm(github, mcp):
    github.add_repo("proj")
    with pytest.raises(ValueError):
        await mcp.delete_repo(DeleteRepoInput(owner="me", repo="proj"))
    assert "proj" in github.repos
    await mcp.delete_repo(DeleteRepoInput(owner="me", repo="proj", confirm=True))
    assert "proj" not in github.repos


def test_no_login_is_a_clear_error():
    with pytest.raises(ValueError, match="gh auth login"):
        MCPServer()


def test_login_comes_from_the_github_cli(monkeypatch):
    monkeypatch.setattr(github_auth, "_gh_token", lambda: "from-gh")
    assert github_auth.login() == "from-gh"
    monkeypatch.setenv("GITHUB_TOKEN", "from-ci")
    assert github_auth.login() == "from-ci"


@pytest.mark.parametrize("gh, hint", [(None, "cli.github.com"), ("gh.exe", "Run: gh auth login")])
def test_login_says_what_to_do(monkeypatch, gh, hint):
    monkeypatch.setattr(github_auth.shutil, "which", lambda _: gh)
    monkeypatch.setattr(github_auth.sys, "stdin", None)
    with pytest.raises(RuntimeError, match=hint):
        github_auth.login()


def test_settings_keep_comments_and_order():
    github_auth.ENV_PATH.write_text("# my keys\n# GROQ_API_KEY=old\nGROQ_API_KEY=\nGROQ_MODEL=x\n", encoding="utf-8")
    github_auth.set_env_value("GROQ_API_KEY", "k=1")
    github_auth.set_env_value("GEMINI_API_KEY", "g")
    assert github_auth.ENV_PATH.read_text(encoding="utf-8") == (
        "# my keys\n# GROQ_API_KEY=old\nGROQ_API_KEY=k=1\nGROQ_MODEL=x\nGEMINI_API_KEY=g\n")
    assert github_auth._setting("GROQ_API_KEY") == "k=1"
