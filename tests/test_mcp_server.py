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


async def test_token_from_env_file(github):
    github_auth.ENV_PATH.write_text("GITHUB_TOKEN=from-dotenv\n", encoding="utf-8")
    server = MCPServer()
    assert server.token == "from-dotenv"
    await server.close()


def test_no_token_is_a_clear_error():
    with pytest.raises(ValueError, match="GITHUB_TOKEN"):
        MCPServer()


def test_client_id_comes_from_env_file():
    with pytest.raises(RuntimeError, match="GITHUB_CLIENT_ID"):
        github_auth.get_client_id()
    github_auth.ENV_PATH.write_text("GITHUB_CLIENT_ID=Iv1.abc\n", encoding="utf-8")
    assert github_auth.get_client_id() == "Iv1.abc"


def test_save_env_keeps_comments():
    github_auth.ENV_PATH.write_text("# login fills this\nGITHUB_TOKEN=\nGROQ_MODEL=x\n", encoding="utf-8")
    github_auth.store_token("tok")
    github_auth.set_env_value("GROQ_API_KEY", "k")
    assert github_auth.ENV_PATH.read_text(encoding="utf-8") == (
        "# login fills this\nGITHUB_TOKEN=tok\nGROQ_MODEL=x\nGROQ_API_KEY=k\n"
    )
    github_auth.clear_token()
    assert "GITHUB_TOKEN" not in github_auth.ENV_PATH.read_text(encoding="utf-8")
