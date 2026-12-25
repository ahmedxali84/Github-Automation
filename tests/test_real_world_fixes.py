"""Regression tests for bugs found while testing against real GitHub (docs/TEST_REPORT.md)."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_redirected_output_does_not_crash_on_emoji(tmp_path):
    """Bug 1: on Windows a redirected stdout is cp1252, and printing ❓/❌/✅ raised UnicodeEncodeError."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    env["PYTHONIOENCODING"] = "cp1252"  # what Windows gives a pipe or a log file
    done = subprocess.run([sys.executable, "main.py", "no_such_command"], cwd=ROOT, env=env,
                          capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert "❓ Unknown command: no_such_command" in done.stdout.decode("utf-8")


def test_agent_prompt_fits_groq_free_tier():
    """Bug 3: the agent's system prompt was ~11,000 tokens; Groq's free tier allows 8,000 tokens per minute
    (prompt + max_tokens), so every request failed with HTTP 413 before planning."""
    from src.agent import PLAN_MAX_TOKENS, GroqAgent

    prompt_tokens = len(GroqAgent.system_prompt("Last repository: me/app")) / 3.5  # conservative chars per token
    assert prompt_tokens + PLAN_MAX_TOKENS < 6500  # leaves room for the request and session memory


async def test_agent_reports_llm_errors_instead_of_crashing(github):
    """Bug 3 (part 2): a failed LLM call (rate limit, no key) escaped agent.handle as a raw exception."""
    from unittest.mock import patch

    from src.agent import GroqAgent

    said = []

    class UI:
        def say(self, text):
            said.append(text)

    def fail(*args, **kwargs):
        raise RuntimeError("Error code: 413 - Request too large")

    agent = GroqAgent(token="dummy", ui=UI())
    try:
        with patch("src.llm.chat", fail):
            assert await agent.handle("create a repo") is None
    finally:
        await agent.mcp.close()
    assert said == ["❌ Could not plan the request: Error code: 413 - Request too large"]


def test_log_tails_drop_bom_and_colour_codes():
    """Real Actions logs start with a byte-order mark and contain ANSI colour codes; both stayed in the
    tail shown to the user and sent to the LLM (and the BOM kept the first timestamp)."""
    from src.actions import _tail

    log = "\ufeff2026-12-15T11:26:49.4874991Z ##[group]Run ruff check .\n\x1b[36;1mruff check .\x1b[0m\nFound 1 error."
    assert _tail(log).splitlines() == ["##[group]Run ruff check .", "ruff check .", "Found 1 error."]


def test_frozen_exe_keeps_its_files_next_to_itself(monkeypatch, tmp_path):
    import sys

    from src import paths

    exe = tmp_path / "GitHubAutomation.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert paths.app_dir() == tmp_path
    assert paths.scheduler_command() == f'"{exe}" scheduler'
    monkeypatch.setattr(sys, "frozen", False)
    assert (paths.app_dir() / "src" / "paths.py").exists()
    assert paths.scheduler_command().endswith('main.py" scheduler')


def test_errors_without_a_message_are_named():
    import httpx

    from src.console import describe_error

    assert describe_error(httpx.ReadTimeout("")) == "GitHub did not answer in time (ReadTimeout)"
    assert describe_error(ValueError("bad tag")) == "bad tag"
    assert describe_error(KeyError()) == "KeyError"


async def test_release_asset_upload_gets_a_long_timeout(monkeypatch):
    from src.github_client import UPLOAD_TIMEOUT, GitHubClient

    seen = {}

    async def send(self, method, url, **kwargs):
        seen.update(kwargs)
        import httpx
        return httpx.Response(201, json={"name": "app.exe"})

    monkeypatch.setattr(GitHubClient, "_send", send)
    client = GitHubClient(token="t")
    assert (await client.upload("https://uploads.github.com/x?name=app.exe", b"data", "application/octet-stream"))["name"] == "app.exe"
    await client.close()
    assert seen["timeout"] is UPLOAD_TIMEOUT and UPLOAD_TIMEOUT.read >= 600
