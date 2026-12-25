"""Phase 6 – the multi-step agent: plans, references, reviews, retries, verification, memory."""
import json
from unittest.mock import patch

import pytest

from src import action_log
from src.agent import GroqAgent, Plan, Step, plan_from_json, resolve


class ScriptedUI:
    """Answers the agent's questions from scripts and records everything it was shown."""

    def __init__(self, answers=(), decisions=(), preview=True, confirm=True):
        self.answers, self.decisions = list(answers), list(decisions)
        self.preview_answer, self.confirm_answer = preview, confirm
        self.asked, self.said, self.plans, self.previews, self.confirms, self.progress_log = [], [], [], [], [], []

    def say(self, text):
        self.said.append(text)

    def ask(self, question, secret=False):
        self.asked.append((question, secret))
        return self.answers.pop(0) if self.answers else ""

    def review_plan(self, plan, text):
        self.plans.append(text)
        return self.decisions.pop(0) if self.decisions else "approve"

    def preview_text(self, title, text):
        self.previews.append((title, text))
        return self.preview_answer

    def confirm(self, message):
        self.confirms.append(message)
        return self.confirm_answer

    def progress(self, index, step):
        self.progress_log.append((index, step.tool, step.status))


class FakeLLM:
    """Plans come from a script; anything else the code asks the LLM (README text, drafts) gets *other*."""

    def __init__(self, *plans, other="# Todo app\n\nA small todo list.\n"):
        self.plans, self.other = [p if isinstance(p, str) else json.dumps(p) for p in plans], other
        self.plan_prompts = []  # (system, user) of every planning call

    def __call__(self, system, user, *args, **kwargs):
        if "plan of tool calls" in system:
            self.plan_prompts.append((system, user))
            return self.plans.pop(0)
        return self.other if isinstance(self.other, str) else json.dumps(self.other)


@pytest.fixture
def make_agent(github):
    agents = []

    def make(ui):
        agent = GroqAgent(token="dummy", ui=ui)

        async def no_sleep(_):
            return None

        agent._sleep = no_sleep
        agents.append(agent)
        return agent

    yield make


async def run(agent, request, llm):
    with patch("src.llm.chat", llm):
        return await agent.handle(request)


def step_statuses(ui):
    final = {}
    for index, tool, status in ui.progress_log:
        final[index] = (tool, status)
    return [final[i] for i in sorted(final)]


# ---------------------------------------------------------------------------
# Plans and references
# ---------------------------------------------------------------------------
def test_plan_from_json_accepts_old_and_new_shapes():
    plan = plan_from_json({"tool": "get_repo", "args": {"repo": "a", "confirm": True}})
    assert [(s.tool, s.args) for s in plan.steps] == [("get_repo", {"repo": "a"})]  # confirm dropped
    plan = plan_from_json({"summary": "s", "steps": [{"tool": "a", "args": {}}, {"tool": "b"}]})
    assert [s.tool for s in plan.steps] == ["a", "b"] and plan.summary == "s"
    assert plan_from_json({"question": "Which repo?"}).question == "Which repo?"


def test_resolve_references():
    results = {1: {"repo": {"name": "todo", "owner": "me"}, "files": ["a", "b"]}, 2: {"number": 7}}
    assert resolve("{{step1.repo.name}}", results) == "todo"
    assert resolve("{{ step2.number }}", results) == 7  # a whole reference keeps its type
    assert resolve("Fixes #{{step2.number}} in {{step1.repo.owner}}/{{step1.repo.name}}", results) == "Fixes #7 in me/todo"
    assert resolve({"x": ["{{step1.files.1}}"]}, results) == {"x": ["b"]}
    with pytest.raises(ValueError, match="step 3, which has not run"):
        resolve("{{step3.x}}", results)
    with pytest.raises(ValueError, match="no 'repo.nope'"):
        resolve("{{step1.repo.nope}}", results)


def test_system_prompt_lists_tools_from_registry():
    prompt = GroqAgent.system_prompt("Last repository: me/x")
    assert "- delete_repo(owner, repo) [destructive]: Delete a repository permanently" in prompt
    assert "- bulk_archive(<repos>) [destructive] [previews first]:" in prompt
    assert "- list_repos(visibility?:all|public|private, limit?:int):" in prompt
    assert "confirm" not in prompt.split("Rules:")[0]  # the LLM never sets confirm
    assert "{{stepN.field}}" in prompt and "Last repository: me/x" in prompt


# ---------------------------------------------------------------------------
# Running plans
# ---------------------------------------------------------------------------
async def test_multi_step_plan_runs_in_order_and_uses_earlier_results(github, make_agent):
    ui = ScriptedUI()
    agent = make_agent(ui)
    llm = FakeLLM({"summary": "New todo app", "steps": [
        {"tool": "create_repo", "args": {"name": "todo-app", "gitignore_template": "Python", "license_template": "mit",
                                         "readme_prompt": "A todo list app"}},
        {"tool": "add_workflow", "args": {"repo": "{{step1.repo.name}}", "template": "python-ci"}},
        {"tool": "create_issue", "args": {"repo": "{{step1.repo.name}}", "title": "Build the login page"}},
    ]})
    report = await run(agent, "create repo todo-app with Python gitignore, MIT license, AI README, python CI, "
                              "and open an issue for the login page", llm)

    repo = github.repos["todo-app"]
    assert set(repo.files) == {"README.md", ".gitignore", "LICENSE", ".github/workflows/python-ci.yml"}
    assert repo.files["README.md"].startswith("# Todo app") and repo.issues[1]["title"] == "Build the login page"
    assert report["done"] == ["1. create_repo", "2. add_workflow", "3. create_issue"] and report["not_done"] == []
    assert step_statuses(ui) == [("create_repo", "done"), ("add_workflow", "done"), ("create_issue", "done")]
    # Plan shown before anything ran, with the logged-in user as default owner
    assert "owner=me" in ui.plans[0] and "3. create_issue" in ui.plans[0]
    first_write = next(i for i, c in enumerate(github.calls) if c[0] != "GET")
    assert github.calls[first_write][1] == "/user/repos"
    # Each step was read back from GitHub
    assert ("GET", "/repos/me/todo-app/issues/1", None) in github.calls


async def test_plan_stops_at_failed_step_and_reports(github, make_agent):
    github.add_repo("app", {"a.py": "x"})
    ui = ScriptedUI()
    agent = make_agent(ui)
    llm = FakeLLM({"steps": [
        {"tool": "create_branch", "args": {"repo": "app", "name": "dev"}},
        {"tool": "create_branch", "args": {"repo": "missing-repo", "name": "dev"}},
        {"tool": "create_issue", "args": {"repo": "app", "title": "never created"}},
    ]})
    report = await run(agent, "branches", llm)
    assert step_statuses(ui) == [("create_branch", "done"), ("create_branch", "failed")]
    assert report["done"] == ["1. create_branch"]
    assert report["not_done"][0].startswith("2. create_branch (failed: GitHub API error 404")
    assert report["not_done"][1] == "3. create_issue (skipped)"
    assert github.repos["app"].issues == {} and "Not done" in ui.said[-1]


async def test_temporary_errors_are_retried(github, make_agent):
    github.add_repo("app", {"a.py": "x"})
    github.put_failures = [502, 503]
    ui = ScriptedUI()
    agent = make_agent(ui)
    await run(agent, "write", FakeLLM({"tool": "write_file", "args": {"repo": "app", "path": "n.txt", "content": "hi"}}))
    assert github.repos["app"].files["n.txt"] == "hi" and step_statuses(ui) == [("write_file", "done")]

    github.put_failures = [422]  # not temporary: no retry
    await run(agent, "write", FakeLLM({"tool": "write_file", "args": {"repo": "app", "path": "m.txt", "content": "x"}}))
    assert "m.txt" not in github.repos["app"].files and step_statuses(ui)[-1] == ("write_file", "failed")


async def test_missing_repo_is_asked_not_guessed(github, make_agent):
    github.add_repo("app", {"a.py": "x"})
    ui = ScriptedUI(answers=["app"])
    agent = make_agent(ui)
    await run(agent, "add a dev branch", FakeLLM({"tool": "create_branch", "args": {"name": "dev"}}))
    assert "repo" in ui.asked[0][0] and "dev" in github.repos["app"].heads


async def test_llm_question_is_answered_then_planned(github, make_agent):
    github.add_repo("app", {"a.py": "x"})
    ui = ScriptedUI(answers=["the app repo"])
    agent = make_agent(ui)
    llm = FakeLLM({"question": "Which repository?"}, {"tool": "create_branch", "args": {"repo": "app", "name": "dev"}})
    await run(agent, "add a dev branch", llm)
    assert ui.asked[0][0] == "Which repository?" and "Answer: the app repo" in llm.plan_prompts[1][1]
    assert "dev" in github.repos["app"].heads


async def test_session_memory_refers_to_last_repo(github, make_agent):
    ui = ScriptedUI()
    agent = make_agent(ui)
    await run(agent, "create repo todo-app", FakeLLM({"tool": "create_repo", "args": {"name": "todo-app"}}))
    llm = FakeLLM({"tool": "create_branch", "args": {"repo": "todo-app", "name": "dev"}})
    await run(agent, "now add a dev branch to it", llm)
    system = llm.plan_prompts[0][0]
    assert "Last repository: me/todo-app" in system and "'create repo todo-app': done 1. create_repo" in system
    assert "dev" in github.repos["todo-app"].heads


async def test_plan_can_be_edited_or_cancelled(github, make_agent):
    github.add_repo("app", {"a.py": "x"})
    ui = ScriptedUI(decisions=["also add a staging branch", "approve"])
    agent = make_agent(ui)
    llm = FakeLLM({"tool": "create_branch", "args": {"repo": "app", "name": "dev"}},
                  {"steps": [{"tool": "create_branch", "args": {"repo": "app", "name": "dev"}},
                             {"tool": "create_branch", "args": {"repo": "app", "name": "staging"}}]})
    await run(agent, "add a dev branch", llm)
    assert "Change the plan: also add a staging branch" in llm.plan_prompts[1][1]
    assert {"dev", "staging"} <= set(github.repos["app"].heads)

    ui.decisions = ["cancel"]
    github.calls.clear()
    assert await run(agent, "x", FakeLLM({"tool": "create_branch", "args": {"repo": "app", "name": "x"}})) is None
    assert github.writes() == [] and "cancelled" in ui.said[-1]


async def test_generated_text_is_previewed_before_writing(github, make_agent):
    github.add_repo("app", {"a.py": "x"})
    ui = ScriptedUI(preview=False)
    agent = make_agent(ui)
    plan = {"steps": [
        {"tool": "draft_issue", "args": {"repo": "app", "description": "login broken"}},
        {"tool": "create_issue", "args": {"repo": "app", "title": "{{step1.title}}", "body": "{{step1.body}}"}},
    ]}
    draft = {"kind": "bug", "title": "Login fails", "body": "## Steps to reproduce\n1. Log in", "labels": []}
    report = await run(agent, "draft and file an issue", FakeLLM(plan, other=draft))
    assert [t for t, _ in ui.previews] == ["create_issue → title"]  # declined at the first preview
    assert github.repos["app"].issues == {} and report["not_done"][0] == "2. create_issue (cancelled: you declined the preview)"

    ui.preview_answer = True
    await run(agent, "draft and file an issue", FakeLLM(plan, other=draft))
    assert ("create_issue → body", "## Steps to reproduce\n1. Log in") in ui.previews
    assert github.repos["app"].issues[1]["title"] == "Login fails"


async def test_destructive_step_needs_yes(github, make_agent):
    app = github.add_repo("app", {"a.py": "x"})
    app.heads["old"] = {}
    ui = ScriptedUI(confirm=False)
    agent = make_agent(ui)
    plan = {"tool": "delete_branch", "args": {"repo": "app", "name": "old", "confirm": True}}
    await run(agent, "delete old", FakeLLM(plan))
    assert "old" in app.heads and ui.confirms == ["Delete branch 'old' of me/app"]
    ui.confirm_answer = True
    await run(agent, "delete old", FakeLLM(plan))
    assert "old" not in app.heads and step_statuses(ui)[-1] == ("delete_branch", "done")


async def test_bulk_step_previews_then_confirms(github, make_agent):
    github.add_repo("a", {"x": "1"})
    github.add_repo("b", {"x": "1"})
    ui = ScriptedUI()
    agent = make_agent(ui)
    await run(agent, "labels everywhere", FakeLLM({"tool": "bulk_apply_labels", "args": {"all_repos": True}}))
    assert any("Preview of step 1" in s and "me/a: would change" in s for s in ui.said)
    assert ui.confirms[0].endswith("me/a, me/b")
    assert len(github.repos["b"].labels) == 9


async def test_secret_values_are_asked_locally_and_never_shown(github, make_agent):
    app = github.add_repo("app", {"a.py": "x"})
    ui = ScriptedUI(answers=["sup3r-secret"])
    agent = make_agent(ui)
    await run(agent, "set the PYPI token secret", FakeLLM({"tool": "set_repo_secret", "args": {"repo": "app", "name": "PYPI_TOKEN"}}))
    assert ui.asked[0][1] is True  # asked as a hidden input
    assert github.decrypt_secret(app, "PYPI_TOKEN") == "sup3r-secret"
    shown = "\n".join(ui.plans + ui.said + [str(p) for p in ui.progress_log])
    assert "sup3r-secret" not in shown and "value=***" in ui.plans[0]
    assert "sup3r-secret" not in action_log.LOG_PATH.read_text(encoding="utf-8")


async def test_invalid_arguments_are_reported_before_running(github, make_agent):
    ui = ScriptedUI()
    agent = make_agent(ui)
    await run(agent, "list", FakeLLM({"tool": "list_repos", "args": {"visibility": "secret"}}))
    assert "Invalid arguments for list_repos" in ui.said[-1] and ui.plans == []


def test_plan_text_marks_destructive_and_preview_steps():
    agent = GroqAgent.__new__(GroqAgent)
    text = agent.plan_text(Plan(steps=[Step("delete_repo", {"owner": "me", "repo": "x"}),
                                       Step("bulk_archive", {"all_repos": True})]))
    assert "[destructive – asks YES]" in text and "[preview first]" in text
