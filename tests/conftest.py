import pytest

from src import readme_generator
from src.github_client import GitHubClient
from tests.fake_github import FakeGitHub


@pytest.fixture
def github(monkeypatch):
    """Route every GitHubClient.request to an in-memory fake GitHub."""
    fake = FakeGitHub()

    async def request(self, method, url, **kwargs):
        return await fake.request(method, url, **kwargs)

    # The fake returns whole lists; real Link-header paging is tested in test_github_client
    async def paginate(self, url, params=None, limit=None, keep=None):
        items = await fake.request("GET", url, params=params)
        if isinstance(items, dict):  # wrapped lists, e.g. {"total_count": 2, "workflows": [...]}
            items = next((v for v in items.values() if isinstance(v, list)), [])
        items = [i for i in items if keep is None or keep(i)]
        return items if limit is None else items[:limit]

    async def get_scopes(self):
        self.scopes = None if fake.scopes is None else set(fake.scopes)
        return self.scopes

    async def download(self, url):
        return await fake.download(url)

    async def upload(self, url, data, content_type):
        return await fake.upload(url, data, content_type)

    monkeypatch.setattr(GitHubClient, "request", request)
    monkeypatch.setattr(GitHubClient, "paginate", paginate)
    monkeypatch.setattr(GitHubClient, "get_scopes", get_scopes)
    monkeypatch.setattr(GitHubClient, "download", download)
    monkeypatch.setattr(GitHubClient, "upload", upload)
    monkeypatch.setattr(readme_generator, "PUT_RETRY_DELAY", 0)
    return fake


@pytest.fixture(autouse=True)
def _no_real_settings(monkeypatch, tmp_path):
    """Tests never read the developer's real .env or environment keys, or write local data files."""
    from src import action_log, bulk, github_auth, scheduler

    monkeypatch.setattr(github_auth, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(github_auth, "_gh_token", lambda: None)  # nor the real GitHub login
    # Jobs, reports and scheduler logs go to the test's temp folder, never the project
    monkeypatch.setattr(scheduler, "JOBS_PATH", tmp_path / "jobs.json")
    monkeypatch.setattr(scheduler, "SCHEDULER_LOG", tmp_path / "logs" / "scheduler.log")
    monkeypatch.setattr(bulk, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(action_log, "LOG_PATH", tmp_path / "logs" / "actions.jsonl")
    for name in ("GITHUB_TOKEN", "GROQ_API_KEY", "GROQ_MODEL",
                 "GEMINI_API_KEY", "GEMINI_MODEL", "AI_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
