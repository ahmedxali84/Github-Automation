import os
import time
import shutil
import webbrowser
import httpx
from typing import Optional
from src.paths import APP_DIR

# ----------------------------------------------------------------------
# GitHub OAuth Device Flow helper
# ----------------------------------------------------------------------
# The Client ID of your GitHub OAuth App (Device Flow enabled) is read from
# GITHUB_CLIENT_ID in .env – see README.md for how to create the app.

# repo: repositories, issues, PRs, releases, secrets; delete_repo: delete_repo;
# workflow: writing files under .github/workflows
OAUTH_SCOPES = "repo delete_repo workflow"

# .env next to the project (or next to the .exe)
ENV_PATH = APP_DIR / ".env"

# Usual Chrome install locations on Windows
CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]


def _load_env() -> dict:
    """Parse the .env file into a dict, ignoring comments."""
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def _save_env(env: dict) -> None:
    """Write *env* back to .env, updating keys in place and keeping comments."""
    lines, seen = [], set()
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                lines.append(line)
                continue
            key = stripped.split("=", 1)[0].strip()
            if key in env:
                lines.append(f"{key}={env[key]}")
                seen.add(key)
            # keys no longer in env were removed (e.g. logout) – drop the line
    lines += [f"{k}={v}" for k, v in env.items() if k not in seen]
    ENV_PATH.write_text("\n".join(lines) + "\n" if lines else "", encoding="utf-8")


def _setting(name: str) -> Optional[str]:
    """Value from the process environment, falling back to .env (empty = unset)."""
    return os.getenv(name) or _load_env().get(name) or None


def get_client_id() -> str:
    """Client ID of the GitHub OAuth App used for the device-flow login."""
    client_id = _setting("GITHUB_CLIENT_ID")
    if not client_id:
        raise RuntimeError(
            "GITHUB_CLIENT_ID is not set. Create a GitHub OAuth App at "
            "https://github.com/settings/developers, tick 'Enable Device Flow', "
            "and add a line GITHUB_CLIENT_ID=<its Client ID> to the .env file."
        )
    return client_id


def get_stored_token() -> Optional[str]:
    """Return a saved GitHub token if it exists, otherwise None."""
    return _load_env().get("GITHUB_TOKEN") or None


def get_token() -> Optional[str]:
    """GitHub token from the GITHUB_TOKEN env variable or .env, or None."""
    return os.getenv("GITHUB_TOKEN") or get_stored_token()


def store_token(token: str) -> None:
    """Persist the GitHub token into .env (overwrites any previous value)."""
    env = _load_env()
    env["GITHUB_TOKEN"] = token
    _save_env(env)


def set_env_value(key: str, value: str) -> None:
    """Save any KEY=value pair (e.g. GROQ_API_KEY) into .env."""
    env = _load_env()
    env[key] = value
    _save_env(env)


def clear_token() -> None:
    """Remove the saved GitHub token from .env (logout)."""
    env = _load_env()
    env.pop("GITHUB_TOKEN", None)
    _save_env(env)


def get_username(token: str) -> Optional[str]:
    """Return the GitHub login for *token*, or None if the token is invalid."""
    try:
        resp = httpx.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            timeout=10.0,
        )
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    return resp.json().get("login")


def open_in_chrome(url: str) -> None:
    """Open *url* in Chrome if it is installed, otherwise the default browser."""
    chrome = next((p for p in CHROME_PATHS if os.path.exists(p)), None) or shutil.which("chrome")
    try:
        if chrome:
            webbrowser.register("chrome", None, webbrowser.BackgroundBrowser(chrome))
            webbrowser.get("chrome").open_new_tab(url)
        else:
            webbrowser.open_new_tab(url)
    except Exception:
        pass


def request_device_code() -> dict:
    """Step 1 of the device flow – ask GitHub for a user code.

    Returns GitHub's response dict (``user_code``, ``verification_uri``,
    ``device_code``, ``expires_in``, ``interval``).
    """
    device_resp = httpx.post(
        "https://github.com/login/device/code",
        data={"client_id": get_client_id(), "scope": OAUTH_SCOPES},
        headers={"Accept": "application/json"},
        timeout=10.0,
    )
    # Ensure we got JSON; if not, raise a clear error.
    try:
        device_data = device_resp.json()
    except Exception as e:
        raise RuntimeError(f"Failed to parse device‑code response as JSON (status {device_resp.status_code}): {device_resp.text}") from e
    device_resp.raise_for_status()
    if "error" in device_data:
        raise RuntimeError(f"OAuth error: {device_data.get('error_description', device_data['error'])}")
    return device_data


def poll_for_token(device_data: dict) -> str:
    """Step 2 of the device flow – wait until the user approves, then store
    and return the access token. Blocks; run it in a thread from a GUI."""
    token_url = "https://github.com/login/oauth/access_token"
    client_id = get_client_id()
    interval = device_data.get("interval", 5)
    deadline = time.time() + device_data.get("expires_in", 900)
    while time.time() < deadline:
        time.sleep(interval)
        token_resp = httpx.post(
            token_url,
            data={
                "client_id": client_id,
                "device_code": device_data["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
            headers={"Accept": "application/json"},
            timeout=10.0,
        )
        token_resp.raise_for_status()
        token_data = token_resp.json()
        if "error" in token_data:
            if token_data["error"] == "authorization_pending":
                continue  # user hasn't approved yet
            if token_data["error"] == "slow_down":
                interval += 5
                continue
            raise RuntimeError(f"OAuth error: {token_data.get('error_description', token_data['error'])}")
        access_token = token_data["access_token"]
        store_token(access_token)
        return access_token
    raise RuntimeError("Login code expired – please try again.")


def start_device_flow() -> str:
    """Run the GitHub OAuth device‑flow in the terminal, store the token, and return it.

    The user is asked to open a browser, enter a user‑code, and grant the
    permissions requested (scopes "repo", "delete_repo" and "workflow").  The function polls GitHub until the
    token is issued, then writes it to .env and returns the access token.
    """
    device_data = request_device_code()
    print("\n🔐  GitHub Device Authentication")
    print(f" • Open: {device_data['verification_uri']}")
    print(f" • Enter code: {device_data['user_code']}")
    print(f" • Expires in: {device_data['expires_in'] // 60} minutes\n")
    open_in_chrome(device_data["verification_uri"])
    token = poll_for_token(device_data)
    print("✅  GitHub access token saved to .env")
    return token
