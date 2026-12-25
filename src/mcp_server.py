import datetime
import re
from pathlib import Path
from typing import List, Optional, Dict, Any, Literal, Tuple

from pydantic import BaseModel, Field, field_validator, model_validator

# Import the GitHub client we built earlier
from src.github_auth import get_token
from src.github_client import (
    BranchInfo,
    BranchProtection,
    Collaborator,
    FileCommit,
    FileContent,
    FileEntry,
    GitHubAPIError,
    GitHubClient,
    Invitation,
    LicenseInfo,
    RepoInfo,
    clean_path,
)
from src.common import (  # noqa: F401 – re-exported for older imports
    NoInput, RepoIdentifier, StrList, _branch_field, _confirm, _require_confirm,
)
from src.account import AccountMixin
from src.actions import ActionsMixin
from src.bulk import BulkMixin
from src.issues import IssuesMixin
from src.pulls import PullsMixin
from src.releases import ReleasesMixin
from src.scheduler import SchedulerMixin
from src.readme_generator import GenerateReadmeInput, GenerateReadmeOutput, ReadmeGenerator

# Local files bigger than this are not uploaded through the Contents API; use git instead.
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
TOPIC_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,49}$")


# ------------------------------------------------------------
# MCP tool input models. Titles/descriptions double as GUI labels,
# CLI help and the tool docs the agent sends to the LLM.
# ------------------------------------------------------------
class CreateRepoInput(BaseModel):
    name: str = Field(title="Repository name", description="Name of the new repository")
    description: Optional[str] = Field(
        "", title="Description", description="Short repository description", json_schema_extra={"multiline": True},
    )
    private: bool = Field(False, title="Private", description="Make the repository private")
    # Kept the GitHub name; we write our own README instead of GitHub's one-liner.
    auto_init: bool = Field(True, title="Add a README", description="Add a README.md to the new repository")
    readme_prompt: Optional[str] = Field(
        None, title="README prompt (optional)",
        description="Instructions for an AI-written README (needs GROQ_API_KEY); empty = template README",
        json_schema_extra={"multiline": True},
    )
    gitignore_template: Optional[str] = Field(
        None, title=".gitignore template (optional)", description='GitHub .gitignore template, e.g. "Python" or "Node"',
        json_schema_extra={"choices_from": "list_gitignore_templates"},
    )
    license_template: Optional[str] = Field(
        None, title="License (optional)", description='License key, e.g. "mit" or "apache-2.0"',
        json_schema_extra={"choices_from": "list_licenses"},
    )

class CreateRepoOutput(BaseModel):
    repo: RepoInfo
    html_url: Optional[str] = None
    readme: Optional[str] = None
    readme_note: Optional[str] = None
    readme_error: Optional[str] = None
    extra_files: List[str] = []  # .gitignore / LICENSE added after the README
    extra_files_error: Optional[str] = None

class UpdateRepoInput(BaseModel):
    owner: str = Field(title="Owner", description="Owner username or organisation")
    repo: str = Field(title="Repo", description="Current repository name")
    new_name: Optional[str] = Field(None, title="New name (optional)", description="New repository name")
    description: Optional[str] = Field(
        None, title="Description (optional)", description="New description", json_schema_extra={"multiline": True},
    )
    visibility: Optional[Literal["public", "private"]] = Field(
        None, title="Visibility (empty = keep)", description="public or private; leave out to keep the current visibility",
    )

    @model_validator(mode="before")
    @classmethod
    def _legacy_private(cls, data: Any) -> Any:
        # Older callers (and LLM plans) send private=true/false instead of visibility.
        if isinstance(data, dict) and "private" in data:
            data = dict(data)
            private = data.pop("private")
            if isinstance(private, str):
                private = private.strip().lower() if private.strip() else None
                private = None if private is None else private in ("true", "1", "yes")
            if private is not None and not data.get("visibility"):
                data["visibility"] = "private" if private else "public"
        return data

    @field_validator("visibility", mode="before")
    @classmethod
    def _blank_visibility(cls, v: Any) -> Any:
        return (v.strip().lower() or None) if isinstance(v, str) else v

class DeleteRepoInput(BaseModel):
    owner: str = Field(title="Owner", description="Owner username or organisation")
    repo: str = Field(title="Repo", description="Repository name")
    confirm: bool = Field(False, title="Confirm deletion", description="Must be true – the repository is deleted permanently")

class ListReposInput(BaseModel):
    visibility: Literal["all", "public", "private"] = Field("all", title="Visibility", description="Which repositories to list")
    limit: int = Field(30, ge=1, title="Limit", description="Maximum number of repositories to return")

class ForkRepoInput(RepoIdentifier):
    name: Optional[str] = Field(None, title="Fork name (optional)", description="Name of the fork; empty = same name")

class ArchiveRepoInput(RepoIdentifier):
    confirm: bool = _confirm("the repository becomes read-only")

class TransferRepoInput(RepoIdentifier):
    new_owner: str = Field(title="New owner", description="User or organisation that receives the repository")
    confirm: bool = _confirm("you lose ownership of the repository")

class SetTopicsInput(RepoIdentifier):
    topics: StrList = Field(
        title="Topics", description="Comma-separated topics; replaces all current topics (an empty list removes them)",
    )

    @field_validator("topics")
    @classmethod
    def _normalise_topics(cls, topics: List[str]) -> List[str]:
        # GitHub topics: lowercase letters, digits and hyphens, at most 50 characters, at most 20 topics
        cleaned: List[str] = []
        for topic in topics:
            topic = re.sub(r"\s+", "-", topic.strip().lower())
            if not TOPIC_PATTERN.match(topic):
                raise ValueError(f"invalid topic '{topic}': use lowercase letters, digits and hyphens (max 50 characters)")
            if topic not in cleaned:
                cleaned.append(topic)
        if len(cleaned) > 20:
            raise ValueError("a repository can have at most 20 topics")
        return cleaned

# Branches ---------------------------------------------------
class BranchNameInput(RepoIdentifier):
    name: str = Field(title="Branch", description="Branch name")

class CreateBranchInput(BranchNameInput):
    from_branch: Optional[str] = _branch_field("Branch to start from")

class DeleteBranchInput(BranchNameInput):
    confirm: bool = _confirm("the branch is deleted")

class RenameBranchInput(RepoIdentifier):
    old: str = Field(title="Current name", description="Branch to rename")
    new: str = Field(title="New name", description="New branch name")

class BranchInput(RepoIdentifier):
    branch: str = Field(title="Branch", description="Branch name")

class ProtectBranchInput(BranchInput):
    require_pr_reviews: int = Field(
        1, ge=0, le=6, title="Required approvals",
        description="Approving reviews a pull request needs before merging; 0 = pull requests not required",
    )
    require_status_checks: StrList = Field(
        default_factory=list, title="Required status checks (optional)",
        description="Comma-separated CI check names that must pass before merging",
    )
    enforce_admins: bool = Field(False, title="Enforce for admins", description="Apply the rules to administrators too")
    allow_force_pushes: bool = Field(False, title="Allow force pushes", description="Allow force pushes to the branch")

class UnprotectBranchInput(BranchInput):
    confirm: bool = _confirm("all protection rules of the branch are removed")

# Files ------------------------------------------------------
class ListFilesInput(RepoIdentifier):
    path: str = Field("", title="Folder (optional)", description="Folder to list; empty = repository root")
    branch: Optional[str] = _branch_field()

class ReadFileInput(RepoIdentifier):
    path: str = Field(title="File path", description="Path of the file in the repository, e.g. src/app.py")
    branch: Optional[str] = _branch_field()

class WriteFileInput(RepoIdentifier):
    path: str = Field(title="File path", description="Path of the file in the repository; created if missing")
    content: str = Field(title="Content", description="New file content (text)", json_schema_extra={"multiline": True})
    message: Optional[str] = Field(None, title="Commit message (optional)", description='Empty = "Create <path>" / "Update <path>"')
    branch: Optional[str] = _branch_field("Branch to commit to")

class UploadFileInput(RepoIdentifier):
    local_path: str = Field(title="Local file", description="File on this computer to upload", json_schema_extra={"file": True})
    repo_path: Optional[str] = Field(None, title="Path in repo (optional)", description="Where to put it; empty = the file name in the root")
    message: Optional[str] = Field(None, title="Commit message (optional)", description='Empty = "Upload <path>"')
    branch: Optional[str] = _branch_field("Branch to commit to")

class DeleteFileInput(RepoIdentifier):
    path: str = Field(title="File path", description="Path of the file to delete")
    message: Optional[str] = Field(None, title="Commit message (optional)", description='Empty = "Delete <path>"')
    branch: Optional[str] = _branch_field("Branch to commit to")
    confirm: bool = _confirm("the file is deleted in a new commit")

# Collaborators ----------------------------------------------
class AddCollaboratorInput(RepoIdentifier):
    username: str = Field(title="Username", description="GitHub username to invite")
    permission: Literal["pull", "triage", "push", "maintain", "admin"] = Field(
        "push", title="Permission", description="pull = read, push = write, admin = full access",
    )

class RemoveCollaboratorInput(RepoIdentifier):
    username: str = Field(title="Username", description="Collaborator to remove")
    confirm: bool = _confirm("the user loses access to the repository")

class CancelInvitationInput(RepoIdentifier):
    invitation_id: Optional[int] = Field(None, title="Invitation ID (optional)", description="ID from list_invitations")
    username: Optional[str] = Field(None, title="Username (optional)", description="Cancel the invitation sent to this user")

    @model_validator(mode="after")
    def _one_target(self) -> "CancelInvitationInput":
        if self.invitation_id is None and not self.username:
            raise ValueError("give invitation_id or username")
        return self

class RepoTreeOutput(BaseModel):
    files: List[str]
    directories: List[str]
    default_branch: str


def fill_license(body: str, owner: str) -> str:
    """Fill the [year] / [fullname] placeholders of a GitHub license template."""
    return body.replace("[year]", str(datetime.date.today().year)).replace("[fullname]", owner)

# ------------------------------------------------------------
# MCP Server – a thin async wrapper around GitHubClient. Each feature
# area (issues, pull requests, ...) lives in its own module as a mixin.
# ------------------------------------------------------------
class MCPServer(AccountMixin, IssuesMixin, PullsMixin, ReleasesMixin, ActionsMixin, BulkMixin, SchedulerMixin):
    def __init__(self, token: Optional[str] = None):
        # Token from the argument, the GITHUB_TOKEN env variable, or .env
        self.token = token or get_token()
        if not self.token:
            raise ValueError("No GitHub token: log in first or set GITHUB_TOKEN in .env")
        self.client = GitHubClient(self.token)

    @classmethod
    def offline(cls) -> "MCPServer":
        """A server for local commands (logout, scheduler jobs) that never call GitHub."""
        server = cls.__new__(cls)
        server.token, server.client = None, None
        return server

    # Repositories -----------------------------------------------------------
    async def _template_files(self, payload: CreateRepoInput) -> List[Tuple[str, str]]:
        """Fetch the chosen .gitignore / license templates (fails before the repo exists if a name is wrong)."""
        files = []
        if payload.gitignore_template:
            try:
                files.append((".gitignore", await self.client.get_gitignore_template(payload.gitignore_template)))
            except GitHubAPIError as exc:
                if exc.status_code == 404:
                    raise ValueError(f"Unknown .gitignore template '{payload.gitignore_template}' "
                                     "(see list_gitignore_templates; names are case-sensitive, e.g. Python)") from None
                raise
        if payload.license_template:
            try:
                files.append(("LICENSE", await self.client.get_license(payload.license_template.lower())))
            except GitHubAPIError as exc:
                if exc.status_code == 404:
                    raise ValueError(f"Unknown license '{payload.license_template}' (see list_licenses)") from None
                raise
        return files

    async def create_repo(self, payload: CreateRepoInput) -> CreateRepoOutput:
        template_files = await self._template_files(payload)
        # Never let GitHub auto_init: its README is a one-line "# name" that
        # later counts as "already exists". We write a real one instead, and
        # add .gitignore / LICENSE ourselves in the same flow.
        repo = await self.client.create_repo(
            name=payload.name,
            description=payload.description or "",
            private=payload.private,
            auto_init=False,
        )
        output = CreateRepoOutput(repo=repo, html_url=repo.html_url)
        generator = ReadmeGenerator(client=self.client)
        try:
            if payload.auto_init:
                try:
                    output.readme, output.readme_note = await generator.write_new_repo_readme(
                        repo.owner, repo.name, payload.description, payload.readme_prompt,
                    )
                except Exception as exc:
                    # The repo exists already – report the README problem instead of failing the whole call
                    output.readme_error = str(exc) or type(exc).__name__
            for path, content in template_files:
                if path == "LICENSE":
                    content = fill_license(content, repo.owner)
                try:
                    await generator.add_file(repo.owner, repo.name, path, content, f"chore: add {path}")
                    output.extra_files.append(path)
                except Exception as exc:
                    output.extra_files_error = f"{path}: {str(exc) or type(exc).__name__}"
                    break
        finally:
            await generator.close()
        return output

    async def get_repo(self, payload: RepoIdentifier) -> RepoInfo:
        return await self.client.get_repo(owner=payload.owner, repo=payload.repo)

    async def list_repos(self, payload: ListReposInput) -> List[RepoInfo]:
        return await self.client.list_repos(visibility=payload.visibility, limit=payload.limit)

    async def update_repo(self, payload: UpdateRepoInput) -> RepoInfo:
        private = None if payload.visibility is None else payload.visibility == "private"
        return await self.client.update_repo(
            owner=payload.owner,
            repo=payload.repo,
            new_name=payload.new_name,
            description=payload.description,
            private=private,
        )

    async def delete_repo(self, payload: DeleteRepoInput) -> Dict[str, Any]:
        # GitHubClient.delete_repo refuses unless the caller confirmed.
        await self.client.delete_repo(owner=payload.owner, repo=payload.repo, confirm=payload.confirm)
        return {"status": "deleted", "repo": f"{payload.owner}/{payload.repo}"}

    async def fork_repo(self, payload: ForkRepoInput) -> RepoInfo:
        return await self.client.fork_repo(payload.owner, payload.repo, payload.name)

    async def archive_repo(self, payload: ArchiveRepoInput) -> RepoInfo:
        _require_confirm(payload, "Archiving a repository")
        return await self.client.set_archived(payload.owner, payload.repo, True)

    async def unarchive_repo(self, payload: RepoIdentifier) -> RepoInfo:
        return await self.client.set_archived(payload.owner, payload.repo, False)

    async def transfer_repo(self, payload: TransferRepoInput) -> RepoInfo:
        _require_confirm(payload, "Transferring a repository")
        return await self.client.transfer_repo(payload.owner, payload.repo, payload.new_owner)

    async def get_topics(self, payload: RepoIdentifier) -> List[str]:
        return await self.client.get_topics(payload.owner, payload.repo)

    async def set_topics(self, payload: SetTopicsInput) -> List[str]:
        return await self.client.set_topics(payload.owner, payload.repo, payload.topics)

    async def list_gitignore_templates(self, payload: NoInput) -> List[str]:
        return await self.client.list_gitignore_templates()

    async def list_licenses(self, payload: NoInput) -> List[LicenseInfo]:
        return await self.client.list_licenses()

    # Branches -----------------------------------------------------------------
    async def list_branches(self, payload: RepoIdentifier) -> List[BranchInfo]:
        return await self.client.list_branches(payload.owner, payload.repo)

    async def create_branch(self, payload: CreateBranchInput) -> BranchInfo:
        source = payload.from_branch or (await self.client.get_repo(payload.owner, payload.repo)).default_branch
        sha = await self.client.branch_sha(payload.owner, payload.repo, source)
        return await self.client.create_branch(payload.owner, payload.repo, payload.name, sha)

    async def delete_branch(self, payload: DeleteBranchInput) -> Dict[str, Any]:
        _require_confirm(payload, "Deleting a branch")
        full_name = f"{payload.owner}/{payload.repo}"
        repo = await self.client.get_repo(payload.owner, payload.repo)
        if payload.name == repo.default_branch:
            raise ValueError(f"'{payload.name}' is the default branch of {full_name} and cannot be deleted "
                             "– set another default branch first")
        if (await self.client.get_branch(payload.owner, payload.repo, payload.name)).protected:
            raise ValueError(f"'{payload.name}' is protected – run unprotect_branch first")
        await self.client.delete_branch(payload.owner, payload.repo, payload.name)
        return {"status": "deleted", "branch": payload.name, "repo": full_name}

    async def rename_branch(self, payload: RenameBranchInput) -> BranchInfo:
        return await self.client.rename_branch(payload.owner, payload.repo, payload.old, payload.new)

    async def set_default_branch(self, payload: BranchNameInput) -> RepoInfo:
        return await self.client.set_default_branch(payload.owner, payload.repo, payload.name)

    async def protect_branch(self, payload: ProtectBranchInput) -> BranchProtection:
        return await self.client.protect_branch(
            payload.owner, payload.repo, payload.branch,
            review_count=payload.require_pr_reviews,
            status_checks=payload.require_status_checks,
            enforce_admins=payload.enforce_admins,
            allow_force_pushes=payload.allow_force_pushes,
        )

    async def unprotect_branch(self, payload: UnprotectBranchInput) -> BranchProtection:
        _require_confirm(payload, "Removing branch protection")
        await self.client.unprotect_branch(payload.owner, payload.repo, payload.branch)
        return BranchProtection(branch=payload.branch, protected=False)

    async def get_branch_protection(self, payload: BranchInput) -> BranchProtection:
        return await self.client.get_branch_protection(payload.owner, payload.repo, payload.branch)

    # Files --------------------------------------------------------------------
    async def list_files(self, payload: ListFilesInput) -> List[FileEntry]:
        return await self.client.list_files(payload.owner, payload.repo, payload.path, payload.branch)

    async def read_file(self, payload: ReadFileInput) -> FileContent:
        return await self.client.read_file(payload.owner, payload.repo, payload.path, payload.branch)

    async def _commit_file(self, owner: str, repo: str, path: str, content: Any, message: Optional[str],
                           branch: Optional[str], verb: Optional[str] = None) -> FileCommit:
        """Create or update *path*; the current SHA is looked up so updates never conflict."""
        path = clean_path(path)
        if not path:
            raise ValueError("A file path is required")
        if path.startswith(".github/workflows/"):
            await self._ensure_scopes("workflow")
        sha = await self.client.file_sha(owner, repo, path, branch)
        verb = verb or ("Update" if sha else "Create")
        data = await self.client.put_file(owner, repo, path, content, message or f"{verb} {path}", branch, sha)
        return FileCommit(path=path, action="updated" if sha else "created", branch=branch,
                          commit=(data.get("commit") or {}).get("sha"))

    async def write_file(self, payload: WriteFileInput) -> FileCommit:
        return await self._commit_file(payload.owner, payload.repo, payload.path, payload.content,
                                       payload.message, payload.branch)

    async def upload_file(self, payload: UploadFileInput) -> FileCommit:
        local = Path(payload.local_path).expanduser()
        if not local.is_file():
            raise ValueError(f"Local file not found: {local}")
        size = local.stat().st_size
        if size > MAX_UPLOAD_BYTES:
            raise ValueError(f"{local.name} is {size / 2**20:.1f} MB; files over "
                             f"{MAX_UPLOAD_BYTES // 2**20} MB must be pushed with git")
        return await self._commit_file(payload.owner, payload.repo, payload.repo_path or local.name,
                                       local.read_bytes(), payload.message, payload.branch, verb="Upload")

    async def delete_file(self, payload: DeleteFileInput) -> FileCommit:
        _require_confirm(payload, "Deleting a file")
        path = clean_path(payload.path)
        sha = await self.client.file_sha(payload.owner, payload.repo, path, payload.branch)
        if sha is None:
            raise ValueError(f"'{path}' not found in {payload.owner}/{payload.repo}")
        data = await self.client.delete_file(payload.owner, payload.repo, path, sha,
                                             payload.message or f"Delete {path}", payload.branch)
        return FileCommit(path=path, action="deleted", branch=payload.branch,
                          commit=(data.get("commit") or {}).get("sha"))

    # Collaborators ------------------------------------------------------------
    async def list_collaborators(self, payload: RepoIdentifier) -> List[Collaborator]:
        return await self.client.list_collaborators(payload.owner, payload.repo)

    async def add_collaborator(self, payload: AddCollaboratorInput) -> Dict[str, Any]:
        invitation = await self.client.add_collaborator(payload.owner, payload.repo, payload.username, payload.permission)
        if invitation is None:
            return {"status": "updated", "username": payload.username, "permission": payload.permission,
                    "note": "Already had access; the permission was updated without an invitation."}
        return {"status": "invited", "username": payload.username, "permission": payload.permission,
                "invitation_id": invitation.id, "html_url": invitation.html_url}

    async def remove_collaborator(self, payload: RemoveCollaboratorInput) -> Dict[str, Any]:
        _require_confirm(payload, "Removing a collaborator")
        await self.client.remove_collaborator(payload.owner, payload.repo, payload.username)
        return {"status": "removed", "username": payload.username, "repo": f"{payload.owner}/{payload.repo}"}

    async def list_invitations(self, payload: RepoIdentifier) -> List[Invitation]:
        return await self.client.list_invitations(payload.owner, payload.repo)

    async def cancel_invitation(self, payload: CancelInvitationInput) -> Dict[str, Any]:
        invitation_id = payload.invitation_id
        if invitation_id is None:
            pending = await self.client.list_invitations(payload.owner, payload.repo)
            match = next((i for i in pending if (i.invitee or "").lower() == payload.username.lower()), None)
            if match is None:
                raise ValueError(f"No pending invitation for '{payload.username}' in {payload.owner}/{payload.repo}")
            invitation_id = match.id
        await self.client.cancel_invitation(payload.owner, payload.repo, invitation_id)
        return {"status": "cancelled", "invitation_id": invitation_id}

    # README -------------------------------------------------------------------
    async def enhance_readme_prompt(self, payload: GenerateReadmeInput) -> str:
        generator = ReadmeGenerator(client=self.client)
        try:
            return await generator.enhance_prompt(payload)
        finally:
            await generator.close()

    async def generate_and_push_readmes(self, payload: GenerateReadmeInput) -> GenerateReadmeOutput:
        generator = ReadmeGenerator(client=self.client)
        try:
            return await generator.generate_and_push_readmes(payload)
        finally:
            await generator.close()

    # Placeholder for the tree inspection tool – not fully implemented now
    async def inspect_repo_tree(self, owner: str, repo: str, branch: Optional[str] = None) -> RepoTreeOutput:
        # In a real implementation we would fetch the complete file tree via the GitHub API.
        # For now we return an empty placeholder.
        return RepoTreeOutput(files=[], directories=[], default_branch=branch or "main")

    async def close(self):
        if self.client is not None:
            await self.client.close()
