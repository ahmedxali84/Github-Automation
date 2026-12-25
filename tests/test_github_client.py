import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.github_client import GitHubAPIError, GitHubClient, RepoInfo

@pytest.fixture
def mock_client():
    async def mock_request(method, url, **kwargs):
        # Simplified mock responses based on URL
        if method == "POST" and url == "/user/repos":
            return {"name": kwargs["json"]["name"], "owner": {"login": "testuser"}, "description": kwargs["json"]["description"], "private": kwargs["json"]["private"], "default_branch": "main"}
        if method == "GET" and url.startswith("/repos/"):
            parts = url.split('/')
            owner, repo = parts[2], parts[3]
            return {"name": repo, "owner": {"login": owner}, "description": "A repo", "private": False, "default_branch": "main"}
        if method == "GET" and url == "/user/repos":
            return []
        if method == "PATCH":
            return {"name": kwargs["json"].get("name", "repo"), "owner": {"login": "testuser"}, "description": kwargs["json"].get("description", ""), "private": kwargs["json"].get("private", False), "default_branch": "main"}
        if method == "DELETE":
            return {}
        raise RuntimeError("Unexpected request")
    # Return the coroutine function itself (no extra call)
    return mock_request

@pytest.mark.asyncio
async def test_create_repo(mock_client):
    with patch.object(GitHubClient, "__init__", lambda self, token=None: None):
        client = GitHubClient()
        client.request = AsyncMock(side_effect=mock_client)
        repo = await client.create_repo(name="myrepo", description="test", private=True)
        assert isinstance(repo, RepoInfo)
        assert repo.name == "myrepo"
        assert repo.private is True

@pytest.mark.asyncio
async def test_get_repo(mock_client):
    with patch.object(GitHubClient, "__init__", lambda self, token=None: None):
        client = GitHubClient()
        client.request = AsyncMock(side_effect=mock_client)
        repo = await client.get_repo(owner="alice", repo="proj")
        assert repo.owner == "alice"
        assert repo.name == "proj"

@pytest.mark.asyncio
async def test_update_repo(mock_client):
    with patch.object(GitHubClient, "__init__", lambda self, token=None: None):
        client = GitHubClient()
        client.request = AsyncMock(side_effect=mock_client)
        repo = await client.update_repo(owner="bob", repo="old", description="new desc")
        assert repo.description == "new desc"

@pytest.mark.asyncio
async def test_delete_repo_requires_confirm(mock_client):
    with patch.object(GitHubClient, "__init__", lambda self, token=None: None):
        client = GitHubClient()
        client.request = AsyncMock(side_effect=mock_client)
        with pytest.raises(ValueError):
            await client.delete_repo(owner="bob", repo="old", confirm=False)
        # Confirmed deletion should not raise
        await client.delete_repo(owner="bob", repo="old", confirm=True)


# ---------------------------------------------------------------------------
# Transport-level behaviour: errors, retries, rate limits, pagination
# ---------------------------------------------------------------------------
def make_client(handler):
    client = GitHubClient(token="t", transport=httpx.MockTransport(handler))
    client.sleeps = []

    async def fake_sleep(seconds):
        client.sleeps.append(seconds)

    client._sleep = fake_sleep
    return client


def repo_json(i):
    return {"name": f"r{i}", "owner": {"login": "me"}}


async def test_error_carries_status_code():
    client = make_client(lambda request: httpx.Response(404, json={"message": "Not Found"}))
    with pytest.raises(GitHubAPIError) as info:
        await client.request("GET", "/repos/me/nope")
    assert info.value.status_code == 404 and isinstance(info.value, RuntimeError)
    await client.close()


async def test_list_repos_follows_link_header():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        page = int(request.url.params.get("page", "1"))
        headers = {}
        if page < 3:
            headers["Link"] = f'<https://api.github.com/user/repos?per_page=2&page={page + 1}>; rel="next", <https://api.github.com/user/repos?per_page=2&page=3>; rel="last"'
        return httpx.Response(200, json=[repo_json(page * 10 + 1), repo_json(page * 10 + 2)], headers=headers)

    client = make_client(handler)
    repos = await client.list_repos(limit=100)
    assert [r.name for r in repos] == ["r11", "r12", "r21", "r22", "r31", "r32"]
    assert len(seen) == 3
    # limit stops early
    seen.clear()
    assert len(await client.list_repos(limit=3)) == 3 and len(seen) == 2
    await client.close()


async def test_waits_for_rate_limit_reset_then_retries():
    responses = [
        httpx.Response(403, json={"message": "API rate limit exceeded"},
                       headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 5)}),
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(200, json={"ok": True}),
    ]
    client = make_client(lambda request: responses.pop(0))
    assert await client.request("POST", "/user/repos", json={}) == {"ok": True}
    assert 4 <= client.sleeps[0] <= 7 and client.sleeps[1] == 2
    await client.close()


async def test_long_rate_limit_fails_fast():
    reset = str(int(time.time()) + 3600)
    client = make_client(lambda request: httpx.Response(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset}))
    with pytest.raises(GitHubAPIError, match="rate limit"):
        await client.request("GET", "/user")
    assert client.sleeps == []
    await client.close()


async def test_plain_403_is_not_retried():
    client = make_client(lambda request: httpx.Response(403, json={"message": "Must have admin rights"}))
    with pytest.raises(GitHubAPIError) as info:
        await client.request("DELETE", "/repos/me/x")
    assert info.value.status_code == 403 and client.sleeps == []
    await client.close()


async def test_retries_5xx_for_safe_methods_only():
    responses = [httpx.Response(502), httpx.Response(503), httpx.Response(200, json={"name": "x", "owner": "me"})]
    client = make_client(lambda request: responses.pop(0))
    assert (await client.get_repo("me", "x")).name == "x"
    assert client.sleeps == [1, 2]

    # A POST may already have been applied, so it is not repeated
    client2 = make_client(lambda request: httpx.Response(502))
    with pytest.raises(GitHubAPIError):
        await client2.request("POST", "/user/repos", json={})
    assert client2.sleeps == []
    await client.close()
    await client2.close()


async def test_renamed_repository_is_followed_with_method_and_body():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.content, request.headers.get("Authorization")))
        if "/repos/me/old" in request.url.path:
            status = 301 if request.method == "GET" else 307
            url = str(request.url).replace("/repos/me/old", "/repositories/7")
            return httpx.Response(status, headers={"Location": url}, json={"message": "Moved", "url": url})
        return httpx.Response(200, json=[{"path": "LICENSE"}] if request.method == "GET" else {"commit": {}})

    client = GitHubClient(token="t", transport=httpx.MockTransport(handler))
    assert [f.path for f in await client.list_files("me", "old")] == ["LICENSE"]
    await client.delete_file("me", "old", "LICENSE", "abc", "Delete LICENSE")
    assert seen[-1][:2] == ("DELETE", "/repositories/7/contents/LICENSE")
    assert b"abc" in seen[-1][2] and seen[-1][3]
    await client.close()
