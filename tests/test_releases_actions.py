"""Phase 4 – tags, releases, Actions, secrets, workflow templates and OAuth scopes."""
import json
from unittest.mock import patch

import httpx
import pytest

from src import github_auth, run
from src.actions import WORKFLOW_TEMPLATES, StepInfo, JobInfo, failing_step_logs, workflow_template
from src.commands import build_payload, execute, get_command, safe_dump
from src.github_client import GitHubClient, MissingScopeError
from src.mcp_server import MCPServer
from src.releases import classify, suggest_version


@pytest.fixture
async def mcp(github):
    server = MCPServer(token="dummy")
    yield server
    await server.close()


@pytest.fixture
def app(github):
    return github.add_repo("app", {"app.py": "print('hi')\n"})


async def call(mcp, command_name, **args):
    command = get_command(command_name)
    return await execute(mcp, command, build_payload(command, args))


def llm_returns(answer):
    prompts = []

    def chat(system, user, *a, **k):
        prompts.append(user)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)

    return patch("src.llm.chat", chat), prompts


# ---------------------------------------------------------------------------
# OAuth scopes and the HTTP client
# ---------------------------------------------------------------------------
async def test_client_tracks_scopes_and_rate_limit():
    def handler(request):
        return httpx.Response(200, json={"login": "me"}, headers={
            "X-OAuth-Scopes": "repo, delete_repo", "X-RateLimit-Remaining": "4321", "X-RateLimit-Limit": "5000"})

    client = GitHubClient(token="t", transport=httpx.MockTransport(handler))
    scopes = await client.get_scopes()
    assert {"repo", "delete_repo", "public_repo"} <= scopes and "workflow" not in scopes
    assert (client.rate_remaining, client.rate_limit) == (4321, 5000)
    await client.close()


async def test_client_explains_missing_scope():
    def handler(request):
        return httpx.Response(404, json={"message": "Not Found"},
                              headers={"X-OAuth-Scopes": "repo", "X-Accepted-OAuth-Scopes": "workflow"})

    client = GitHubClient(token="t", transport=httpx.MockTransport(handler))
    with pytest.raises(MissingScopeError, match="'workflow' permission.*[Ll]og out"):
        await client.request("PUT", "/repos/me/app/contents/.github/workflows/ci.yml", json={})
    await client.close()


async def test_client_download_follows_redirect_and_upload_sets_type():
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url), request.headers.get("Content-Type")))
        if request.url.host == "api.github.com" and request.method == "GET":
            return httpx.Response(302, headers={"Location": "https://storage.example/logs.zip"})
        if request.url.host == "storage.example":
            return httpx.Response(200, content=b"PK-zip")
        return httpx.Response(201, json={"id": 1, "name": "a.zip"})

    client = GitHubClient(token="t", transport=httpx.MockTransport(handler))
    assert await client.download("/repos/me/app/actions/runs/1/logs") == b"PK-zip"
    assert await client.upload("https://uploads.github.com/x?name=a.zip", b"data", "application/zip") == {"id": 1, "name": "a.zip"}
    assert seen[-1] == ("POST", "https://uploads.github.com/x?name=a.zip", "application/zip")
    await client.close()


def test_device_flow_requests_workflow_scope(monkeypatch):
    sent = {}

    def fake_post(url, data=None, **kwargs):
        sent.update(data)
        return httpx.Response(200, json={"device_code": "d", "user_code": "U", "verification_uri": "v",
                                         "expires_in": 900, "interval": 5}, request=httpx.Request("POST", url))

    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setattr(github_auth.httpx, "post", fake_post)
    github_auth.request_device_code()
    assert set(sent["scope"].split()) == {"repo", "delete_repo", "workflow"}


async def test_add_workflow_needs_workflow_scope(github, mcp, app):
    github.scopes = {"repo", "delete_repo"}
    with pytest.raises(MissingScopeError, match="log in again"):
        await call(mcp, "add_workflow", owner="me", repo="app", template="python-ci")
    with pytest.raises(MissingScopeError):
        await call(mcp, "write_file", owner="me", repo="app", path=".github/workflows/x.yml", content="on: push")
    assert ".github/workflows/python-ci.yml" not in app.files
    # Fine-grained tokens report no scopes: let GitHub decide
    github.scopes = None
    await call(mcp, "add_workflow", owner="me", repo="app", template="lint")
    assert ".github/workflows/lint.yml" in app.files


async def test_auth_status_and_logout(github, mcp, monkeypatch, capsys):
    github.scopes = {"repo"}
    status = await call(mcp, "auth_status")
    assert status["login"] == "me" and status["missing_scopes"] == ["delete_repo", "workflow"]

    github_auth.ENV_PATH.write_text("GITHUB_TOKEN=abc\nGROQ_API_KEY=k\n", encoding="utf-8")
    with patch("src.run.start_device_flow") as login:
        await run.main_async(["logout"])
    login.assert_not_called()  # logout never needs a login
    assert github_auth.ENV_PATH.read_text(encoding="utf-8") == "GROQ_API_KEY=k\n"
    assert '"logged out"' in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Tags and releases
# ---------------------------------------------------------------------------
async def test_tags(github, mcp, app):
    tag = await call(mcp, "create_tag", owner="me", repo="app", tag="v1.0.0")
    assert app.tags["v1.0.0"] == tag.sha == app.head_sha("main")
    with pytest.raises(ValueError, match="already exists"):
        await call(mcp, "create_tag", owner="me", repo="app", tag="v1.0.0")
    assert [t.name for t in await call(mcp, "list_tags", owner="me", repo="app")] == ["v1.0.0"]
    await call(mcp, "delete_tag", owner="me", repo="app", tag="v1.0.0", confirm=True)
    assert app.tags == {}


async def test_release_lifecycle(github, mcp, app, tmp_path):
    with pytest.raises(ValueError, match="no published release"):
        await call(mcp, "get_latest_release", owner="me", repo="app")
    release = await call(mcp, "create_release", owner="me", repo="app", tag="v1.0.0", body="First", generate_notes=True)
    assert release.name == "v1.0.0" and "First" in release.body and "generated" in release.body
    assert "v1.0.0" in app.tags
    with pytest.raises(ValueError, match="already exists"):
        await call(mcp, "create_release", owner="me", repo="app", tag="v1.0.0")

    # Drafts are found through the release list (GitHub's /releases/tags skips them)
    await call(mcp, "create_release", owner="me", repo="app", tag="v1.1.0", draft=True)
    assert (await call(mcp, "get_latest_release", owner="me", repo="app")).tag_name == "v1.0.0"
    published = await call(mcp, "update_release", owner="me", repo="app", tag="v1.1.0", draft="false", body="Notes")
    assert published.draft is False and published.body == "Notes"
    assert (await call(mcp, "get_latest_release", owner="me", repo="app")).tag_name == "v1.1.0"

    asset_file = tmp_path / "dist.zip"
    asset_file.write_bytes(b"PK\x03\x04data")
    asset = await call(mcp, "upload_release_asset", owner="me", repo="app", tag="v1.1.0", local_path=str(asset_file))
    assert asset.name == "dist.zip" and asset.size == 8
    url, data, content_type = github.uploads[-1]
    assert url.endswith("/assets?name=dist.zip") and data == b"PK\x03\x04data" and "zip" in content_type
    with pytest.raises(ValueError, match="already has an asset"):
        await call(mcp, "upload_release_asset", owner="me", repo="app", tag="v1.1.0", local_path=str(asset_file))
    with pytest.raises(ValueError, match="Local file not found"):
        await call(mcp, "upload_release_asset", owner="me", repo="app", tag="v1.1.0", local_path=str(tmp_path / "nope"))

    assert [r.tag_name for r in await call(mcp, "list_releases", owner="me", repo="app")] == ["v1.1.0", "v1.0.0"]
    await call(mcp, "delete_release", owner="me", repo="app", tag="v1.1.0", delete_tag=True, confirm=True)
    assert [r["tag_name"] for r in app.releases.values()] == ["v1.0.0"] and "v1.1.0" not in app.tags
    with pytest.raises(ValueError, match="No release with the tag"):
        await call(mcp, "update_release", owner="me", repo="app", tag="v9", body="x")


def test_classify_changes():
    assert classify("feat: login page") == "Features"
    assert classify("feat(api)!: drop v1 endpoints") == "Breaking changes"
    assert classify("fix: crash on empty input") == "Fixes"
    assert classify("Update README", ["documentation"]) == "Docs"
    assert classify("Add dark mode", ["enhancement"]) == "Features"
    assert classify("chore: bump deps") == "Other"


@pytest.mark.parametrize("current, sections, expected", [
    (None, {}, ("v0.1.0", "initial")),
    ("v1.2.3", {"Features": ["x"], "Fixes": ["y"]}, ("v1.3.0", "minor")),
    ("v1.2.3", {"Fixes": ["y"]}, ("v1.2.4", "patch")),
    ("1.2.3", {"Breaking changes": ["z"]}, ("2.0.0", "major")),
    ("v0.4.1", {"Breaking changes": ["z"]}, ("v0.5.0", "minor")),
    ("v1.2.3", {}, ("v1.2.3", "none")),
    ("release-7", {"Fixes": ["y"]}, ("release-7", "none")),
])
def test_suggest_version(current, sections, expected):
    assert suggest_version(current, sections)[:2] == expected


@pytest.fixture
def history(github, app):
    """v1.0.0 released at c1; afterwards a feature PR, a fix, docs and noise."""
    app.commit_log += [{"sha": f"c{i}", "commit": {"message": m}} for i, m in enumerate([
        "initial commit", "feat: add login page", "fix: crash on empty password",
        "docs: explain setup", "Merge branch 'main' into feature", "chore: tidy",
    ], start=1)]
    github.add_release(app, "v1.0.0")
    app.tags["v1.0.0"] = "c1"
    github.add_pr(app, "login", title="Add login page", state="closed", merged_at="2024-01-05T00:00:00Z",
                  merge_commit_sha="c2", labels=[{"name": "feature"}])
    return app


async def test_draft_changelog_groups_changes(github, mcp, history):
    stub, prompts = llm_returns("## Features\n\n- Login page (#1)")
    with stub:
        draft = await call(mcp, "draft_changelog", owner="me", repo="app")
    assert draft.from_tag == "v1.0.0" and draft.to_ref == "main"
    assert draft.sections == {"Features": ["Add login page (#1)"], "Fixes": ["fix: crash on empty password"],
                              "Docs": ["docs: explain setup"], "Other": ["chore: tidy"]}
    assert draft.suggested_version == "v1.1.0" and draft.bump == "minor"
    assert draft.ai_used and draft.notes.startswith("## Features")
    assert "initial commit" not in prompts[0] and "Merge branch" not in prompts[0]
    args = draft.follow_up_args()
    assert (args["tag"], args["body"], args["target"]) == ("v1.1.0", draft.notes, "main")
    assert len(history.releases) == 1  # nothing published


async def test_draft_changelog_without_ai_or_when_ai_fails(github, mcp, history):
    draft = await call(mcp, "draft_changelog", owner="me", repo="app", use_ai=False)
    assert not draft.ai_used and "## Fixes\n\n- fix: crash on empty password" in draft.notes
    stub, _ = llm_returns(RuntimeError("GROQ_API_KEY not set"))
    with stub:
        draft = await call(mcp, "draft_changelog", owner="me", repo="app")
    assert not draft.ai_used and "GROQ_API_KEY" in draft.note and "## Features" in draft.notes


async def test_suggest_next_version_command(github, mcp, history):
    suggestion = await call(mcp, "suggest_next_version", owner="me", repo="app")
    assert (suggestion.current, suggestion.suggested, suggestion.bump) == ("v1.0.0", "v1.1.0", "minor")


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
FAILED_JOBS = [{
    "id": 11, "name": "test (3.12)", "status": "completed", "conclusion": "failure", "html_url": "https://x/job/11",
    "steps": [
        {"number": 1, "name": "Set up job", "status": "completed", "conclusion": "success"},
        {"number": 3, "name": "Run tests", "status": "completed", "conclusion": "failure"},
    ],
}, {"id": 12, "name": "lint", "status": "completed", "conclusion": "success", "steps": []}]
TEST_LOG = "\n".join([f"2024-03-01T10:{i // 60:02d}:{i % 60:02d}.1234567Z line {i}" for i in range(200)] +
                     ["2024-03-01T10:01:00.0000000Z E   AssertionError: expected 2, got 3",
                      "2024-03-01T10:01:01.0000000Z ##[error]Process completed with exit code 1."])


async def test_workflows_and_runs(github, mcp, app):
    github.add_run(app, "ci.yml", conclusion="success")
    failed = github.add_run(app, "ci.yml", conclusion="failure", head_branch="dev", jobs=FAILED_JOBS)
    github.add_run(app, "deploy.yml", conclusion="success")

    assert sorted(w.path for w in await call(mcp, "list_workflows", owner="me", repo="app")) == \
        [".github/workflows/ci.yml", ".github/workflows/deploy.yml"]
    assert len(await call(mcp, "list_workflow_runs", owner="me", repo="app")) == 3
    assert [r.id for r in await call(mcp, "list_workflow_runs", owner="me", repo="app", workflow="ci.yml",
                                     status="failure")] == [failed["id"]]
    assert [r.id for r in await call(mcp, "list_runs", owner="me", repo="app", branch="dev")] == [failed["id"]]

    details = await call(mcp, "get_run", owner="me", repo="app", run_id=failed["id"])
    assert details.conclusion == "failure" and details.jobs[0].steps[1].name == "Run tests"


async def test_trigger_and_control_runs(github, mcp, app):
    run_ = github.add_run(app, "ci.yml")
    result = await call(mcp, "trigger_workflow", owner="me", repo="app", workflow="ci.yml", inputs='{"env": "staging", "n": 2}')
    assert result["ref"] == "main"
    assert app.dispatches == [{"workflow": ".github/workflows/ci.yml", "ref": "main", "inputs": {"env": "staging", "n": "2"}}]
    next(iter(app.workflows.values()))["dispatch"] = False
    with pytest.raises(ValueError, match="workflow_dispatch"):
        await call(mcp, "trigger_workflow", owner="me", repo="app", workflow="ci.yml")

    with pytest.raises(ValueError, match="refused to cancel"):
        await call(mcp, "cancel_run", owner="me", repo="app", run_id=run_["id"])
    await call(mcp, "rerun_failed_jobs", owner="me", repo="app", run_id=run_["id"])
    assert run_["status"] == "queued" and run_["rerun"] == "rerun-failed-jobs" and run_["run_attempt"] == 2
    with pytest.raises(ValueError, match="refused to rerun"):
        await call(mcp, "rerun_run", owner="me", repo="app", run_id=run_["id"])
    await call(mcp, "cancel_run", owner="me", repo="app", run_id=run_["id"])
    assert run_["conclusion"] == "cancelled"


async def test_get_run_logs_shows_failing_step_tail(github, mcp, app):
    run_ = github.add_run(app, conclusion="failure", jobs=FAILED_JOBS, logs={
        "test (3.12)/1_Set up job.txt": "setting up",
        "test (3.12)/3_Run tests.txt": TEST_LOG,
        "lint/1_Run ruff.txt": "all good",
    })
    logs = await call(mcp, "get_run_logs", owner="me", repo="app", run_id=run_["id"], lines=10)
    assert len(logs.failed_steps) == 1
    step = logs.failed_steps[0]
    assert (step.job, step.step) == ("test (3.12)", "Run tests")
    lines = step.log_tail.splitlines()
    assert len(lines) == 10 and lines[-1] == "##[error]Process completed with exit code 1."
    assert "AssertionError" in step.log_tail and "2024-03-01T" not in step.log_tail  # timestamps stripped


def test_failing_step_logs_uses_whole_job_file():
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("0_test _3.12_.txt", TEST_LOG + "\n2024-03-01T10:02:00Z Cleaning up\n" * 3)
    jobs = [JobInfo(id=1, name="test (3.12)", conclusion="failure",
                    steps=[StepInfo(number=3, name="Run tests", conclusion="failure")])]
    found = failing_step_logs(buffer.getvalue(), jobs, lines=5)
    # Cut at the last ##[error] line, not at the clean-up lines after it
    assert found[0].log_tail.splitlines()[-1] == "##[error]Process completed with exit code 1."


async def test_get_run_logs_notes(github, mcp, app):
    ok = github.add_run(app, conclusion="success")
    assert "No failed job" in (await call(mcp, "get_run_logs", owner="me", repo="app", run_id=ok["id"])).note
    expired = github.add_run(app, conclusion="failure", jobs=FAILED_JOBS)
    app.logs[expired["id"]] = None
    assert "expired" in (await call(mcp, "get_run_logs", owner="me", repo="app", run_id=expired["id"])).note


async def test_explain_failure(github, mcp, app):
    run_ = github.add_run(app, conclusion="failure", jobs=FAILED_JOBS, logs={"test (3.12)/3_Run tests.txt": TEST_LOG})
    stub, prompts = llm_returns({"cause": "A unit test fails: expected 2, got 3.", "fix": "Fix add() in calc.py"})
    with stub:
        explanation = await call(mcp, "explain_failure", owner="me", repo="app", run_id=run_["id"])
    assert explanation.cause.startswith("A unit test fails") and explanation.fix == "Fix add() in calc.py"
    assert explanation.failing_steps == ["test (3.12) › Run tests"]
    assert "AssertionError: expected 2, got 3" in prompts[0]

    ok = github.add_run(app, conclusion="success")
    with pytest.raises(ValueError, match="No failed job"):
        await call(mcp, "explain_failure", owner="me", repo="app", run_id=ok["id"])


@pytest.mark.parametrize("template", WORKFLOW_TEMPLATES)
def test_workflow_templates_exist(template):
    text = workflow_template(template)
    assert text.startswith("name:") and "\non:" in text and "\njobs:" in text and "\t" not in text


def test_python_ci_template_matrix():
    assert '["3.10", "3.11", "3.12", "3.13"]' in workflow_template("python-ci")


@pytest.mark.parametrize("template", WORKFLOW_TEMPLATES)
def test_templates_work_in_repos_without_lock_files(template):
    """Real-GitHub bug: setup-python/setup-node caching fails the job when the repository has no
    requirements.txt / pyproject.toml / package-lock.json, before any test runs."""
    text = workflow_template(template)
    assert "cache: pip" not in text and "cache: npm" not in text
    assert '"3.9"' not in text  # no longer available on ubuntu-latest


@pytest.mark.parametrize("template", ["python-ci", "node-ci", "lint", "pages"])
def test_templates_can_be_triggered_manually(template):
    """trigger_workflow needs an `on: workflow_dispatch` trigger; without it a fresh template cannot be started."""
    assert "\n  workflow_dispatch:\n" in workflow_template(template)


def test_python_ci_treats_no_tests_as_success():
    assert "python -m pytest -q || [ $? -eq 5 ]" in workflow_template("python-ci")


async def test_add_workflow(github, mcp, app):
    result = await call(mcp, "add_workflow", owner="me", repo="app", template="python-ci")
    assert result.path == ".github/workflows/python-ci.yml" and result.action == "created"
    assert app.files[result.path] == workflow_template("python-ci")
    with pytest.raises(ValueError, match="already exists"):
        await call(mcp, "add_workflow", owner="me", repo="app", template="python-ci")
    app.files[result.path] = "old"
    assert (await call(mcp, "add_workflow", owner="me", repo="app", template="python-ci", overwrite=True)).action == "updated"


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------
async def test_secrets_are_encrypted_and_never_shown(github, mcp, app, monkeypatch, capsys):
    result = await call(mcp, "set_repo_secret", owner="me", repo="app", name="pypi_token", value="s3cr3t-value")
    assert result == {"status": "saved", "secret": "PYPI_TOKEN", "repo": "me/app"}
    assert github.decrypt_secret(app, "PYPI_TOKEN") == "s3cr3t-value"
    assert "s3cr3t-value" not in json.dumps([c[2] for c in github.calls], default=str)  # only ciphertext was sent

    secrets = await call(mcp, "list_repo_secrets", owner="me", repo="app")
    assert [s.name for s in secrets] == ["PYPI_TOKEN"] and "value" not in secrets[0].model_dump()

    payload = build_payload(get_command("set_repo_secret"), {"owner": "me", "repo": "app", "name": "X", "value": "hunter2"})
    assert "hunter2" not in repr(payload) and safe_dump(payload)["value"] == "***"

    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    await run.main_async(["set_repo_secret", "me", "app", "DEPLOY_KEY", "value=other-secret"])
    assert "other-secret" not in capsys.readouterr().out
    assert github.decrypt_secret(app, "DEPLOY_KEY") == "other-secret"

    with pytest.raises(ValueError, match="letters, digits and underscores"):
        build_payload(get_command("set_repo_secret"), {"owner": "me", "repo": "app", "name": "GITHUB_X", "value": "v"})
    await call(mcp, "delete_repo_secret", owner="me", repo="app", name="PYPI_TOKEN", confirm=True)
    assert list(app.secrets) == ["DEPLOY_KEY"]
