"""The GitHub login (from the GitHub CLI) and the settings in .env."""
import functools
import os
import shutil
import subprocess
import sys
from typing import Optional

from src.paths import APP_DIR

# What all commands together need; `gh auth login` grants repo by itself
SCOPES = ("repo", "delete_repo", "workflow")

# .env next to the project (or next to the .exe)
ENV_PATH = APP_DIR / ".env"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def _load_env() -> dict:
    """Parse the .env file into a dict, ignoring comments."""
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def _setting(name: str) -> Optional[str]:
    """Value from the process environment, falling back to .env (empty = unset)."""
    return os.getenv(name) or _load_env().get(name) or None


def set_env_value(key: str, value: str) -> None:
    """Save KEY=value in .env, in place when the key is already there; comments stay."""
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    for i, line in enumerate(lines):
        if not line.lstrip().startswith("#") and line.split("=", 1)[0].strip() == key:
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
@functools.lru_cache(maxsize=1)
def _gh_token() -> Optional[str]:
    """The GitHub CLI's login; kept in memory only."""
    if not shutil.which("gh"):
        return None
    done = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    return done.stdout.strip() or None if done.returncode == 0 else None


def get_token() -> Optional[str]:
    """The GitHub login, or None. A GITHUB_TOKEN environment variable (CI, scripts) goes first."""
    return os.getenv("GITHUB_TOKEN") or _gh_token()


def login() -> str:
    """The GitHub login; without one, let the GitHub CLI log the user in through the browser."""
    token = get_token()
    if token:
        return token
    if not shutil.which("gh"):
        raise RuntimeError("Not logged in to GitHub. Install the GitHub CLI from https://cli.github.com, "
                           "then run: gh auth login")
    if not (sys.stdin and sys.stdin.isatty()):
        raise RuntimeError("Not logged in to GitHub. Run: gh auth login")
    print("Not logged in to GitHub yet. Follow the steps to log in:")
    subprocess.run(["gh", "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web",
                    "--scopes", "workflow"])
    _gh_token.cache_clear()
    token = get_token()
    if not token:
        raise RuntimeError("The GitHub login was not completed. Run: gh auth login")
    return token
