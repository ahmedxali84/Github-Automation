"""Phase 5 – bulk operations, the repository report, housekeeping jobs and the scheduler."""
import datetime
import json
import subprocess
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from src import run, scheduler
from src.commands import COMMANDS, build_payload, execute, get_command
from src.github_client import MissingScopeError
from src.mcp_server import MCPServer
from src.scheduler import Job, is_due, load_jobs, parse_schedule


@pytest.fixture
async def mcp(github):
    server = MCPServer(token="dummy")
    yield server
    await server.close()


@pytest.fixture
def repos(github):
    """Three of my repos plus an archived one and a fork (left out unless asked for)."""
    api = github.add_repo("api-server", {"main.py": "print(1)\n", "README.md": "# api-server\n\nReal docs.\n\n## Usage\n\nRun it.\n"})
    api.language, api.topics = "Python", ["backend"]
    web = github.add_repo("web-app", {"index.js": "x\n"})
    web.language, web.private = "JavaScript", True
    github.add_repo("api-client", {"client.py": "y\n"}).language = "Python"
    github.add_repo("old-stuff", {"a.txt": "a"}).archived = True
    github.add_repo("someone-fork", {"b.txt": "b"}).fork = True
    return github


async def call(mcp, command_name, **args):
    command = get_command(command_name)
    return await execute(mcp, command, build_payload(command, args))


def ago(days: float) -> str:
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Choosing repositories
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("args, expected", [
    ({"all_repos": True}, ["me/api-client", "me/api-server", "me/web-app"]),
    ({"all_repos": True, "include_archived": True, "include_forks": True},
     ["me/api-client", "me/api-server", "me/old-stuff", "me/someone-fork", "me/web-app"]),
    ({"match_name": "api-*"}, ["me/api-client", "me/api-server"]),
    ({"match_topic": "backend"}, ["me/api-server"]),
    ({"match_visibility": "private"}, ["me/web-app"]),
    ({"match_language": "python", "match_name": "*server"}, ["me/api-server"]),
    ({"repos": "web-app, me/old-stuff"}, ["me/web-app", "me/old-stuff"]),  # named repos are never filtered out
])
async def test_repo_selection(repos, mcp, args, expected):
    report = await call(mcp, "bulk_archive", **args)
    assert report.targets == expected


def test_selection_is_required():
    with pytest.raises(ValidationError, match="choose repositories"):
        build_payload(get_command("bulk_apply_labels"), {})


BULK_ARGS = {
    "bulk_update_settings": {"description": "New", "has_wiki": "false"},
    "bulk_apply_labels": {},
    "bulk_add_file": {"file": "license"},
    "bulk_generate_readmes": {},
    "bulk_protect_branch": {},
    "bulk_archive": {},
    "cleanup_merged_branches": {},
    "close_stale_issues": {},
}


def test_bulk_table_is_complete():
    assert set(BULK_ARGS) == {c.name for c in COMMANDS if c.preview}


@pytest.mark.parametrize("name", sorted(BULK_ARGS))
async def test_bulk_dry_run_changes_nothing_and_reports_per_repo(repos, mcp, name):
    repos.calls.clear()
    report = await call(mcp, name, all_repos=True, **BULK_ARGS[name])
    assert report.dry_run and repos.writes() == []
    assert [r.repo for r in report.results] == report.targets == ["me/api-client", "me/api-server", "me/web-app"]
    assert all(r.status in ("would change", "unchanged", "skipped") for r in report.results), report.results


@pytest.mark.parametrize("name", sorted(BULK_ARGS))
async def test_bulk_apply_needs_confirm(repos, mcp, name):
    repos.calls.clear()
    with pytest.raises(ValueError, match="confirm=True"):
        await call(mcp, name, all_repos=True, dry_run=False, **BULK_ARGS[name])
    assert repos.writes() == []


# ---------------------------------------------------------------------------
# Bulk commands
# ---------------------------------------------------------------------------
async def test_bulk_update_settings_continues_after_errors(repos, mcp):
    repos.repos["api-client"].description = "New"
    repos.repos["api-client"].features["has_wiki"] = False
    report = await call(mcp, "bulk_update_settings", repos="api-client,api-server,old-stuff", description="New",
                        has_wiki=False, topics="python, tools", dry_run=False, confirm=True)
    by_repo = {r.repo: r for r in report.results}
    assert by_repo["me/api-server"].status == "changed" and "topics" in by_repo["me/api-server"].detail
    assert by_repo["me/api-client"].detail == "topics"  # description and wiki were already right
    assert by_repo["me/old-stuff"].status == "error" and "read-only" in by_repo["me/old-stuff"].detail
    assert report.summary == {"changed": 2, "error": 1}
    assert repos.repos["api-server"].features["has_wiki"] is False and repos.repos["api-server"].topics == ["python", "tools"]


async def test_bulk_apply_labels_is_idempotent(repos, mcp):
    first = await call(mcp, "bulk_apply_labels", match_name="api-*", dry_run=False, confirm=True)
    assert [r.status for r in first.results] == ["changed", "changed"]
    assert len(repos.repos["api-server"].labels) == 9
    repos.calls.clear()
    second = await call(mcp, "bulk_apply_labels", match_name="api-*", dry_run=False, confirm=True)
    assert [r.status for r in second.results] == ["unchanged", "unchanged"] and repos.writes() == []


async def test_bulk_add_file(repos, mcp):
    repos.repos["web-app"].files["LICENSE"] = "Custom licence"
    preview = await call(mcp, "bulk_add_file", all_repos=True, file="license")
    assert {r.repo: r.status for r in preview.results} == {
        "me/api-client": "would change", "me/api-server": "would change", "me/web-app": "skipped"}
    await call(mcp, "bulk_add_file", all_repos=True, file="license", dry_run=False, confirm=True)
    assert f"Copyright (c) {datetime.date.today().year} me" in repos.repos["api-server"].files["LICENSE"]
    assert repos.repos["web-app"].files["LICENSE"] == "Custom licence"
    await call(mcp, "bulk_add_file", repos="web-app", file="license", overwrite=True, dry_run=False, confirm=True)
    assert repos.repos["web-app"].files["LICENSE"].startswith("MIT License")

    await call(mcp, "bulk_add_file", repos="api-client", file="code_of_conduct", dry_run=False, confirm=True)
    conduct = repos.repos["api-client"].files["CODE_OF_CONDUCT.md"]
    assert "[INSERT CONTACT METHOD]" not in conduct and "repository owner" in conduct

    await call(mcp, "bulk_add_file", repos="api-client", file="custom", path="docs/NOTE.md", content="hi",
               dry_run=False, confirm=True)
    assert repos.repos["api-client"].files["docs/NOTE.md"] == "hi"
    with pytest.raises(ValidationError, match="needs a path and content"):
        build_payload(get_command("bulk_add_file"), {"all_repos": True, "file": "custom"})


async def test_bulk_add_workflow_needs_scope(repos, mcp):
    repos.scopes = {"repo"}
    with pytest.raises(MissingScopeError):
        await call(mcp, "bulk_add_file", all_repos=True, file="workflow")
    repos.scopes = {"repo", "workflow"}
    await call(mcp, "bulk_add_file", repos="api-client", file="workflow", workflow_template="lint",
               dry_run=False, confirm=True)
    assert ".github/workflows/lint.yml" in repos.repos["api-client"].files


async def test_bulk_generate_readmes(repos, mcp):
    preview = await call(mcp, "bulk_generate_readmes", all_repos=True)
    assert {r.repo: r.status for r in preview.results} == {
        "me/api-client": "would change", "me/api-server": "skipped", "me/web-app": "would change"}
    report = await call(mcp, "bulk_generate_readmes", repos="api-client", dry_run=False, confirm=True)
    assert report.results[0].status == "changed" and "README.md" in repos.repos["api-client"].files


async def test_bulk_protect_branch(repos, mcp):
    await call(mcp, "bulk_protect_branch", match_name="api-*", require_pr_reviews=2, dry_run=False, confirm=True)
    assert repos.repos["api-server"].protection["main"]["required_pull_request_reviews"] == {"required_approving_review_count": 2}
    again = await call(mcp, "bulk_protect_branch", match_name="api-*", require_pr_reviews=2)
    assert [r.status for r in again.results] == ["unchanged", "unchanged"]


async def test_bulk_archive_and_cancel(repos, mcp):
    class CancelAfterFirst:
        calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls > 1

    mcp.cancel_event = CancelAfterFirst()
    report = await call(mcp, "bulk_archive", all_repos=True, dry_run=False, confirm=True)
    assert [r.status for r in report.results] == ["changed", "cancelled", "cancelled"]
    assert repos.repos["api-client"].archived and not repos.repos["api-server"].archived


async def test_repo_report(repos, mcp, tmp_path):
    api = repos.repos["api-server"]
    api.stars, api.forks_count = 5, 2
    api.files["LICENSE"] = "MIT"
    api.files[".github/workflows/ci.yml"] = "on: push"
    api.protection["main"] = {}
    repos.add_issue(api, "Bug")
    repos.add_pr(api, "feature")
    report = await call(mcp, "repo_report")
    row = next(r for r in report.rows if r.repo == "me/api-server")
    assert (row.stars, row.forks, row.open_issues, row.open_prs) == (5, 2, 1, 1)
    assert row.has_readme and row.has_license and row.has_ci and row.protected
    other = next(r for r in report.rows if r.repo == "me/web-app")
    assert not (other.has_readme or other.has_license or other.has_ci or other.protected)
    assert other.visibility == "private"
    assert len(report.files) == 2
    csv_text = (tmp_path / "reports" / f"repo-report-{datetime.date.today().isoformat()}.csv").read_text(encoding="utf-8")
    assert csv_text.splitlines()[0].startswith("repo,visibility,stars") and "me/api-server,public,5,2,1,1" in csv_text
    md = (tmp_path / "reports" / f"repo-report-{datetime.date.today().isoformat()}.md").read_text(encoding="utf-8")
    assert "| me/api-server | public | 5 | 2 | 1 | 1 |" in md


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------
async def test_cleanup_never_touches_default_or_protected_branches(github, mcp):
    app = github.add_repo("app", {"a.py": "x"})
    for branch in ("merged-feature", "protected-merged", "still-open", "updated-after-merge", "unmerged"):
        app.heads[branch] = dict(app.files)
    app.protection["protected-merged"] = {}
    merged = {"state": "closed", "merged_at": "2024-01-04T00:00:00Z"}
    prs = [
        github.add_pr(app, "merged-feature", **merged),
        github.add_pr(app, "protected-merged", **merged),
        github.add_pr(app, "main", base="release", **merged),  # the default branch was merged somewhere
        github.add_pr(app, "still-open", **merged),
        github.add_pr(app, "still-open", title="follow-up"),  # open PR from the same branch
        github.add_pr(app, "updated-after-merge", **merged),
        github.add_pr(app, "unmerged", state="closed"),
    ]
    for pr in prs:
        pr["head"]["sha"] = app.head_sha(pr["head"]["ref"])
    prs[5]["head"]["sha"] = "an-older-commit"

    github.calls.clear()
    preview = await call(mcp, "cleanup_merged_branches", repos="app")
    assert preview.results[0].detail == "delete merged-feature" and github.writes() == []
    await call(mcp, "cleanup_merged_branches", repos="app", dry_run=False, confirm=True)
    assert sorted(app.heads) == ["main", "protected-merged", "still-open", "unmerged", "updated-after-merge"]


async def test_close_stale_issues(github, mcp):
    app = github.add_repo("app", {"a.py": "x"})
    github.add_issue(app, "Old and quiet", updated_at=ago(100))
    github.add_issue(app, "Labelled long ago", labels=["stale"], updated_at=ago(10))
    github.add_issue(app, "Labelled yesterday", labels=["Stale"], updated_at=ago(1))
    github.add_issue(app, "Active", updated_at=ago(2))
    github.add_pr(app, "feature")["number"]
    app.issues[5]["updated_at"] = ago(300)  # PRs are not issues here

    github.calls.clear()
    preview = await call(mcp, "close_stale_issues", repos="app", days=60, grace_days=7)
    assert preview.results[0].detail == "label #1, close #2" and github.writes() == []
    await call(mcp, "close_stale_issues", repos="app", days=60, grace_days=7, comment="Closing soon", dry_run=False, confirm=True)
    assert [lab["name"] for lab in app.issues[1]["labels"]] == ["stale"] and app.comments[1][0]["body"] == "Closing soon"
    assert app.issues[1]["state"] == "open" and app.issues[2]["state"] == "closed"
    assert app.issues[3]["state"] == app.issues[4]["state"] == app.issues[5]["state"] == "open"


async def test_weekly_summary(github, mcp, tmp_path):
    app = github.add_repo("app", {"a.py": "x"})
    github.add_repo("quiet", {"b.py": "y"})
    github.add_issue(app, "New bug", created_at=ago(2))
    github.add_issue(app, "Old bug", created_at=ago(30))
    github.add_pr(app, "feature", title="Add feature", state="closed", merged_at=ago(1))
    github.add_pr(app, "older", title="Old PR", state="closed", merged_at=ago(20))
    github.add_release(app, "v1.0.0", published_at=ago(3))
    github.add_run(app, conclusion="failure", created_at=ago(1))
    github.add_run(app, conclusion="failure", created_at=ago(15))

    summary = await call(mcp, "weekly_summary")
    week = next(w for w in summary.repos if w.repo == "me/app")
    assert week.new_issues == ["#1 New bug"] and week.merged_prs == ["#3 Add feature"]
    assert week.releases == ["v1.0.0"] and len(week.failed_runs) == 1
    text = (tmp_path / "reports").joinpath(summary.path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]).read_text(encoding="utf-8")
    assert "## me/app" in text and "**New issues** (1)" in text and "## No activity\n\nme/quiet" in text


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------
def test_parse_schedule():
    assert parse_schedule("daily 09:30") == {"kind": "daily", "hour": 9, "minute": 30}
    assert parse_schedule("Weekly Monday 7:05") == {"kind": "weekly", "weekday": 0, "hour": 7, "minute": 5}
    assert parse_schedule("every 6 hours") == parse_schedule("every 6h") == {"kind": "every", "hours": 6}
    for bad in ("hourly", "daily 25:00", "every 0 hours", "weekly funday 10:00"):
        with pytest.raises(ValueError):
            parse_schedule(bad)


def _job(schedule, created, last=None):
    return Job(name="j", command="list_jobs", schedule=schedule, created_at=created, last_run=last)


@pytest.mark.parametrize("schedule, created, last, now, due", [
    # daily 09:00
    ("daily 09:00", "2025-01-06T08:00:00", None, "2025-01-06T08:59:00", False),
    ("daily 09:00", "2025-01-06T08:00:00", None, "2025-01-06T09:00:00", True),
    ("daily 09:00", "2025-01-06T10:00:00", None, "2025-01-06T11:00:00", False),  # created after today's 09:00
    ("daily 09:00", "2025-01-01T00:00:00", "2025-01-06T09:00:05", "2025-01-06T23:00:00", False),
    ("daily 09:00", "2025-01-01T00:00:00", "2025-01-06T09:00:05", "2025-01-07T09:30:00", True),
    # weekly mon 09:00 (2025-01-06 is a Monday)
    ("weekly mon 09:00", "2025-01-01T00:00:00", None, "2025-01-05T12:00:00", False),
    ("weekly mon 09:00", "2025-01-01T00:00:00", None, "2025-01-06T09:10:00", True),
    ("weekly mon 09:00", "2025-01-01T00:00:00", "2025-01-06T09:10:00", "2025-01-12T23:00:00", False),
    ("weekly mon 09:00", "2025-01-01T00:00:00", "2025-01-06T09:10:00", "2025-01-13T10:00:00", True),
    # every 6 hours
    ("every 6 hours", "2025-01-06T08:00:00", None, "2025-01-06T08:00:01", True),
    ("every 6 hours", "2025-01-06T08:00:00", "2025-01-06T08:00:00", "2025-01-06T13:59:00", False),
    ("every 6 hours", "2025-01-06T08:00:00", "2025-01-06T08:00:00", "2025-01-06T14:00:00", True),
])
def test_is_due(schedule, created, last, now, due):
    assert is_due(_job(schedule, created, last), datetime.datetime.fromisoformat(now)) is due


async def test_schedule_job_validation(mcp):
    async def schedule(**args):
        return await call(mcp, "schedule_job", **args)

    with pytest.raises(ValueError, match="Unknown command"):
        await schedule(name="x", command="nope", schedule="daily 09:00")
    with pytest.raises(ValueError, match="cannot be scheduled"):
        await schedule(name="x", command="run_due_jobs", schedule="daily 09:00")
    with pytest.raises(ValidationError):
        await schedule(name="x", command="list_issues", schedule="daily 09:00", args='{"owner": "me"}')
    with pytest.raises(ValueError, match="destructive"):
        await schedule(name="x", command="delete_branch", schedule="daily 09:00",
                       args='{"owner": "me", "repo": "a", "name": "tmp"}')
    with pytest.raises(ValidationError, match="unknown schedule"):
        await schedule(name="x", command="list_jobs", schedule="sometimes")

    result = await schedule(name="labels", command="bulk_apply_labels", schedule="weekly mon 09:00",
                            args='{"all_repos": true}')
    assert "only reports" in result["note"]
    with pytest.raises(ValueError, match="exists"):
        await schedule(name="labels", command="weekly_summary", schedule="daily 09:00")
    await schedule(name="labels", command="weekly_summary", schedule="daily 08:00", replace=True)
    assert [(j["name"], j["command"]) for j in await call(mcp, "list_jobs")] == [("labels", "weekly_summary")]
    await call(mcp, "remove_job", name="labels")
    assert load_jobs() == []


async def test_scheduler_runs_only_due_jobs(github, monkeypatch, capsys, tmp_path):
    github.add_repo("app", {"a.py": "x"})
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    scheduler.save_jobs([
        Job(name="summary", command="weekly_summary", args={"repos": ["app"]}, schedule="every 1 hours",
            created_at="2025-01-01T00:00:00"),
        Job(name="later", command="weekly_summary", schedule="daily 09:00", created_at="2999-01-01T00:00:00"),
        Job(name="labels", command="bulk_apply_labels", args={"repos": ["app"], "dry_run": False, "confirm": True},
            schedule="every 2 hours", created_at="2025-01-01T00:00:00"),
    ])
    with patch("src.run.start_device_flow") as login:
        await run.main_async(["scheduler"])
    login.assert_not_called()
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ran" and [r["job"] for r in out["results"]] == ["summary", "labels"]
    assert out["results"][0]["status"].startswith("ok: wrote") and out["results"][1]["status"] == "ok: changed 1"
    assert len(github.repos["app"].labels) == 9
    jobs = {j.name: j for j in load_jobs()}
    assert jobs["summary"].last_run and jobs["later"].last_run is None
    assert "job labels (bulk_apply_labels): ok" in (tmp_path / "logs" / "scheduler.log").read_text(encoding="utf-8")

    await run.main_async(["scheduler"])  # just ran: nothing is due now
    assert json.loads(capsys.readouterr().out)["status"] == "nothing due"


async def test_run_job_now_without_login_reports_error(github, mcp):
    scheduler.save_jobs([Job(name="s", command="weekly_summary", schedule="daily 09:00", created_at="2025-01-01T00:00:00")])
    result = await call(mcp, "run_job_now", name="s")
    assert result[0]["status"].startswith("error: not logged in")
    assert load_jobs()[0].last_status.startswith("error")


async def test_install_windows_task(monkeypatch, mcp):
    calls = []
    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    monkeypatch.setattr(scheduler.subprocess, "run",
                        lambda args, **kw: calls.append(args) or subprocess.CompletedProcess(args, 0, "SUCCESS", ""))
    result = await call(mcp, "install_windows_task")
    args = calls[0]
    assert args[1:5] == ["/Create", "/SC", "HOURLY", "/TN"] and args[-1] == "/F"
    assert args[args.index("/TR") + 1].endswith('main.py" scheduler')
    assert result["status"] == "installed" and "main.py scheduler" in result["cron_line_for_linux_macos"]
    await call(mcp, "install_windows_task", remove=True)
    assert calls[1][1] == "/Delete"

    monkeypatch.setattr(scheduler.sys, "platform", "linux")
    calls.clear()
    result = await call(mcp, "install_windows_task")
    assert calls == [] and result["cron_line_for_linux_macos"].startswith("0 * * * * cd ")


# ---------------------------------------------------------------------------
# CLI: preview first, then YES
# ---------------------------------------------------------------------------
async def test_cli_bulk_previews_then_asks(repos, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    repos.repos["api-client"].labels = {}
    prompts = []

    def answer(text):
        prompts.append(text)
        return "no"

    with patch("builtins.input", answer):
        await run.main_async(["bulk_apply_labels", "all=true"])
    assert "me/api-client" in prompts[0] and repos.repos["api-server"].labels == {}
    assert "Cancelled" in capsys.readouterr().out

    with patch("builtins.input", lambda _: pytest.fail("a dry run never asks")):
        await run.main_async(["bulk_apply_labels", "all=true", "dry_run=true"])
    assert "Dry run" in capsys.readouterr().out

    with patch("builtins.input", lambda _: "YES"):
        await run.main_async(["bulk_apply_labels", "name=api-*"])
    assert len(repos.repos["api-server"].labels) == 9 and repos.repos["web-app"].labels == {}
    capsys.readouterr()
