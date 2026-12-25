"""The gitauto prompt with a scripted LLM, real git and the fake GitHub."""
import json
from types import SimpleNamespace

import httpx
import pytest

from src import chat, github_auth, here, ui
from tests.test_here import bare, project, published, sh  # noqa: F401 – project is a fixture


def says(text):
    return SimpleNamespace(content=text, tool_calls=None)


def calls(name, /, **args):
    function = SimpleNamespace(name=name, arguments=json.dumps(args))
    return SimpleNamespace(content=None, tool_calls=[SimpleNamespace(id="c1", function=function)])


def scripted(*replies):
    left = list(replies)
    return chat.Chat(ask_llm=lambda messages, tools: (left.pop(0), chat.llm.active_model()))


def tool_results(session):
    return [m["content"] for m in session.history if m["role"] == "tool"]


@pytest.fixture(autouse=True)
def _reset_quiet(monkeypatch):
    monkeypatch.setattr(here, "quiet", False)


@pytest.fixture
def answer(monkeypatch):
    def set_answers(*answers):
        left = iter(answers)
        monkeypatch.setattr("builtins.input", lambda _="": next(left))
    set_answers()  # any unexpected question fails the test
    return set_answers


async def test_push_then_invite_in_one_request(project, github, answer, capsys):  # noqa: F811
    remote = bare(project, "app")
    answer("y", "y")
    session = scripted(calls("push", message="first", name="app"), calls("invite", usernames=["ali"]), says("Ho gaya."))
    assert await session.handle("push karo aur ali ko add karo")
    assert github.repos["app"].private and sh(remote, "log", "--format=%s", "main") == "first"
    assert "Invited ali" in tool_results(session)[1]
    assert "Ho gaya." in capsys.readouterr().out


async def test_declined_change_does_nothing(project, github, answer):  # noqa: F811
    answer("n")
    # Asked once: a second push from the LLM would need an answer that is not there
    session = scripted(calls("push", message="x"), calls("push", message="again"))
    await session.handle("push")
    assert len(tool_results(session)) == 1
    assert github.repos == {} and not (project / ".git").exists()
    assert "DECLINED" in tool_results(session)[0]


async def test_destructive_needs_typed_yes_even_if_the_llm_confirms(project, github, answer):  # noqa: F811
    await published(project)
    answer("y")
    session = scripted(calls("github", command="delete_repo", args={"confirm": True, "yes": True}), says("ok"))
    await session.handle("delete it")
    assert "app" in github.repos
    answer("YES")
    session = scripted(calls("github", command="delete_repo"), says("ok"))
    await session.handle("delete it")
    assert "app" not in github.repos


async def test_reads_run_without_asking_and_errors_reach_the_llm(project, github, answer):  # noqa: F811
    await published(project)
    session = scripted(calls("github", command="list_issues"), calls("github", command="get_issue", args={}),
                       calls("nope"), calls("status"), calls("team", bad=1), says("ok"))
    assert await session.handle("issues?")
    results = tool_results(session)
    assert results[0].endswith("[]") and "number" in results[1] and "unknown tool" in results[2]
    assert "Remote: https://github.com/me/app" in results[3] and results[4].startswith("ERROR")


async def test_account_question_only_reads(project, github, answer):  # noqa: F811
    session = scripted(calls("account"), says("ok"))
    assert await session.handle("kis github se connect ho?")
    result = tool_results(session)[0]
    assert "as: me" in result and "no GitHub repository yet" in result
    assert github.repos == {} and not (project / ".git").exists()


async def test_secrets_never_reach_the_llm(project, github, answer, monkeypatch, tmp_path):  # noqa: F811
    await published(project)
    (project / ".env").write_text("KEY=hunter2")
    (project / "server.key").write_text("hunter2")
    sh(project, "add", "-f", "server.key")
    (tmp_path / "outside.txt").write_text("hunter2")
    monkeypatch.setattr("getpass.getpass", lambda _: "hunter2")
    answer("y")
    session = scripted(
        calls("read_local_file", path=".env"), calls("read_local_file", path="../outside.txt"),
        calls("read_local_file", path=".git/config"), calls("diff"),
        calls("github", command="set_repo_secret", args={"name": "TOKEN", "value": "made up"}),
        calls("read_local_file", path="app.py"), says("ok"))
    await session.handle("read everything")
    assert "hunter2" not in json.dumps(session.history)
    assert "print(1)" in tool_results(session)[-1]
    assert "TOKEN" in github.repos["app"].secrets


async def test_clone_moves_the_session_into_the_project(project, github, answer, monkeypatch, tmp_path):  # noqa: F811
    await published(project)
    answer("y")
    session = scripted(calls("clone", repo="me/app"), says("ok"))
    await session.handle("clone")
    folder = here.current_folder()
    assert folder.root == (project / "app").resolve() and folder.repo == "app"


async def test_history_stays_small_and_starts_with_a_request(project, github):  # noqa: F811
    session = scripted()
    for i in range(30):
        session.history += [{"role": "user", "content": f"q{i}"},
                            {"role": "tool", "tool_call_id": "c", "content": "x" * 3000}]
    messages = session._messages()
    assert messages[0]["role"] == "system" and messages[1]["role"] == "user"
    assert len(json.dumps(messages[1:])) < chat.MAX_HISTORY_CHARS + 500
    # Fixed part of every call: must leave room in Groq's 8,000 tokens a minute (about 4 characters each)
    assert len(messages[0]["content"]) + len(json.dumps(chat.TOOLS)) < 12_000


async def test_llm_errors_are_explained(project, github, capsys):  # noqa: F811
    def bad_key(messages, tools):
        raise chat.llm.AIError("key", "groq", "no", 401)

    session = chat.Chat(ask_llm=bad_key)
    assert not await session.handle("hi")
    assert "/key" in capsys.readouterr().out and session.history == []


async def test_prompt_asks_for_the_key_once(project, github, answer, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr("getpass.getpass", lambda _: "wrong")
    answer("/exit")
    await chat.interactive()
    assert "not a Groq key" in capsys.readouterr().out and not chat.has_key()
    monkeypatch.setattr("getpass.getpass", lambda _: "gsk_test")
    answer("/help", "/exit")
    await chat.interactive()
    assert github_auth._setting("GROQ_API_KEY") == "gsk_test"


async def test_a_failed_push_tells_the_user_and_the_llm_why(project, github, answer, monkeypatch, capsys):  # noqa: F811
    remote = await published(project)
    remote.rename(remote.with_name("gone"))
    monkeypatch.setattr(here, "quiet", True)
    answer("y")
    session = scripted(calls("push", message="x"), says("ok"))
    await session.handle("push")
    assert "Upload failed" in tool_results(session)[0]
    assert "does not" in capsys.readouterr().out


async def test_words_go_to_the_ai_and_commands_do_not(project, github, monkeypatch, capsys):  # noqa: F811
    seen = []

    async def fake(text):
        seen.append(text)

    monkeypatch.setattr(chat, "one_request", fake)
    await here.dispatch(["is folder ko push karo"])
    await here.dispatch(["ali", "ko", "invite", "karo"])
    await here.dispatch(["status"])
    with pytest.raises(SystemExit):
        await here.dispatch(["psuh"])
    assert seen == ["is folder ko push karo", "ali ko invite karo"]
    assert here.LOCAL_COMMANDS == set(here.build_parser()._subparsers._group_actions[0].choices)


async def test_rename_moves_the_folder_along_and_file_changes_ask_for_a_pull(project, github, answer):  # noqa: F811
    await published(project)
    github.repos["app"].files["LICENSE"] = "MIT"
    answer("YES", "y")
    session = scripted(calls("github", command="delete_file", args={"path": "LICENSE"}),
                       calls("github", command="update_repo", args={"new_name": "better"}), says("ok"))
    await session.handle("remove the license and rename")
    assert "LICENSE" not in github.repos.get("better", github.repos.get("app")).files
    assert "Call pull next" in tool_results(session)[0]


async def test_refresh_link_uses_the_new_name(project, github, monkeypatch):  # noqa: F811
    await published(project)

    async def renamed(name, data):
        return SimpleNamespace(owner="me", name="better")

    monkeypatch.setattr(here, "call", renamed)
    await here.refresh_link()
    assert here.current_folder().repo == "better"


@pytest.mark.parametrize("width, big", [(100, True), (40, False)])
def test_header_shows_the_name_big_when_it_fits(monkeypatch, capsys, width, big):
    monkeypatch.setattr(ui, "console", ui.Console(width=width))
    ui.header("C:/work/shop", "me/shop", "me", "m")
    out = capsys.readouterr().out
    assert ("██████╗" in out) is big and ("G I T A U T O" in out) is not big
    assert "project" in out and max(map(len, out.splitlines())) <= width


# ---------------------------------------------------------------------------
# Typed commands: no AI involved
# ---------------------------------------------------------------------------
async def typed(monkeypatch, *lines):
    """A session without a key; the lines answer the prompt and every question in order."""
    def no_ai(*_):
        raise AssertionError("the AI was called")

    monkeypatch.setattr(chat.llm, "chat_with_tools", no_ai)
    monkeypatch.setattr("getpass.getpass", lambda _: "")
    left = iter([*lines, "/exit"])
    monkeypatch.setattr("builtins.input", lambda _="": next(left))
    await chat.interactive()
    assert next(left, None) is None


async def test_whole_workflow_without_ai(project, github, monkeypatch, capsys):  # noqa: F811
    remote = bare(project, "app")
    await typed(monkeypatch, "/push", "app", "", "y", "/invite ali, sara permission=pull", "y", "/team",
                "/create_issue Fix login button labels=bug", "y", "/list_issues", "list_branches")
    out = capsys.readouterr().out
    assert github.repos["app"].private and sh(remote, "log", "--format=%s", "main") == "Initial commit"
    assert "Invited ali" in out and "sara" in out
    issue = next(iter(github.repos["app"].issues.values()))
    assert issue["title"] == "Fix login button"
    assert "1 found" in out and "commands only" in out


async def test_missing_values_are_asked_and_empty_cancels(project, github, monkeypatch, capsys):  # noqa: F811
    await published(project)
    await typed(monkeypatch, "/create_issue", "Asked title", "y", "/create_issue", "")
    assert [i["title"] for i in github.repos["app"].issues.values()] == ["Asked title"]
    assert "Not done" in capsys.readouterr().out


async def test_typed_destructive_and_dry_run(project, github, monkeypatch, capsys):  # noqa: F811
    await published(project)
    github.repos["app"].files["LICENSE"] = "MIT"
    await typed(monkeypatch, "/delete_file LICENSE --dry-run", "/delete_file LICENSE confirm=true", "y")
    assert "LICENSE" in github.repos["app"].files
    await typed(monkeypatch, "/delete_file LICENSE", "YES")
    assert "LICENSE" not in github.repos["app"].files
    assert "/pull brings it" in capsys.readouterr().out


async def test_sentences_without_ai_get_suggestions(project, github, monkeypatch, capsys):  # noqa: F811
    await typed(monkeypatch, "bhai yeh folder push kar do", "/nonsense", "/help create_pr", "/commands", "/help")
    out = capsys.readouterr().out
    assert "try /push" in out and "Unknown command" in out and "head=" in out
    for command in chat.COMMANDS:
        assert f"/{command.name}" in out
    assert github.repos == {}


async def test_ai_failure_points_to_commands(project, github, capsys):  # noqa: F811
    def offline(messages, tools):
        raise chat.llm.AIError("network", "groq", "x")

    assert not await chat.Chat(ask_llm=offline).handle("dost ko collaborator banao")
    out = capsys.readouterr().out
    assert "internet" in out and "/invite" in out


def test_typed_arguments():
    parse = lambda name, line: chat.parse_arguments(chat.get_command(name), here.split_line(line))  # noqa: E731
    assert parse("set_topics", "python api") == {"topics": "python,api"}
    assert parse("rename_branch", "old new") == {"old": "old", "new": "new"}
    assert parse("create_pr", 'title="My PR" dev base=main') == {"title": "My PR", "head": "dev", "base": "main"}
    assert parse("write_file", "a.txt x=1 y") == {"path": "a.txt", "content": "x=1 y"}
    with pytest.raises(ValueError, match="does not fit"):
        parse("list_issues", "what")


def test_every_command_is_offered_after_a_slash():
    offered = chat.all_commands()
    assert {f"/{c.name}" for c in chat.COMMANDS} <= set(offered)
    assert not {c.name for c in chat.COMMANDS} & (set(chat.LOCAL) | set(chat.SESSION))


async def test_no_internet_is_said_plainly(project, github, monkeypatch, capsys):  # noqa: F811
    await published(project)

    async def offline(self, *args, **kwargs):
        raise httpx.ConnectError("[Errno 11001] getaddrinfo failed")

    monkeypatch.setattr("src.github_client.GitHubClient.paginate", offline)
    await typed(monkeypatch, "/team")
    assert "Check your internet connection" in " ".join(capsys.readouterr().out.split())


def limited(retry_after, per="day"):
    return chat.llm.AIError("limit", "groq", f"Rate limit reached on requests per {per}", 429, retry_after)


async def test_repo_count_is_complete_and_shown_even_if_the_ai_stops(project, github, capsys):  # noqa: F811
    for i in range(45):
        github.add_repo(f"r{i:02}")
    replies = [calls("github", command="list_repos")]

    def ask(messages, tools):
        if not replies:
            raise limited(864)
        return replies.pop(0), chat.llm.active_model()

    session = chat.Chat(ask_llm=ask)
    assert not await session.handle("kitni repos hain?")
    assert tool_results(session)[0].startswith("45 items. Per owner: me: 45 (0 private)")
    out = capsys.readouterr().out
    assert "45 found" in out and "r44" in out


async def test_unlink_asks_first_by_ai_and_typed(project, github, answer):  # noqa: F811
    await published(project)
    answer("n")
    await scripted(calls("unlink")).handle("disconnect karo")
    assert here.current_folder().linked
    github.add_repo("other")
    answer("y", "y")
    session = scripted(calls("unlink"), calls("link", repo="me/other"), says("ok"))
    await session.handle("disconnect karke other se jordo")
    assert here.current_folder().repo == "other"
    answer("y")
    assert await chat.run_typed(session, "/unlink")
    assert here.current_folder().remote is None
