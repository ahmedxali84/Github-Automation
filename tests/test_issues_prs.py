"""Phase 3 commands – issues, labels, milestones and pull requests – against the fake GitHub."""
import json
from unittest.mock import patch

import pytest

from src import pulls, run
from src.commands import build_payload, execute, get_command
from src.mcp_server import MCPServer
from src.pulls import ReviewInfo, diff_context, review_status


@pytest.fixture
async def mcp(github):
    server = MCPServer(token="dummy")
    yield server
    await server.close()


@pytest.fixture
def app(github):
    return github.add_repo("app", {"app.py": "print('hi')\n", "README.md": "# app\n"})


async def call(mcp, command_name, **args):
    command = get_command(command_name)
    return await execute(mcp, command, build_payload(command, args))


def llm_returns(answer):
    """Stub the Groq call; the stub records every prompt it was sent."""
    prompts = []

    def chat(system, user, *a, **k):
        prompts.append(user)
        return answer if isinstance(answer, str) else json.dumps(answer)

    return patch("src.llm.chat", chat), prompts


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------
async def test_list_issues_excludes_pull_requests(github, mcp, app):
    github.add_issue(app, "Bug one", labels=["bug"])
    github.add_pr(app, "feature")
    github.add_issue(app, "Closed", state="closed")
    github.add_issue(app, "Bug two", labels=["bug", "docs"])

    issues = await call(mcp, "list_issues", owner="me", repo="app")
    assert [i.title for i in issues] == ["Bug two", "Bug one"]
    assert all(i.number != 2 for i in issues)  # #2 is the PR
    assert [i.title for i in await call(mcp, "list_issues", owner="me", repo="app", labels="bug,docs")] == ["Bug two"]
    assert len(await call(mcp, "list_issues", owner="me", repo="app", state="all")) == 3
    # The limit counts issues only, not the PRs that were filtered out
    assert len(await call(mcp, "list_issues", owner="me", repo="app", state="all", limit=2)) == 2


async def test_issue_lifecycle(github, mcp, app):
    await call(mcp, "create_milestone", owner="me", repo="app", title="v1", due_on="2030-01-31")
    assert app.milestones[1]["due_on"] == "2030-01-31T00:00:00Z"

    issue = await call(mcp, "create_issue", owner="me", repo="app", title="Login fails", body="Steps…",
                       labels="bug", assignees="me", milestone="v1")
    assert (issue.number, issue.labels, issue.assignees, issue.milestone) == (1, ["bug"], ["me"], "v1")
    with pytest.raises(ValueError, match="No milestone called 'v9'"):
        await call(mcp, "create_issue", owner="me", repo="app", title="x", milestone="v9")

    issue = await call(mcp, "update_issue", owner="me", repo="app", number=1, title="Login fails on Safari", labels="")
    assert issue.title == "Login fails on Safari" and issue.labels == []
    with pytest.raises(ValueError, match="Nothing to change"):
        await call(mcp, "update_issue", owner="me", repo="app", number=1, state="")

    assert (await call(mcp, "close_issue", owner="me", repo="app", number=1)).state == "closed"
    assert (await call(mcp, "reopen_issue", owner="me", repo="app", number=1)).state == "open"

    await call(mcp, "comment_issue", owner="me", repo="app", number=1, body="Can reproduce")
    comments = await call(mcp, "list_issue_comments", owner="me", repo="app", number=1)
    assert [c.body for c in comments] == ["Can reproduce"]
    assert (await call(mcp, "get_issue", owner="me", repo="app", number=1)).comments == 1

    await call(mcp, "lock_issue", owner="me", repo="app", number=1, reason="resolved")
    assert app.issues[1]["locked"] and app.issues[1]["active_lock_reason"] == "resolved"
    await call(mcp, "unlock_issue", owner="me", repo="app", number=1)
    assert not app.issues[1]["locked"]


async def test_get_issue_refuses_pull_requests(github, mcp, app):
    github.add_pr(app, "feature")
    with pytest.raises(ValueError, match="use get_pr"):
        await call(mcp, "get_issue", owner="me", repo="app", number=1)


async def test_labels_crud(github, mcp, app):
    label = await call(mcp, "create_label", owner="me", repo="app", name="needs info", color="#FFAA00")
    assert label.color == "ffaa00"
    with pytest.raises(ValueError, match="6 hex digits"):
        build_payload(get_command("create_label"), {"owner": "me", "repo": "app", "name": "x", "color": "red"})
    label = await call(mcp, "update_label", owner="me", repo="app", name="needs info", new_name="needs: info")
    assert label.name == "needs: info"
    assert [lab.name for lab in await call(mcp, "list_labels", owner="me", repo="app")] == ["needs: info"]
    await call(mcp, "delete_label", owner="me", repo="app", name="needs: info", confirm=True)
    assert app.labels == {}


async def test_label_preset_is_idempotent(github, mcp, app):
    app.labels["bug"] = {"name": "Bug", "color": "000000", "description": None}  # exists, wrong colour, other case
    first = await call(mcp, "apply_label_set", owner="me", repo="app")
    assert first.updated == ["bug"] and len(first.created) == 8 and first.unchanged == []
    assert len(app.labels) == 9 and app.labels["bug"]["color"] == "d73a4a"

    github.calls.clear()
    second = await call(mcp, "apply_label_set", owner="me", repo="app")
    assert second.created == [] and second.updated == [] and len(second.unchanged) == 9
    assert github.writes() == []  # nothing was sent the second time
    assert len(app.labels) == 9  # no duplicates


async def test_milestones(github, mcp, app):
    await call(mcp, "create_milestone", owner="me", repo="app", title="v1", description="First")
    await call(mcp, "update_milestone", owner="me", repo="app", number=1, title="v1.0")
    assert [m.title for m in await call(mcp, "list_milestones", owner="me", repo="app")] == ["v1.0"]
    assert (await call(mcp, "close_milestone", owner="me", repo="app", number=1)).state == "closed"
    assert await call(mcp, "list_milestones", owner="me", repo="app") == []
    assert len(await call(mcp, "list_milestones", owner="me", repo="app", state="all")) == 1


async def test_draft_issue_creates_nothing_and_filters_labels(github, mcp, app):
    stub, prompts = llm_returns({"kind": "bug", "title": "Login button does nothing",
                                 "body": "## Steps to reproduce\n1. Click login", "labels": ["bug", "made-up", "Priority: High"]})
    with stub:
        draft = await call(mcp, "draft_issue", owner="me", repo="app", description="login broken when I click")
    assert draft.title == "Login button does nothing" and "Steps to reproduce" in draft.body
    assert draft.labels == ["bug", "priority: high"]  # unknown labels dropped, names normalised
    assert "login broken" in prompts[0] and "good first issue" in prompts[0]
    assert app.issues == {}  # only a draft
    assert draft.follow_up_args()["title"] == draft.title


async def test_draft_issue_then_confirm_creates_it(github, monkeypatch, app, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    stub, _ = llm_returns('```json\n{"kind": "feature", "title": "Dark mode", "body": "## Goal\\nx", "labels": ["feature"]}\n```')
    with stub, patch("builtins.input", lambda _: "no"):
        await run.main_async(["draft_issue", "me", "app", "add a dark theme"])
    assert app.issues == {}
    with stub, patch("builtins.input", lambda _: "YES"):
        await run.main_async(["draft_issue", "me", "app", "add a dark theme"])
    assert app.issues[1]["title"] == "Dark mode" and app.issues[1]["labels"][0]["name"] == "feature"
    capsys.readouterr()


# ---------------------------------------------------------------------------
# Pull requests
# ---------------------------------------------------------------------------
async def test_pr_lifecycle(github, mcp, app):
    app.heads["feature"] = {**app.files, "app.py": "print('hello')\n", "new.py": "x = 1\n"}
    pr = await call(mcp, "create_pr", owner="me", repo="app", title="Say hello", head="feature")
    assert (pr.number, pr.base, pr.head) == (1, "main", "feature")
    assert [p.number for p in await call(mcp, "list_prs", owner="me", repo="app", head="feature")] == [1]
    assert await call(mcp, "list_prs", owner="me", repo="app", base="dev") == []

    await call(mcp, "request_reviewers", owner="me", repo="app", number=1, reviewers="bob")
    details = await call(mcp, "get_pr", owner="me", repo="app", number=1)
    assert {f.filename: f.status for f in details.files} == {"app.py": "modified", "new.py": "added"}
    assert details.requested_reviewers == ["bob"] and details.review_status == "review required"

    await call(mcp, "create_review", owner="me", repo="app", number=1, event="APPROVE", body="LGTM")
    assert [r.state for r in await call(mcp, "list_reviews", owner="me", repo="app", number=1)] == ["APPROVED"]
    await call(mcp, "comment_pr", owner="me", repo="app", number=1, body="Thanks!")
    assert app.comments[1][0]["body"] == "Thanks!"

    assert (await call(mcp, "update_pr", owner="me", repo="app", number=1, title="Say hello nicely")).title == "Say hello nicely"
    assert (await call(mcp, "close_pr", owner="me", repo="app", number=1)).state == "closed"
    assert (await call(mcp, "reopen_pr", owner="me", repo="app", number=1)).state == "open"


def test_review_status():
    def r(user, state):
        return ReviewInfo(id=1, user=user, state=state)

    assert review_status([], []) == "no reviews"
    assert review_status([r("a", "APPROVED")], []) == "approved"
    assert review_status([r("a", "APPROVED"), r("b", "CHANGES_REQUESTED")], []) == "changes requested"
    # A later approval replaces the same reviewer's earlier change request; a comment does not
    assert review_status([r("a", "CHANGES_REQUESTED"), r("a", "APPROVED"), r("a", "COMMENTED")], []) == "approved"
    assert review_status([r("a", "COMMENTED")], []) == "commented"


async def test_create_review_validation_and_inline_fallback(github, mcp, app):
    github.add_pr(app, "feature")
    with pytest.raises(ValueError, match="needs a review text"):
        await call(mcp, "create_review", owner="me", repo="app", number=1, event="REQUEST_CHANGES")
    comments = json.dumps([{"path": "missing.py", "line": 3, "body": "typo"}])
    review = await call(mcp, "create_review", owner="me", repo="app", number=1, body="See below", comments=comments)
    # GitHub rejected the inline comment (422), so it went into the review text
    assert "missing.py" in review.body and "typo" in review.body
    assert app.reviews[1][-1]["comments"] == []


@pytest.fixture
def no_merge_delay(monkeypatch):
    monkeypatch.setattr(pulls, "MERGEABLE_POLL_DELAY", 0)


async def test_merge_pr_refuses_conflicts(github, mcp, app, no_merge_delay):
    github.add_pr(app, "feature", mergeable=False, mergeable_state="dirty")
    github.calls.clear()
    with pytest.raises(ValueError, match="merge conflicts with 'main'"):
        await call(mcp, "merge_pr", owner="me", repo="app", number=1, confirm=True)
    assert github.calls_to("PUT") == []


async def test_merge_pr_names_failing_required_checks(github, mcp, app, no_merge_delay):
    pr = github.add_pr(app, "feature", mergeable_state="blocked")
    app.check_runs[pr["head"]["sha"]] = [
        {"name": "tests", "status": "completed", "conclusion": "failure"},
        {"name": "lint", "status": "completed", "conclusion": "success"},
    ]
    with pytest.raises(ValueError, match="required checks are not passing: tests"):
        await call(mcp, "merge_pr", owner="me", repo="app", number=1, confirm=True)


async def test_merge_pr_other_refusals(github, mcp, app, no_merge_delay):
    github.add_pr(app, "draft-branch", draft=True)
    github.add_pr(app, "slow", mergeable=None)
    with pytest.raises(ValueError, match="is a draft"):
        await call(mcp, "merge_pr", owner="me", repo="app", number=1, confirm=True)
    with pytest.raises(ValueError, match="still checking"):
        await call(mcp, "merge_pr", owner="me", repo="app", number=2, confirm=True)


async def test_merge_pr_and_delete_branch(github, mcp, app, no_merge_delay):
    app.heads["feature"] = {**app.files, "new.py": "x = 1\n"}
    github.add_pr(app, "feature")
    result = await call(mcp, "merge_pr", owner="me", repo="app", number=1, method="squash",
                        delete_branch_after=True, confirm=True)
    assert result["status"] == "merged" and result["branch_deleted"] == "feature"
    assert "new.py" in app.files and "feature" not in app.heads
    assert github.calls_to("PUT", "/merge")[0][2]["merge_method"] == "squash"
    with pytest.raises(ValueError, match="already merged"):
        await call(mcp, "merge_pr", owner="me", repo="app", number=1, confirm=True)


async def test_merge_pr_keeps_protected_head_branch(github, mcp, app, no_merge_delay):
    github.add_pr(app, "release")
    app.protection["release"] = {}
    result = await call(mcp, "merge_pr", owner="me", repo="app", number=1, delete_branch_after=True, confirm=True)
    assert "protected" in result["branch_deleted"] and "release" in app.heads


def test_diff_context_caps_and_hides_secrets(monkeypatch):
    monkeypatch.setattr(pulls, "MAX_DIFF_CHARS", 300)
    files = [
        {"filename": "a.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "+x = 1"},
        {"filename": ".env", "status": "added", "additions": 1, "deletions": 0, "patch": "+TOKEN=abc123"},
        {"filename": "big.py", "status": "added", "additions": 900, "deletions": 0, "patch": "+y\n" * 900},
    ]
    text, truncated = diff_context(files, budget=300)
    assert "+x = 1" in text and "TOKEN=abc123" not in text and ".env (added, +1 -0) – content hidden" in text
    assert truncated and "big.py (added, +900 -0)" in text and len(text) < 1000


async def test_draft_pr_description(github, mcp, app):
    app.heads["feature"] = {**app.files, "app.py": "print('hello')\n"}
    app.commit_log.append({"sha": "abc", "commit": {"message": "feat: say hello\n\nlonger text"}})
    stub, prompts = llm_returns({"title": "feat: say hello", "summary": "Greets the user.",
                                 "changes": ["app.py prints hello"], "testing": ["python app.py"]})
    with stub:
        draft = await call(mcp, "draft_pr_description", owner="me", repo="app", head="feature")
    assert draft.base == "main" and draft.title == "feat: say hello" and draft.files_changed == 1
    assert "## Summary" in draft.body and "- app.py prints hello" in draft.body and "## Testing" in draft.body
    assert "+print('hello')" in prompts[0] and "feat: say hello" in prompts[0]
    assert app.pulls == {}

    pr = await execute(mcp, get_command("create_pr"), build_payload(get_command("create_pr"), draft.follow_up_args()))
    assert app.pulls[pr.number]["body"] == draft.body

    app.heads["same"] = dict(app.files)
    with pytest.raises(ValueError, match="no file changes"):
        await call(mcp, "draft_pr_description", owner="me", repo="app", head="same")


async def test_review_pr_findings_and_posting(github, mcp, app):
    app.heads["feature"] = {**app.files, "app.py": "import os\nos.system(input())\n"}
    github.add_pr(app, "feature")
    stub, prompts = llm_returns({"summary": "One security problem.", "findings": [
        {"file": "app.py", "line": 2, "severity": "HIGH", "comment": "Shell injection"},
        {"file": "elsewhere.py", "line": 1, "severity": "low", "comment": "not in this PR"},
        {"file": "app.py", "line": None, "severity": "odd", "comment": "No tests"},
    ]})
    with stub:
        review = await call(mcp, "review_pr", owner="me", repo="app", number=1)
    assert [(f.file, f.line, f.severity) for f in review.findings] == [("app.py", 2, "high"), ("app.py", None, "medium")]
    assert "os.system(input())" in prompts[0]
    assert app.reviews[1] == []  # nothing posted yet

    args = review.follow_up_args()
    assert args["comments"] == [{"path": "app.py", "line": 2, "body": "**high**: Shell injection"}]
    assert "No tests" in args["body"]
    await execute(mcp, get_command("create_review"), build_payload(get_command("create_review"), args))
    assert app.reviews[1][0]["state"] == "COMMENTED" and app.reviews[1][0]["comments"][0]["line"] == 2


async def test_cli_issue_and_pr_commands(github, monkeypatch, app, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    await run.main_async(["create_issue", "me", "app", "First bug", "labels=bug,ui"])
    await run.main_async(["list_issues", "me", "app", "label=ui"])
    out = capsys.readouterr().out
    assert '"title": "First bug"' in out and app.issues[1]["labels"][1]["name"] == "ui"
    github.add_pr(app, "feature")
    await run.main_async(["create_review", "me", "app", "2", "event=COMMENT", 'comments=[{"path": "README.md", "body": "x"}]'])
    assert app.reviews[2][0]["comments"] == [{"path": "README.md", "body": "x", "subject_type": "file"}]
    capsys.readouterr()
