import asyncio
import base64
import functools
import re
import ssl
import time
from typing import Any, Callable, Dict, List, Optional, Union
from urllib.parse import quote

import certifi
import httpx
from pydantic import BaseModel, field_validator

from src.github_auth import get_token

# Extra attempts after a 5xx, a network error or a short rate-limit wait.
MAX_RETRIES = 3
# Rate-limit waits longer than this fail straight away with a clear message.
MAX_RATE_LIMIT_WAIT = 60
# Only methods that are safe to repeat are retried after a 5xx / network error;
# a POST may already have been applied (e.g. the repo was created).
IDEMPOTENT_METHODS = {"GET", "HEAD", "PUT", "PATCH", "DELETE"}
# Release assets can be tens of MB; GitHub answers only after it has stored the whole file
UPLOAD_TIMEOUT = httpx.Timeout(30.0, read=600.0, write=600.0)


class GitHubAPIError(RuntimeError):
    """A GitHub API call failed; ``status_code`` holds the HTTP status."""

    def __init__(self, status_code: int, message: str):
        super().__init__(f"GitHub API error {status_code}: {message}")
        self.status_code = status_code


class MissingScopeError(GitHubAPIError):
    """The saved login was granted without an OAuth scope this action needs."""

    def __init__(self, scopes: List[str], status_code: int = 403):
        self.scopes = scopes
        needed = " or ".join(f"'{s}'" for s in scopes)
        RuntimeError.__init__(
            self,
            f"Your GitHub login does not have the {needed} permission (OAuth scope) this action needs. "
            "Log out (python main.py logout, or Settings → Log out in the GUI) and log in again to grant it.",
        )
        self.status_code = status_code


# A granted scope also covers these narrower ones
IMPLIED_SCOPES = {
    "repo": {"repo:status", "repo_deployment", "public_repo", "repo:invite", "security_events"},
    "user": {"read:user", "user:email", "user:follow"},
    "admin:org": {"write:org", "read:org"},
    "write:org": {"read:org"},
}


def parse_scopes(header: Optional[str]) -> Optional[set]:
    """Scopes from an ``X-OAuth-Scopes`` header (None when the header is missing, e.g. fine-grained tokens)."""
    if header is None:
        return None
    granted = {s.strip() for s in header.split(",") if s.strip()}
    for scope in list(granted):
        granted |= IMPLIED_SCOPES.get(scope, set())
    return granted


def missing_scopes(granted: Optional[set], needed: List[str]) -> List[str]:
    """The scopes in *needed* not covered by *granted*; [] when the token's scopes are unknown."""
    if granted is None:
        return []
    return [s for s in needed if s not in granted]


class RepoInfo(BaseModel):
    name: str
    owner: str
    description: Optional[str] = None
    private: bool = False
    default_branch: str = "main"
    html_url: Optional[str] = None
    archived: bool = False

    @field_validator('owner', mode='before')
    @classmethod
    def parse_owner(cls, v):
        if isinstance(v, dict):
            return v.get('login')
        return v


class BranchInfo(BaseModel):
    name: str
    sha: Optional[str] = None
    protected: bool = False


class BranchProtection(BaseModel):
    branch: str
    protected: bool
    required_approving_review_count: Optional[int] = None  # None = pull requests not required
    required_status_checks: List[str] = []
    enforce_admins: bool = False
    allow_force_pushes: bool = False


class FileEntry(BaseModel):
    path: str
    type: str  # "file", "dir", "symlink" or "submodule"
    size: int = 0


class FileContent(BaseModel):
    path: str
    sha: str
    size: int
    content: str


class FileCommit(BaseModel):
    path: str
    action: str  # "created", "updated" or "deleted"
    branch: Optional[str] = None
    commit: Optional[str] = None


class Collaborator(BaseModel):
    login: str
    permission: Optional[str] = None


class Invitation(BaseModel):
    id: int
    invitee: Optional[str] = None
    permission: Optional[str] = None
    html_url: Optional[str] = None


class LicenseInfo(BaseModel):
    key: str
    name: str
    spdx_id: Optional[str] = None


def clean_path(path: str) -> str:
    """Repository path without leading/trailing slashes; Windows backslashes become slashes."""
    return path.strip().replace("\\", "/").strip("/")


def _q(value: str) -> str:
    """URL-encode a branch name or file path, keeping its slashes."""
    return quote(value, safe="/")


def _branch(data: Dict[str, Any]) -> BranchInfo:
    return BranchInfo(name=data["name"], sha=(data.get("commit") or {}).get("sha"), protected=data.get("protected", False))


def _protection(branch: str, data: Dict[str, Any]) -> BranchProtection:
    reviews = data.get("required_pull_request_reviews")
    return BranchProtection(
        branch=branch,
        protected=True,
        required_approving_review_count=None if reviews is None else reviews.get("required_approving_review_count", 0),
        required_status_checks=(data.get("required_status_checks") or {}).get("contexts", []),
        enforce_admins=bool((data.get("enforce_admins") or {}).get("enabled")),
        allow_force_pushes=bool((data.get("allow_force_pushes") or {}).get("enabled")),
    )


def _invitation(data: Dict[str, Any]) -> Invitation:
    return Invitation(
        id=data["id"],
        invitee=(data.get("invitee") or {}).get("login"),
        permission=data.get("permissions"),
        html_url=data.get("html_url"),
    )


def next_page_url(link_header: Optional[str]) -> Optional[str]:
    """Return the rel="next" URL from a GitHub ``Link`` header, if any."""
    for part in (link_header or "").split(","):
        match = re.search(r'<([^>]+)>\s*;\s*rel="next"', part)
        if match:
            return match.group(1)
    return None


def rate_limit_wait(response: httpx.Response) -> Optional[float]:
    """Seconds to wait before retrying a rate-limited response, or None if it is not one."""
    if response.status_code not in (403, 429):
        return None
    retry_after = response.headers.get("Retry-After", "")
    if retry_after.isdigit():
        return float(retry_after)
    if response.headers.get("X-RateLimit-Remaining") == "0":
        reset = response.headers.get("X-RateLimit-Reset", "")
        return max(0.0, int(reset) - time.time()) + 1 if reset.isdigit() else 60.0
    # 429 without headers: GitHub asks to wait at least a minute (secondary limit).
    return 60.0 if response.status_code == 429 else None


@functools.lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    # Building a context reads the whole CA bundle (slow on Windows); every client shares one.
    return ssl.create_default_context(cafile=certifi.where())


def _json(response: httpx.Response) -> Any:
    # Some endpoints (e.g. DELETE /repos) return 204 No Content
    if response.status_code == 204 or not response.content:
        return {}
    return response.json()


class GitHubClient:
    """Async GitHub API client with error handling, retries, rate limits and pagination."""

    def __init__(self, token: Optional[str] = None, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.token = token or get_token()
        if not self.token:
            raise ValueError("No GitHub token: log in first or set GITHUB_TOKEN in .env")
        self.base_url = "https://api.github.com"
        self.headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}
        # Updated from every response: what the token may do and how many calls are left
        self.scopes: Optional[set] = None
        self.rate_remaining: Optional[int] = None
        self.rate_limit: Optional[int] = None
        self.client = httpx.AsyncClient(base_url=self.base_url, headers=self.headers, timeout=30.0,
                                        follow_redirects=True,  # GitHub redirects the old name of a renamed repository
                                        transport=transport, verify=_ssl_context())
        self._sleep = asyncio.sleep

    async def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Send a request, waiting out rate limits and retrying 5xx / network errors."""
        retryable = method.upper() in IDEMPOTENT_METHODS
        for attempt in range(MAX_RETRIES + 1):
            last = attempt == MAX_RETRIES
            try:
                response = await self.client.request(method, url, **kwargs)
            except httpx.TransportError:
                if last or not retryable:
                    raise
                await self._sleep(2 ** attempt)
                continue
            self._note_headers(response)
            wait = rate_limit_wait(response)
            if wait is not None:
                # Rate-limited requests were not processed, so every method can be retried.
                if last or wait > MAX_RATE_LIMIT_WAIT:
                    raise GitHubAPIError(
                        response.status_code,
                        f"rate limit exceeded – try again in {int(wait)} s. {response.text}",
                    )
                await self._sleep(wait)
                continue
            if response.status_code >= 500 and retryable and not last:
                await self._sleep(2 ** attempt)
                continue
            if response.status_code >= 400:
                # GitHub names the scopes an endpoint accepts; say plainly when the login lacks them
                accepted = [s.strip() for s in response.headers.get("X-Accepted-OAuth-Scopes", "").split(",") if s.strip()]
                granted = parse_scopes(response.headers.get("X-OAuth-Scopes"))
                if response.status_code in (403, 404) and accepted and granted is not None \
                        and not any(s in granted for s in accepted):
                    raise MissingScopeError(accepted, response.status_code)
                raise GitHubAPIError(response.status_code, response.text)
            return response
        raise AssertionError("unreachable")

    def _note_headers(self, response: httpx.Response) -> None:
        if "X-OAuth-Scopes" in response.headers:
            self.scopes = parse_scopes(response.headers["X-OAuth-Scopes"])
        remaining, limit = response.headers.get("X-RateLimit-Remaining"), response.headers.get("X-RateLimit-Limit")
        if remaining and remaining.isdigit():
            self.rate_remaining = int(remaining)
        if limit and limit.isdigit():
            self.rate_limit = int(limit)

    async def get_scopes(self) -> Optional[set]:
        """The token's OAuth scopes (None if GitHub does not report them, e.g. fine-grained tokens)."""
        if self.scopes is None:
            await self._send("GET", "/user")
        return self.scopes

    async def download(self, url: str) -> bytes:
        """GET binary content, following GitHub's redirect to its storage (e.g. run logs as a zip)."""
        return (await self._send("GET", url, follow_redirects=True)).content

    async def upload(self, url: str, data: bytes, content_type: str) -> Any:
        """POST raw bytes to an absolute URL (release assets go to uploads.github.com)."""
        return _json(await self._send("POST", url, content=data, headers={"Content-Type": content_type},
                                      timeout=UPLOAD_TIMEOUT))

    async def request(self, method: str, url: str, **kwargs) -> Any:
        return _json(await self._send(method, url, **kwargs))

    async def paginate(self, url: str, params: Optional[Dict[str, Any]] = None, limit: Optional[int] = None,
                       keep: Optional[Callable[[Any], bool]] = None) -> List[Any]:
        """GET every page of a list endpoint by following the ``Link: rel="next"`` header.

        *keep* filters items before *limit* counts them (e.g. issues without pull requests).
        """
        items: List[Any] = []
        next_url: Optional[str] = url
        next_params: Optional[Dict[str, Any]] = {"per_page": 100, **(params or {})}
        while next_url:
            response = await self._send("GET", next_url, params=next_params)
            page = _json(response)
            # Search-style endpoints wrap the list, e.g. {"total_count": 3, "items": [...]}
            if isinstance(page, dict):
                page = next((v for v in page.values() if isinstance(v, list)), [])
            items.extend(item for item in page if keep is None or keep(item))
            if limit is not None and len(items) >= limit:
                return items[:limit]
            # The next URL already carries the query string
            next_url, next_params = next_page_url(response.headers.get("Link")), None
        return items

    # Repository CRUD methods -------------------------------------------------
    async def create_repo(self, name: str, description: str = "", private: bool = False, auto_init: bool = True) -> RepoInfo:
        payload = {"name": name, "description": description, "private": private, "auto_init": auto_init}
        data = await self.request("POST", "/user/repos", json=payload)
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected response format for create_repo: {data!r}")
        return RepoInfo(**data)

    async def get_repo(self, owner: str, repo: str) -> RepoInfo:
        data = await self.request("GET", f"/repos/{owner}/{repo}")
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected response format for get_repo: {data!r}")
        return RepoInfo(**data)

    async def list_repos(self, visibility: str = "all", limit: int = 30) -> List[RepoInfo]:
        params = {"visibility": visibility, "per_page": min(max(limit, 1), 100)}
        data = await self.paginate("/user/repos", params=params, limit=limit)
        return [RepoInfo(**item) for item in data]

    async def update_repo(
        self,
        owner: str,
        repo: str,
        new_name: Optional[str] = None,
        description: Optional[str] = None,
        private: Optional[bool] = None,
    ) -> RepoInfo:
        # Only send what changes – a missing "private" keeps the current visibility.
        payload: Dict[str, Any] = {}
        if new_name is not None:
            payload["name"] = new_name
        if description is not None:
            payload["description"] = description
        if private is not None:
            payload["private"] = private
        data = await self.request("PATCH", f"/repos/{owner}/{repo}", json=payload)
        return RepoInfo(**data)

    async def delete_repo(self, owner: str, repo: str, confirm: bool = False) -> None:
        if not confirm:
            raise ValueError("Deletion requires explicit confirm=True")
        await self.request("DELETE", f"/repos/{owner}/{repo}")

    async def fork_repo(self, owner: str, repo: str, name: Optional[str] = None) -> RepoInfo:
        payload = {"name": name} if name else {}
        return RepoInfo(**await self.request("POST", f"/repos/{owner}/{repo}/forks", json=payload))

    async def set_archived(self, owner: str, repo: str, archived: bool) -> RepoInfo:
        return RepoInfo(**await self.request("PATCH", f"/repos/{owner}/{repo}", json={"archived": archived}))

    async def transfer_repo(self, owner: str, repo: str, new_owner: str) -> RepoInfo:
        data = await self.request("POST", f"/repos/{owner}/{repo}/transfer", json={"new_owner": new_owner})
        return RepoInfo(**data)

    async def get_topics(self, owner: str, repo: str) -> List[str]:
        return (await self.request("GET", f"/repos/{owner}/{repo}/topics")).get("names", [])

    async def set_topics(self, owner: str, repo: str, topics: List[str]) -> List[str]:
        # PUT replaces the whole list
        data = await self.request("PUT", f"/repos/{owner}/{repo}/topics", json={"names": topics})
        return data.get("names", topics)

    async def list_gitignore_templates(self) -> List[str]:
        return await self.request("GET", "/gitignore/templates")

    async def get_gitignore_template(self, name: str) -> str:
        return (await self.request("GET", f"/gitignore/templates/{_q(name)}"))["source"]

    async def list_licenses(self) -> List[LicenseInfo]:
        return [LicenseInfo(**item) for item in await self.paginate("/licenses")]

    async def get_license(self, key: str) -> str:
        return (await self.request("GET", f"/licenses/{_q(key)}"))["body"]

    # Branches -----------------------------------------------------------------
    async def list_branches(self, owner: str, repo: str) -> List[BranchInfo]:
        return [_branch(b) for b in await self.paginate(f"/repos/{owner}/{repo}/branches")]

    async def get_branch(self, owner: str, repo: str, branch: str) -> BranchInfo:
        return _branch(await self.request("GET", f"/repos/{owner}/{repo}/branches/{_q(branch)}"))

    async def branch_sha(self, owner: str, repo: str, branch: str) -> str:
        data = await self.request("GET", f"/repos/{owner}/{repo}/git/ref/heads/{_q(branch)}")
        return data["object"]["sha"]

    async def create_branch(self, owner: str, repo: str, name: str, sha: str) -> BranchInfo:
        await self.request("POST", f"/repos/{owner}/{repo}/git/refs", json={"ref": f"refs/heads/{name}", "sha": sha})
        return BranchInfo(name=name, sha=sha)

    async def delete_branch(self, owner: str, repo: str, name: str) -> None:
        await self.request("DELETE", f"/repos/{owner}/{repo}/git/refs/heads/{_q(name)}")

    async def rename_branch(self, owner: str, repo: str, old: str, new: str) -> BranchInfo:
        data = await self.request("POST", f"/repos/{owner}/{repo}/branches/{_q(old)}/rename", json={"new_name": new})
        return _branch(data)

    async def set_default_branch(self, owner: str, repo: str, branch: str) -> RepoInfo:
        return RepoInfo(**await self.request("PATCH", f"/repos/{owner}/{repo}", json={"default_branch": branch}))

    async def protect_branch(
        self,
        owner: str,
        repo: str,
        branch: str,
        review_count: int = 1,
        status_checks: Optional[List[str]] = None,
        enforce_admins: bool = False,
        allow_force_pushes: bool = False,
    ) -> BranchProtection:
        # GitHub requires all four top-level rule keys; null switches a rule off.
        payload = {
            "required_status_checks": {"strict": True, "contexts": status_checks} if status_checks else None,
            "enforce_admins": enforce_admins,
            "required_pull_request_reviews": {"required_approving_review_count": review_count} if review_count else None,
            "restrictions": None,
            "allow_force_pushes": allow_force_pushes,
        }
        data = await self.request("PUT", f"/repos/{owner}/{repo}/branches/{_q(branch)}/protection", json=payload)
        return _protection(branch, data)

    async def get_branch_protection(self, owner: str, repo: str, branch: str) -> BranchProtection:
        try:
            data = await self.request("GET", f"/repos/{owner}/{repo}/branches/{_q(branch)}/protection")
        except GitHubAPIError as exc:
            # A missing branch is a 404 too, so check the message
            if exc.status_code == 404 and "not protected" in str(exc).lower():
                return BranchProtection(branch=branch, protected=False)
            raise
        return _protection(branch, data)

    async def unprotect_branch(self, owner: str, repo: str, branch: str) -> None:
        await self.request("DELETE", f"/repos/{owner}/{repo}/branches/{_q(branch)}/protection")

    # Files (Contents API) -----------------------------------------------------
    async def get_contents(self, owner: str, repo: str, path: str = "", ref: Optional[str] = None) -> Any:
        path = clean_path(path)
        url = f"/repos/{owner}/{repo}/contents" + (f"/{_q(path)}" if path else "")
        return await self.request("GET", url, params={"ref": ref} if ref else None)

    async def list_files(self, owner: str, repo: str, path: str = "", ref: Optional[str] = None) -> List[FileEntry]:
        data = await self.get_contents(owner, repo, path, ref)
        items = data if isinstance(data, list) else [data]
        return [FileEntry(path=i["path"], type=i.get("type", "file"), size=i.get("size", 0)) for i in items]

    async def read_file(self, owner: str, repo: str, path: str, ref: Optional[str] = None) -> FileContent:
        data = await self.get_contents(owner, repo, path, ref)
        if isinstance(data, list) or data.get("type", "file") != "file":
            kind = "directory" if isinstance(data, list) else data.get("type")
            raise ValueError(f"'{path}' is not a file (it is a {kind})")
        size = data.get("size", 0)
        # Files over 1 MB come back without their content
        if data.get("encoding") == "none" or (size and not data.get("content")):
            raise ValueError(f"'{path}' is too large to read through the API ({size:,} bytes; the limit is 1 MB)")
        raw = base64.b64decode(data.get("content", ""))
        binary_error = ValueError(f"'{path}' is a binary file ({size:,} bytes) and cannot be shown as text")
        if b"\0" in raw:
            raise binary_error
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise binary_error from None
        return FileContent(path=data["path"], sha=data["sha"], size=size, content=text)

    async def file_sha(self, owner: str, repo: str, path: str, ref: Optional[str] = None) -> Optional[str]:
        """SHA of the file at *path*, or None if it does not exist."""
        try:
            data = await self.get_contents(owner, repo, path, ref)
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                return None
            raise
        if isinstance(data, list):
            raise ValueError(f"'{path}' is a directory")
        return data.get("sha")

    async def put_file(
        self,
        owner: str,
        repo: str,
        path: str,
        content: Union[str, bytes],
        message: str,
        branch: Optional[str] = None,
        sha: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a file, or update it when *sha* (its current blob SHA) is given."""
        raw = content.encode("utf-8") if isinstance(content, str) else content
        body: Dict[str, Any] = {"message": message, "content": base64.b64encode(raw).decode("ascii")}
        if branch:
            body["branch"] = branch
        if sha:
            body["sha"] = sha
        return await self.request("PUT", f"/repos/{owner}/{repo}/contents/{_q(clean_path(path))}", json=body)

    async def delete_file(self, owner: str, repo: str, path: str, sha: str, message: str,
                          branch: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"message": message, "sha": sha}
        if branch:
            body["branch"] = branch
        return await self.request("DELETE", f"/repos/{owner}/{repo}/contents/{_q(clean_path(path))}", json=body)

    # Collaborators ------------------------------------------------------------
    async def list_collaborators(self, owner: str, repo: str) -> List[Collaborator]:
        data = await self.paginate(f"/repos/{owner}/{repo}/collaborators")
        return [Collaborator(login=c["login"], permission=c.get("role_name")) for c in data]

    async def add_collaborator(self, owner: str, repo: str, username: str, permission: str = "push") -> Optional[Invitation]:
        """Invite *username*; returns None when they already had access and only the permission changed."""
        data = await self.request("PUT", f"/repos/{owner}/{repo}/collaborators/{_q(username)}",
                                  json={"permission": permission})
        return _invitation(data) if data else None

    async def remove_collaborator(self, owner: str, repo: str, username: str) -> None:
        await self.request("DELETE", f"/repos/{owner}/{repo}/collaborators/{_q(username)}")

    async def list_invitations(self, owner: str, repo: str) -> List[Invitation]:
        return [_invitation(i) for i in await self.paginate(f"/repos/{owner}/{repo}/invitations")]

    async def cancel_invitation(self, owner: str, repo: str, invitation_id: int) -> None:
        await self.request("DELETE", f"/repos/{owner}/{repo}/invitations/{invitation_id}")

    async def close(self):
        await self.client.aclose()
