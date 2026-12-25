"""gitauto in a real temporary folder: real git, a local bare repository instead of github.com, the fake API."""
import subprocess
from pathlib import Path

import pytest

from src import here


def sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def project(github, monkeypatch, tmp_path):
    """An un-versioned project folder; https://github.com/me/* is served from tmp_path/hub."""
    hub = tmp_path / "hub"
    hub.mkdir()
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[user]\n\tname = T\n\temail = t@example.com\n[url "{hub.as_posix()}/"]\n'
        "\tinsteadOf = https://github.com/me/\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    folder = tmp_path / "My App (1)"
    folder.mkdir()
    (folder / "app.py").write_text("print(1)\n")
    monkeypatch.chdir(folder)
    return folder


def bare(project, name):
    path = project.parent / "hub" / f"{name}.git"
    sh(project.parent, "init", "--bare", "-b", "main", str(path))
    return path


async def published(project):
    path = bare(project, "app")
    await here.dispatch(["push", "first", "--name", "app", "-y"])
    return path


async def test_first_push_creates_a_private_repo_and_skips_secrets(project, github, capsys):
    (project / ".env").write_text("KEY=1")
    (project / "firebase-adminsdk-x.json").write_text("{}")
    (project / "node_modules").mkdir()
    (project / "node_modules" / "x.js").write_text("x")
    remote = await published(project)
    assert github.repos["app"].private is True
    assert sh(remote, "ls-tree", "-r", "--name-only", "main").splitlines() == [".gitignore", "app.py"]
    assert "firebase-adminsdk-x.json" in capsys.readouterr().out
    # The login is not left behind in the project
    assert "dummy" not in (project / ".git" / "config").read_text()

    (project / "app.py").write_text("print(2)\n")
    await here.dispatch(["push", "second"])
    assert sh(remote, "log", "--format=%s", "main").splitlines() == ["second", "first"]


async def test_first_push_asks_and_can_be_cancelled(project, github, monkeypatch):
    answers = iter(["", "public", "n"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    await here.dispatch(["push"])
    assert github.repos == {} and not (project / ".git").exists()


async def test_name_taken_is_explained(project, github):
    github.add_repo("app")
    with pytest.raises(here.HereError, match="gitauto link"):
        await here.dispatch(["push", "--name", "app", "-y"])


async def test_pull_clones_updates_and_reports_conflicts(project, github, monkeypatch, tmp_path):
    await published(project)
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    await here.dispatch(["pull", "me/app"])  # empty folder: straight into it
    (other / "app.py").write_text("print('other')\n")
    await here.dispatch(["push", "other"])

    monkeypatch.chdir(project)
    await here.dispatch(["pull"])
    assert (project / "app.py").read_text() == "print('other')\n"

    (project / "app.py").write_text("print('mine')\n")
    await here.dispatch(["push", "mine"])
    monkeypatch.chdir(other)
    (other / "app.py").write_text("print('clash')\n")
    with pytest.raises(here.HereError, match="gitauto pull"):
        await here.dispatch(["push", "clash"])
    with pytest.raises(here.HereError, match="same lines in: app.py"):
        await here.dispatch(["pull"])


async def test_invite_team_and_registry_commands_use_the_folder(project, github, capsys):
    await published(project)
    await here.dispatch(["invite", "@ali", "sara", "-p", "pull"])
    await here.dispatch(["team"])
    out = capsys.readouterr().out
    assert "Invited ali to me/app (pull)" in out and "sara (" in out
    await here.dispatch(["create_issue", "Fix login"])
    assert "Fix login" in str(github.repos["app"].issues)
    github.add_repo("elsewhere")
    capsys.readouterr()
    await here.dispatch(["get_repo", "owner=me", "repo=elsewhere"])
    assert '"elsewhere"' in capsys.readouterr().out


async def test_unconnected_folder_and_link(project, github):
    with pytest.raises(here.HereError, match="not connected"):
        await here.dispatch(["invite", "ali"])
    github.add_repo("app")
    await here.dispatch(["link", "https://github.com/me/app"])
    assert here.current_folder().linked


async def test_unlink_keeps_the_work_and_allows_another_repository(project, github):
    await published(project)
    github.add_repo("other")
    with pytest.raises(here.HereError, match="gitauto unlink"):
        await here.dispatch(["link", "me/other"])
    commit = sh(project, "rev-parse", "HEAD")
    await here.dispatch(["unlink"])
    assert here.current_folder().remote is None and "app" in github.repos
    assert sh(project, "rev-parse", "HEAD") == commit and (project / "app.py").exists()
    with pytest.raises(here.HereError, match="not connected"):
        await here.dispatch(["unlink"])
    other = bare(project, "other")
    await here.dispatch(["link", "me/other"])
    await here.dispatch(["push"])
    assert sh(other, "rev-parse", "main") == commit


async def test_menu_runs_commands_and_survives_errors(project, github, monkeypatch, capsys):
    answers = iter(["4", "99", "3", "ali", "nonsense", "8", "0"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    await here.menu()
    out = capsys.readouterr().out
    assert "not connected" in out and "Choose a number" in out and "Folder:" in out


def test_stray_repo_in_a_broad_folder_is_ignored(project, monkeypatch):
    sh(project.parent, "init")
    monkeypatch.setattr(here.Path, "home", lambda: project.parent)
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES")
    assert here.current_folder() == here.Folder(project.resolve(), False)
    assert here.too_broad(Path(project.anchor)) and here.too_broad(project.parent.resolve())


@pytest.mark.parametrize("text", ["me/a.b", "https://github.com/me/a.b.git", "git@github.com:me/a.b.git",
                                  "https://user@github.com/me/a.b/"])
def test_parse_repo(text):
    assert here.parse_repo(text) == ("me", "a.b")


def test_parse_repo_rejects_other_text():
    with pytest.raises(here.HereError):
        here.parse_repo("https://gitlab.com/me/app")


def test_split_line_keeps_windows_paths():
    assert here.split_line(r'upload_file "C:\my docs\a.txt"') == ["upload_file", r"C:\my docs\a.txt"]
