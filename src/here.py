"""``gitauto``: work on the project in the current folder from any terminal (no GUI).

    cd <project folder>
    gitauto                     prompt: say what you want in your own words (src/chat.py)
    gitauto menu                number menu, works without AI
    gitauto push "message"      upload the folder (creates the GitHub repository the first time)
    gitauto pull                get the latest changes
    gitauto invite <username>   invite a collaborator

Every registry command works too, without typing owner and repo: ``gitauto list_issues``.
"""
import argparse
import asyncio
import base64
import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src import run
from src.commands import build_payload, execute, field_specs, get_command
from src.console import describe_error, utf8_output
from src.github_auth import get_token, login
from src.mcp_server import MCPServer
from src.readme_generator import SAFE_ENV_TEMPLATES, SECRET_PATTERNS

GITHUB_URL = re.compile(
    r"^(?:https?://(?:[^@/]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)([\w.-]+)/([\w.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
SHORT_NAME = re.compile(r"^([\w.-]+)/([\w.-]+)$")
MAX_FILE_BYTES = 100 * 1024 * 1024  # GitHub rejects bigger files
# Written only when a new project has no .gitignore at all
DEFAULT_GITIGNORE = """\
.env
.env.*
!.env.example
node_modules/
.venv/
venv/
__pycache__/
*.pyc
.DS_Store
Thumbs.db
"""
LOCAL_COMMANDS = {"status", "push", "pull", "clone", "link", "unlink", "invite", "team", "menu"}
PERMISSIONS = ["pull", "triage", "push", "maintain", "admin"]


# The AI prompt has its own look: git's output is shown only when something fails
quiet = False


class HereError(Exception):
    """A problem the user can fix; the message says how."""


# ---------------------------------------------------------------------------
# The current folder
# ---------------------------------------------------------------------------
@dataclass
class Folder:
    root: Path
    has_git: bool
    owner: Optional[str] = None
    repo: Optional[str] = None
    remote: Optional[str] = None

    @property
    def linked(self) -> bool:
        return bool(self.owner and self.repo)


def too_broad(path: Path) -> bool:
    """A drive, the home folder or Desktop/Downloads/...: never one project, so never uploaded as one."""
    home = Path.home().resolve()
    return (path == home or path in home.parents or path == Path(path.anchor)
            or (path.parent == home and path.name.lower() in {"desktop", "documents", "downloads", "onedrive"}))


def parse_repo(text: str) -> Tuple[str, str]:
    match = GITHUB_URL.match(text.strip()) or SHORT_NAME.match(text.strip())
    if not match:
        raise HereError(f"'{text}' is not a GitHub repository. Use owner/repo or its https://github.com/... link.")
    return match[1], match[2]


def repo_url(owner: str, repo: str) -> str:
    return f"https://github.com/{owner}/{repo}.git"


def git(root: Path, *args: str, check: bool = True) -> str:
    """Run a quiet git command and return its output."""
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and done.returncode:
        raise HereError((done.stderr or done.stdout).strip() or f"git {args[0]} failed")
    return done.stdout.strip() if done.returncode == 0 else ""


def git_online(root: Path, *args: str) -> int:
    """Run push/pull/clone with git's own progress output.

    The login goes to git through the environment: not on the command line, not saved in the project.
    """
    env = dict(os.environ)
    token = get_token()
    if token:
        credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
        env[f"GIT_CONFIG_KEY_{count}"] = "http.https://github.com/.extraheader"
        env[f"GIT_CONFIG_VALUE_{count}"] = f"Authorization: Basic {credentials}"
        env["GIT_CONFIG_COUNT"] = str(count + 1)
    if quiet:
        done = subprocess.run(["git", *args], cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        if done.returncode:
            print((done.stderr or done.stdout).strip())
        return done.returncode
    sys.stdout.flush()
    return subprocess.run(["git", *args], cwd=root, env=env).returncode


def current_folder() -> Folder:
    if not shutil.which("git"):
        raise HereError("git is not installed. Get it from https://git-scm.com/downloads")
    here = Path.cwd().resolve()
    top = git(here, "rev-parse", "--show-toplevel", check=False)
    # A repository at C:\ or in the home folder is an accident, not this project
    if not top or too_broad(Path(top).resolve()):
        return Folder(here, False)
    root = Path(top).resolve()
    remote = git(root, "config", "--get", "remote.origin.url", check=False) or None
    match = GITHUB_URL.match(remote) if remote else None
    return Folder(root, True, match[1] if match else None, match[2] if match else None, remote)


def linked_folder() -> Folder:
    folder = current_folder()
    if not folder.linked:
        raise HereError(f"{folder.root} is not connected to a GitHub repository yet. "
                        "Run 'gitauto push' to create one, or 'gitauto link owner/repo' to use an existing one.")
    return folder


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
def server() -> MCPServer:
    try:
        return MCPServer(token=login())
    except RuntimeError as exc:
        raise HereError(str(exc)) from exc


async def call(name: str, data: Dict[str, Any]) -> Any:
    """Run one registry command (logged like in the other front ends)."""
    command = get_command(name)
    mcp = server()
    try:
        return await execute(mcp, command, build_payload(command, data))
    finally:
        await mcp.close()


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------
def looks_secret(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    return name not in SAFE_ENV_TEMPLATES and any(fnmatch.fnmatch(name, p) for p in SECRET_PATTERNS)


def stage(root: Path) -> List[str]:
    """Stage every change except new files that must not be uploaded; returns the staged paths."""
    new = [p for p in git(root, "ls-files", "-o", "--exclude-standard", "-z").split("\0") if p]
    nested = [p.rstrip("/") for p in new if p.endswith("/")]
    secret = [p for p in new if not p.endswith("/") and looks_secret(p)]
    big = [p for p in new if p not in secret and (root / p).is_file() and (root / p).stat().st_size > MAX_FILE_BYTES]
    for title, paths in (("may contain passwords or keys", secret), ("bigger than 100 MB, GitHub refuses them", big),
                         ("separate git projects", nested)):
        if paths:
            print(f"⚠️  Not uploaded ({title}): " + ", ".join(paths[:10])
                  + (f" and {len(paths) - 10} more" if len(paths) > 10 else ""))
    if secret:
        print("   If one of these is safe, run 'git add -f <file>' and push again.")
    git(root, "add", "-A", "--", ".", *(f":(exclude,literal){p}" for p in secret + big + nested))
    return [p for p in git(root, "diff", "--cached", "--name-only", "-z").split("\0") if p]


def commit(root: Path, message: str) -> None:
    files = stage(root)
    if files:
        git(root, "commit", "-m", message)
        print(f"📦 Saved {len(files)} changed file(s): {message}")


def has_commits(root: Path) -> bool:
    return bool(git(root, "rev-parse", "--verify", "-q", "HEAD", check=False))


def push_branch(folder: Folder) -> None:
    branch = git(folder.root, "branch", "--show-current")
    if not branch:
        raise HereError("You are not on a branch. Run 'git switch <branch>' first.")
    if git_online(folder.root, "push", "-u", "origin", branch):
        raise HereError("Upload failed (see git's message above). Your changes are saved locally. If GitHub has newer "
                        "changes, run 'gitauto pull' and then 'gitauto push'.")
    print(f"✅ Uploaded to https://github.com/{folder.owner}/{folder.repo} (branch {branch})")


def default_name(root: Path) -> str:
    return re.sub(r"[^\w.-]+", "-", root.name, flags=re.ASCII).strip("-.") or "project"


def yes(prompt: str) -> bool:
    return run.ask(prompt + " (y/n): ").strip().lower() in ("y", "yes")


async def do_push(args: argparse.Namespace) -> None:
    folder = current_folder()
    if folder.linked:
        if args.name or args.public or args.private:
            print("ℹ️  This folder already has a repository, so --name/--public/--private are ignored.")
        print(f"📁 {folder.root}  →  {folder.owner}/{folder.repo}")
        commit(folder.root, args.message or "Update project")
        if not has_commits(folder.root):
            raise HereError("There are no files to upload.")
        push_branch(folder)
        return
    if folder.remote:
        raise HereError(f"This folder's remote is not on GitHub: {folder.remote}. "
                        "To disconnect it: gitauto unlink")
    await publish(folder, args)


async def publish(folder: Folder, args: argparse.Namespace) -> None:
    """First upload: create the GitHub repository and push the folder into it."""
    root = folder.root
    if too_broad(root):
        raise HereError(f"{root} is not a project folder. 'cd' into your project first.")
    if not any(p.name != ".git" for p in root.iterdir()):
        raise HereError("This folder is empty, there is nothing to upload.")
    name = args.name or default_name(root)
    private = not args.public
    if not args.yes:
        print(f"📁 {root} has no GitHub repository yet.")
        name = args.name or run.ask(f"Repository name [{name}]: ").strip() or name
        if not (args.public or args.private):
            private = run.ask("Private or public? [private]: ").strip().lower() not in ("public", "pub")
        if not yes(f"Create {'private' if private else 'PUBLIC'} repository '{name}' and upload this folder?"):
            print("🚫 Cancelled.")
            return
    server_check = server()  # log in before touching the folder
    await server_check.close()
    if not folder.has_git:
        git(root, "init", "-b", "main")
    if not (root / ".gitignore").exists():
        (root / ".gitignore").write_text(DEFAULT_GITIGNORE, encoding="utf-8")
        print("📝 Added a .gitignore (skips .env, node_modules, .venv ...)")
    commit(root, args.message or "Initial commit")
    if not has_commits(root):
        raise HereError("There are no files to upload.")
    try:
        created = await call("create_repo", {"name": name, "private": private, "auto_init": False})
    except Exception as exc:
        if "already exists" in str(exc):
            raise HereError(f"You already have a repository called '{name}'. Choose another with --name, or connect "
                            f"this folder to it: gitauto link <your username>/{name}") from exc
        raise
    folder.owner, folder.repo = created.repo.owner, created.repo.name
    git(root, "remote", "add", "origin", repo_url(folder.owner, folder.repo))
    print(f"🆕 Created {folder.owner}/{folder.repo}")
    push_branch(folder)


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------
async def do_pull(args: argparse.Namespace) -> None:
    folder = current_folder()
    if not folder.has_git:
        if not args.repo:
            raise HereError("This folder is not a git project yet. Download one with: gitauto pull owner/repo")
        clone(folder.root, args.repo)
        return
    if args.repo and (not folder.linked or [p.lower() for p in parse_repo(args.repo)]
                      != [folder.owner.lower(), folder.repo.lower()]):
        raise HereError(f"This folder is already a different project ({folder.remote or 'no remote'}). "
                        "Go to another folder to download this repository.")
    if not folder.remote:
        linked_folder()  # explains how to connect it
    root = folder.root
    branch = git(root, "branch", "--show-current")
    if not branch:
        raise HereError("You are not on a branch. Run 'git switch <branch>' first.")
    print(f"📥 {folder.remote} ({branch})  →  {root}")
    if git_online(root, "pull", "--no-rebase", "--no-edit", "origin", branch):
        conflicts = git(root, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
        if conflicts:
            raise HereError("You and GitHub changed the same lines in: " + ", ".join(conflicts)
                            + "\n   Fix the <<<<<<< parts in these files, then run: git add <files> and git commit"
                              "\n   Or undo this pull with: git merge --abort")
        raise HereError("Pull failed (see git's message above). If it says local changes would be overwritten, "
                        "commit them first: git add <files>, then git commit -m \"my changes\"")
    print("✅ Up to date with GitHub.")


def clone(here: Path, text: str) -> Path:
    """Into this folder when it is empty, else into a new sub-folder; returns where it is."""
    owner, repo = parse_repo(text)
    empty = not any(here.iterdir())
    target = here if empty else here / repo
    if not empty and target.exists():
        raise HereError(f"{target} already exists.")
    if git_online(here, "clone", repo_url(owner, repo), "." if empty else repo):
        raise HereError("Download failed (see git's message above). Check the name and that you have access.")
    print(f"✅ Downloaded to {target}" + ("" if empty else f"\n   Next: cd \"{repo}\""))
    return target


async def do_clone(args: argparse.Namespace) -> None:
    clone(Path.cwd().resolve(), args.repo)


async def do_link(args: argparse.Namespace) -> None:
    folder = current_folder()
    if folder.remote:
        raise HereError(f"This folder is already connected to {folder.remote}. "
                        "Disconnect it first with: gitauto unlink")
    if too_broad(folder.root):
        raise HereError(f"{folder.root} is not a project folder. 'cd' into your project first.")
    owner, repo = parse_repo(args.repo)
    info = await call("get_repo", {"owner": owner, "repo": repo})  # must exist and be visible
    if not folder.has_git:
        git(folder.root, "init", "-b", info.default_branch)
    git(folder.root, "remote", "add", "origin", repo_url(info.owner, info.name))
    print(f"🔗 Connected {folder.root} to {info.owner}/{info.name}. Use 'gitauto pull' and 'gitauto push' now.")


async def do_unlink(args: argparse.Namespace) -> None:
    """Forget the remote only: files, commits and the repository on GitHub stay."""
    folder = current_folder()
    if not folder.remote:
        raise HereError(f"{folder.root} is not connected to a repository.")
    git(folder.root, "remote", "remove", "origin")
    name = f"{folder.owner}/{folder.repo}" if folder.linked else folder.remote
    print(f"✅ Disconnected {folder.root} from {name}. Your files, commits and the online repository are unchanged.\n"
          "   Connect another one with 'gitauto link owner/repo', or create a new one with 'gitauto push'.")


# ---------------------------------------------------------------------------
# Status and collaborators
# ---------------------------------------------------------------------------
async def refresh_link() -> None:
    """After a rename on GitHub, point this folder at the new name (a new repository could take the old one)."""
    folder = current_folder()
    if not folder.linked or not get_token():
        return
    try:
        info = await call("get_repo", {"owner": folder.owner, "repo": folder.repo})
    except Exception:
        return  # offline or no access: the command itself will explain
    if (info.owner.lower(), info.name.lower()) != (folder.owner.lower(), folder.repo.lower()):
        git(folder.root, "remote", "set-url", "origin", repo_url(info.owner, info.name))
        print(f"🔗 The repository is now called {info.owner}/{info.name}; this folder follows it.")


async def do_status(args: argparse.Namespace) -> None:
    folder = current_folder()
    print(f"📁 Folder: {folder.root}")
    print(f"🔗 GitHub: {f'{folder.owner}/{folder.repo}' if folder.linked else folder.remote or 'not connected yet'}")
    if folder.has_git:
        print(git(folder.root, "status", "--short", "--branch"))


async def do_invite(args: argparse.Namespace) -> None:
    folder = linked_folder()
    failed = False
    for user in (u.lstrip("@") for u in args.username):
        try:
            result = await call("add_collaborator", {"owner": folder.owner, "repo": folder.repo, "username": user,
                                                     "permission": args.permission})
        except HereError:
            raise
        except Exception as exc:
            failed = True
            print(f"❌ {user}: {describe_error(exc)}")
            continue
        if result["status"] == "invited":
            print(f"✉️  Invited {user} to {folder.owner}/{folder.repo} ({args.permission}). They must accept it.")
        else:
            print(f"✅ {user} already had access; permission is now {args.permission}.")
    if failed:
        raise HereError("Not everyone was invited (see above).")


async def do_team(args: argparse.Namespace) -> None:
    folder = linked_folder()
    where = {"owner": folder.owner, "repo": folder.repo}
    people = await call("list_collaborators", where)
    pending = await call("list_invitations", where)
    print(f"👥 {folder.owner}/{folder.repo}")
    for person in people:
        print(f"   {person.login} ({person.permission})")
    for invitation in pending:
        print(f"   {invitation.invitee} ({invitation.permission}, invitation not accepted yet)")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gitauto", description="Work on the project in the current folder. Without a command: a prompt "
                                    "where you say what you want in your own words.",
        epilog="All other commands work too, without owner and repo, e.g. 'gitauto list_issues' or "
               "'gitauto create_issue \"Fix login\"'. 'gitauto commands' lists them.",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    def add(name: str, func: Any, text: str) -> argparse.ArgumentParser:
        command = sub.add_parser(name, help=text, description=text)
        command.set_defaults(func=func)
        return command

    add("status", do_status, "Show this folder's repository and changes")
    push = add("push", do_push, "Upload this folder; creates the GitHub repository the first time")
    push.add_argument("message", nargs="?", help="What you changed")
    push.add_argument("--name", help="Name for a new repository (default: the folder's name)")
    visibility = push.add_mutually_exclusive_group()
    visibility.add_argument("--private", action="store_true", help="New repository is private (default)")
    visibility.add_argument("--public", action="store_true", help="New repository is public")
    push.add_argument("-y", "--yes", action="store_true", help="Do not ask before creating the repository")
    pull = add("pull", do_pull, "Get the latest changes from GitHub (or download owner/repo here)")
    pull.add_argument("repo", nargs="?", help="owner/repo or link, only for a folder without a project")
    add("clone", do_clone, "Download a repository into this folder").add_argument("repo", help="owner/repo or link")
    add("link", do_link, "Connect this folder to an existing repository").add_argument("repo", help="owner/repo or link")
    add("unlink", do_unlink, "Disconnect this folder from its repository; nothing is deleted")
    invite = add("invite", do_invite, "Invite collaborators to this folder's repository")
    invite.add_argument("username", nargs="+", help="GitHub username(s)")
    invite.add_argument("-p", "--permission", choices=PERMISSIONS, default="push",
                        help="pull = read, push = write (default), admin = full access")
    add("team", do_team, "List collaborators and pending invitations")
    add("menu", lambda args: menu(), "Number menu, works without AI")
    return parser


def with_repo(argv: List[str]) -> List[str]:
    """Fill a registry command's owner and repo from the current folder (owner=... repo=... override it)."""
    command = get_command(argv[0])
    required = [s.name for s in field_specs(command.input_model) if s.required]
    if required[:2] != ["owner", "repo"] or any(a in ("--help", "-h") for a in argv[1:]):
        return argv
    given = {k: v for k, _, v in (a.partition("=") for a in argv[1:]) if k in ("owner", "repo") and v}
    rest = [a for a in argv[1:] if a.partition("=")[0] not in ("owner", "repo")]
    if len(given) == 1:
        raise HereError("Give both owner=... and repo=..., or neither to use this folder's repository.")
    if not given:
        folder = linked_folder()
        given = {"owner": folder.owner, "repo": folder.repo}
        print(f"📁 {folder.owner}/{folder.repo}")
    return [argv[0], given["owner"], given["repo"], *rest]


async def dispatch(argv: List[str]) -> None:
    if argv[0] == "commands":
        run.print_help(argv[1] if len(argv) > 1 else None)
        print("\nWith gitauto, leave out <owner> <repo>: they come from the current folder.")
        return
    command = get_command(argv[0])
    if command is None and " " in " ".join(argv).strip() and argv[0] not in LOCAL_COMMANDS and argv[0][0] != "-":
        from src.chat import one_request

        await one_request(" ".join(argv))  # gitauto "push this folder"
        return
    if command is None:
        args = build_parser().parse_args(argv)
        await args.func(args)
        return
    argv = with_repo(argv)
    if not command.local and not any(a in ("--help", "-h") for a in argv):
        login()  # before run.py asks anything
    await run.main_async(argv)
    if command.name == "update_repo":
        await refresh_link()


def split_line(line: str) -> List[str]:
    """Split like a shell, but keep the backslashes of Windows paths."""
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split, lexer.escape, lexer.commenters = True, "", ""
    return list(lexer)


def prompt_command(choice: str) -> Optional[List[str]]:
    """Turn a menu choice into a command line; None = nothing to run."""
    if choice == "1":
        message = run.ask("What did you change? (Enter = 'Update project'): ").strip()
        return ["push"] + (["--", message] if message else [])
    if choice == "2":
        folder = current_folder()
        if folder.has_git:
            return ["pull"]
        repo = run.ask("Repository to download (owner/repo or link): ").strip()
        return ["pull", repo] if repo else None
    if choice == "3":
        users = run.ask("GitHub username(s), separated by spaces: ").replace(",", " ").split()
        permission = run.ask("Permission: pull (read) / push (write) / admin [push]: ").strip() or "push"
        return ["invite", "-p", permission, "--", *users] if users else None
    if choice == "5":
        user = run.ask("Username to remove: ").strip().lstrip("@")
        return ["remove_collaborator", user] if user else None
    if choice in ("4", "6", "7", "8"):
        return [{"4": "team", "6": "list_issues", "7": "list_prs", "8": "status"}[choice]]
    if choice == "9":
        return split_line(run.ask("Command (e.g. create_issue \"Fix login\", or 'commands' for the list): ")) or None
    print("❓ Choose a number from the menu.")
    return None


async def menu() -> None:
    while True:
        folder = current_folder()
        where = f"{folder.owner}/{folder.repo}" if folder.linked else folder.remote or "not on GitHub yet"
        print(f"\n📁 {folder.root}\n🔗 {where}\n"
              "  1  Push    (upload; creates the repository the first time)\n"
              "  2  Pull    (get the latest from GitHub)\n"
              "  3  Invite a collaborator\n"
              "  4  Show collaborators and invitations\n"
              "  5  Remove a collaborator\n"
              "  6  Issues\n"
              "  7  Pull requests\n"
              "  8  Status\n"
              "  9  Any other command\n"
              "  0  Exit")
        choice = run.ask("Choose: ").strip().lower()
        if choice in ("", "0", "exit", "quit", "q"):
            return
        try:
            argv = prompt_command(choice)
            if argv:
                await dispatch(argv)
        except SystemExit:
            pass  # argparse already explained the mistake
        except Exception as exc:
            print(f"❌ {describe_error(exc)}")


def main() -> None:
    from src.chat import interactive

    utf8_output()
    argv = sys.argv[1:]
    try:
        asyncio.run(dispatch(argv) if argv else interactive())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        print(f"❌ {describe_error(exc)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
