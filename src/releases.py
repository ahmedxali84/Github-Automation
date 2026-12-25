"""Tags and releases – plus AI release notes and semantic-version suggestions."""
import asyncio
import mimetypes
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from src.common import RepoIdentifier, ServerBase, _confirm, _require_confirm, _text, drop_none, qname
from src.github_client import GitHubAPIError

# Release assets are read into memory before upload; bigger files belong in git LFS or a CDN.
MAX_ASSET_BYTES = 500 * 1024 * 1024
# GitHub's compare API returns at most 250 commits
MAX_CHANGELOG_COMMITS = 250
SECTIONS = ("Breaking changes", "Features", "Fixes", "Docs", "Other")
SEMVER = re.compile(r"^(?P<prefix>v?)(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$")

CHANGELOG_SYSTEM = (
    "You write release notes for a GitHub release from a grouped list of merged pull requests and commits. "
    "Write GitHub Markdown: a one or two sentence overview, then one '## ' section per non-empty group "
    "(keep the group names and order you are given), each a bullet list. Rewrite entries so users understand "
    "them, keep PR numbers like (#12), merge duplicates, and leave out pure noise (merge commits, typo fixes "
    "in comments). Never invent changes. Output only the Markdown."
)


class TagInfo(BaseModel):
    name: str
    sha: Optional[str] = None


class AssetInfo(BaseModel):
    id: int
    name: str
    size: int = 0
    download_count: int = 0
    browser_download_url: Optional[str] = None


class ReleaseInfo(BaseModel):
    id: int
    tag_name: str
    name: Optional[str] = None
    draft: bool = False
    prerelease: bool = False
    body: Optional[str] = None
    html_url: Optional[str] = None
    published_at: Optional[str] = None
    assets: List[AssetInfo] = []


class VersionSuggestion(BaseModel):
    current: Optional[str] = None
    suggested: str
    bump: str  # "major", "minor", "patch" or "initial"
    reason: str


class ChangelogDraft(BaseModel):
    owner: str
    repo: str
    from_tag: Optional[str] = None
    to_ref: str
    sections: Dict[str, List[str]]
    suggested_version: str
    bump: str
    notes: str
    ai_used: bool = False
    note: Optional[str] = None

    def follow_up_args(self) -> Dict[str, Any]:
        return {"owner": self.owner, "repo": self.repo, "tag": self.suggested_version, "name": self.suggested_version,
                "body": self.notes, "target": self.to_ref}


def _release(data: Dict[str, Any]) -> ReleaseInfo:
    return ReleaseInfo(
        id=data["id"], tag_name=data["tag_name"], name=data.get("name"), draft=data.get("draft", False),
        prerelease=data.get("prerelease", False), body=data.get("body"), html_url=data.get("html_url"),
        published_at=data.get("published_at"),
        assets=[AssetInfo(**{k: a.get(k) for k in AssetInfo.model_fields if a.get(k) is not None})
                for a in data.get("assets") or []],
    )


# ---------------------------------------------------------------------------
# Change classification and semantic versioning (pure functions)
# ---------------------------------------------------------------------------
def classify(title: str, labels: Optional[List[str]] = None) -> str:
    """Section for one change, from its conventional-commit prefix or its labels."""
    labels = [lab.lower() for lab in labels or []]
    text = title.strip()
    prefix = re.match(r"^(\w+)(\([^)]*\))?(!)?:", text)
    kind = prefix.group(1).lower() if prefix else ""
    if (prefix and prefix.group(3)) or "breaking change" in text.lower() or "breaking" in labels:
        return "Breaking changes"
    if kind in ("feat", "feature") or {"feature", "enhancement"} & set(labels):
        return "Features"
    if kind in ("fix", "bugfix", "hotfix") or "bug" in labels:
        return "Fixes"
    if kind == "docs" or {"docs", "documentation"} & set(labels):
        return "Docs"
    return "Other"


def suggest_version(current: Optional[str], sections: Dict[str, List[str]]) -> Tuple[str, str, str]:
    """(next version, bump, reason) from the latest tag and the kinds of change since it."""
    if not current:
        return "v0.1.0", "initial", "no earlier version tag – starting at v0.1.0"
    match = SEMVER.match(current.strip())
    if not match:
        return current, "none", f"'{current}' is not a semantic version (like v1.2.3) – choose the next tag yourself"
    prefix, major, minor, patch = match["prefix"], int(match["major"]), int(match["minor"]), int(match["patch"])
    if sections.get("Breaking changes"):
        # Before 1.0.0 a breaking change bumps the minor version (semver item 4)
        if major == 0:
            return f"{prefix}0.{minor + 1}.0", "minor", "breaking changes (pre-1.0, so a minor bump)"
        return f"{prefix}{major + 1}.0.0", "major", "breaking changes"
    if sections.get("Features"):
        return f"{prefix}{major}.{minor + 1}.0", "minor", "new features"
    if any(sections.get(s) for s in ("Fixes", "Docs", "Other")):
        return f"{prefix}{major}.{minor}.{patch + 1}", "patch", "fixes and other changes only"
    return current, "none", "no changes since the last version"


def render_notes(sections: Dict[str, List[str]]) -> str:
    parts = [f"## {name}\n\n" + "\n".join(f"- {entry}" for entry in sections[name]) for name in SECTIONS if sections.get(name)]
    return "\n\n".join(parts) + "\n" if parts else "No changes.\n"


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------
class CreateTagInput(RepoIdentifier):
    tag: str = Field(title="Tag", description="Tag name, e.g. v1.2.0")
    ref: Optional[str] = Field(None, title="Branch or commit (optional)", description="What to tag; empty = the default branch")


class DeleteTagInput(RepoIdentifier):
    tag: str = Field(title="Tag", description="Tag to delete")
    confirm: bool = _confirm("the tag is deleted")


class ListReleasesInput(RepoIdentifier):
    limit: int = Field(30, ge=1, title="Limit", description="Maximum number of releases to return")


class TagNameInput(RepoIdentifier):
    tag: str = Field(title="Tag", description="Tag of the release, e.g. v1.2.0")


class CreateReleaseInput(TagNameInput):
    name: Optional[str] = Field(None, title="Title (optional)", description="Release title; empty = the tag")
    body: Optional[str] = _text("Release notes (optional)", "Release notes in Markdown")
    target: Optional[str] = Field(None, title="Target (optional)",
                                  description="Branch or commit for a new tag; empty = the default branch")
    draft: bool = Field(False, title="Draft", description="Save as a draft instead of publishing")
    prerelease: bool = Field(False, title="Pre-release", description="Mark as a pre-release")
    generate_notes: bool = Field(False, title="Generate notes", description="Let GitHub add notes from merged PRs")


class UpdateReleaseInput(TagNameInput):
    name: Optional[str] = Field(None, title="New title (optional)", description="Empty = keep")
    body: Optional[str] = _text("New notes (optional)", "Empty = keep")
    draft: Optional[bool] = Field(None, title="Draft (empty = keep)", description="false publishes a draft")
    prerelease: Optional[bool] = Field(None, title="Pre-release (empty = keep)", description="true or false")


class DeleteReleaseInput(TagNameInput):
    delete_tag: bool = Field(False, title="Also delete the tag", description="Delete the git tag as well")
    confirm: bool = _confirm("the release (and its assets) are deleted")


class UploadAssetInput(TagNameInput):
    local_path: str = Field(title="Local file", description="File on this computer to attach",
                            json_schema_extra={"file": True})
    name: Optional[str] = Field(None, title="Asset name (optional)", description="Empty = the file name")


class ChangelogInput(RepoIdentifier):
    from_tag: Optional[str] = Field(None, title="From tag (optional)", description="Empty = the latest release")
    to_ref: Optional[str] = Field(None, title="To (optional)", description="Branch, tag or commit; empty = the default branch")
    use_ai: bool = Field(True, title="Write notes with AI", description="false = plain grouped list (no Groq key needed)")


class VersionInput(RepoIdentifier):
    from_tag: Optional[str] = Field(None, title="From tag (optional)", description="Empty = the latest release")
    to_ref: Optional[str] = Field(None, title="To (optional)", description="Empty = the default branch")


# ---------------------------------------------------------------------------
# Server methods
# ---------------------------------------------------------------------------
class ReleasesMixin(ServerBase):
    # Tags -------------------------------------------------------------------
    async def list_tags(self, payload: RepoIdentifier) -> List[TagInfo]:
        data = await self.client.paginate(f"/repos/{payload.owner}/{payload.repo}/tags")
        return [TagInfo(name=t["name"], sha=(t.get("commit") or {}).get("sha")) for t in data]

    async def _resolve_sha(self, owner: str, repo: str, ref: Optional[str]) -> str:
        if ref and re.fullmatch(r"[0-9a-f]{40}", ref):
            return ref
        return await self.client.branch_sha(owner, repo, ref or await self._default_branch(owner, repo))

    async def create_tag(self, payload: CreateTagInput) -> TagInfo:
        """A lightweight tag (a ref pointing at a commit)."""
        sha = await self._resolve_sha(payload.owner, payload.repo, payload.ref)
        try:
            await self.client.request("POST", f"/repos/{payload.owner}/{payload.repo}/git/refs",
                                      json={"ref": f"refs/tags/{payload.tag}", "sha": sha})
        except GitHubAPIError as exc:
            if exc.status_code == 422:
                raise ValueError(f"Tag '{payload.tag}' already exists in {payload.owner}/{payload.repo}") from None
            raise
        return TagInfo(name=payload.tag, sha=sha)

    async def delete_tag(self, payload: DeleteTagInput) -> Dict[str, Any]:
        _require_confirm(payload, "Deleting a tag")
        await self.client.request("DELETE", f"/repos/{payload.owner}/{payload.repo}/git/refs/tags/{qname(payload.tag)}")
        return {"status": "deleted", "tag": payload.tag, "repo": f"{payload.owner}/{payload.repo}"}

    # Releases ---------------------------------------------------------------
    async def list_releases(self, payload: ListReleasesInput) -> List[ReleaseInfo]:
        data = await self.client.paginate(f"/repos/{payload.owner}/{payload.repo}/releases", limit=payload.limit)
        return [_release(r) for r in data]

    async def get_latest_release(self, payload: RepoIdentifier) -> ReleaseInfo:
        try:
            return _release(await self.client.request("GET", f"/repos/{payload.owner}/{payload.repo}/releases/latest"))
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise ValueError(f"{payload.owner}/{payload.repo} has no published release yet") from None
            raise

    async def _release_by_tag(self, payload: TagNameInput) -> Dict[str, Any]:
        """Find a release by its tag; drafts are not served by /releases/tags, so the list is searched too."""
        base = f"/repos/{payload.owner}/{payload.repo}/releases"
        try:
            return await self.client.request("GET", f"{base}/tags/{qname(payload.tag)}")
        except GitHubAPIError as exc:
            if exc.status_code != 404:
                raise
        for release in await self.client.paginate(base):
            if release["tag_name"] == payload.tag:
                return release
        raise ValueError(f"No release with the tag '{payload.tag}' in {payload.owner}/{payload.repo}")

    async def create_release(self, payload: CreateReleaseInput) -> ReleaseInfo:
        body = drop_none({
            "tag_name": payload.tag, "name": payload.name or payload.tag, "body": payload.body,
            "target_commitish": payload.target, "draft": payload.draft, "prerelease": payload.prerelease,
            "generate_release_notes": payload.generate_notes,
        })
        try:
            data = await self.client.request("POST", f"/repos/{payload.owner}/{payload.repo}/releases", json=body)
        except GitHubAPIError as exc:
            if exc.status_code == 422 and "already_exists" in str(exc):
                raise ValueError(f"A release for '{payload.tag}' already exists – use update_release") from None
            raise
        return _release(data)

    async def update_release(self, payload: UpdateReleaseInput) -> ReleaseInfo:
        release = await self._release_by_tag(payload)
        body = drop_none({"name": payload.name, "body": payload.body, "draft": payload.draft,
                          "prerelease": payload.prerelease})
        if not body:
            raise ValueError("Nothing to change – give a title, notes, draft or pre-release")
        url = f"/repos/{payload.owner}/{payload.repo}/releases/{release['id']}"
        return _release(await self.client.request("PATCH", url, json=body))

    async def delete_release(self, payload: DeleteReleaseInput) -> Dict[str, Any]:
        _require_confirm(payload, "Deleting a release")
        release = await self._release_by_tag(payload)
        await self.client.request("DELETE", f"/repos/{payload.owner}/{payload.repo}/releases/{release['id']}")
        result: Dict[str, Any] = {"status": "deleted", "release": payload.tag}
        if payload.delete_tag:
            await self.delete_tag(DeleteTagInput(owner=payload.owner, repo=payload.repo, tag=payload.tag, confirm=True))
            result["tag_deleted"] = True
        return result

    async def upload_release_asset(self, payload: UploadAssetInput) -> AssetInfo:
        local = Path(payload.local_path).expanduser()
        if not local.is_file():
            raise ValueError(f"Local file not found: {local}")
        size = local.stat().st_size
        if size > MAX_ASSET_BYTES:
            raise ValueError(f"{local.name} is {size / 2**20:.0f} MB; assets over {MAX_ASSET_BYTES // 2**20} MB "
                             "must be uploaded on github.com")
        release = await self._release_by_tag(payload)
        name = payload.name or local.name
        if any(a.get("name") == name for a in release.get("assets") or []):
            raise ValueError(f"The release '{payload.tag}' already has an asset called '{name}'")
        # upload_url is a URI template: https://uploads.github.com/repos/o/r/releases/1/assets{?name,label}
        url = release["upload_url"].split("{", 1)[0] + f"?name={qname(name)}"
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        data = await self.client.upload(url, local.read_bytes(), content_type)
        return AssetInfo(**{k: data.get(k) for k in AssetInfo.model_fields if data.get(k) is not None})

    # Changelog / versions ---------------------------------------------------
    async def _latest_version_tag(self, owner: str, repo: str) -> Optional[str]:
        try:
            return (await self.client.request("GET", f"/repos/{owner}/{repo}/releases/latest"))["tag_name"]
        except GitHubAPIError as exc:
            if exc.status_code != 404:
                raise
        # No release yet: fall back to the newest tag that looks like a version
        tags = [t["name"] for t in await self.client.paginate(f"/repos/{owner}/{repo}/tags", limit=100)]
        versions = [t for t in tags if SEMVER.match(t)]
        return max(versions, key=lambda t: tuple(int(x) for x in SEMVER.match(t).group(2, 3, 4)), default=None)

    async def _collect_changes(self, owner: str, repo: str, from_tag: Optional[str],
                               to_ref: Optional[str]) -> Tuple[Optional[str], str, Dict[str, List[str]]]:
        """(from_tag, to_ref, sections): merged PRs and commits since *from_tag*, grouped by kind."""
        to_ref = to_ref or await self._default_branch(owner, repo)
        from_tag = from_tag or await self._latest_version_tag(owner, repo)
        if from_tag:
            compare = await self.client.request("GET", f"/repos/{owner}/{repo}/compare/{qname(from_tag)}...{qname(to_ref)}")
            commits = compare.get("commits") or []
        else:
            commits = await self.client.paginate(f"/repos/{owner}/{repo}/commits", params={"sha": to_ref},
                                                 limit=MAX_CHANGELOG_COMMITS)
        shas = {c["sha"] for c in commits}
        prs = await self.client.paginate(f"/repos/{owner}/{repo}/pulls", params={"state": "closed", "base": to_ref},
                                         limit=200)
        merged = [p for p in prs if p.get("merged_at") and p.get("merge_commit_sha") in shas]
        sections: Dict[str, List[str]] = {name: [] for name in SECTIONS}
        pr_titles = set()
        for pr in merged:
            labels = [lab["name"] if isinstance(lab, dict) else lab for lab in pr.get("labels") or []]
            sections[classify(pr["title"], labels)].append(f"{pr['title']} (#{pr['number']})")
            pr_titles.add(pr["title"].strip().lower())
        merge_shas = {p["merge_commit_sha"] for p in merged}
        for c in commits:
            message = (c.get("commit") or {}).get("message", "")
            title = message.splitlines()[0].strip() if message else ""
            if not title or c["sha"] in merge_shas or title.lower() in pr_titles:
                continue
            if title.startswith(("Merge pull request", "Merge branch", "Merge remote-tracking")):
                continue
            section = "Breaking changes" if "BREAKING CHANGE" in message else classify(title)
            sections[section].append(title)
        return from_tag, to_ref, sections

    async def suggest_next_version(self, payload: VersionInput) -> VersionSuggestion:
        from_tag, _, sections = await self._collect_changes(payload.owner, payload.repo, payload.from_tag, payload.to_ref)
        suggested, bump, reason = suggest_version(from_tag, sections)
        return VersionSuggestion(current=from_tag, suggested=suggested, bump=bump, reason=reason)

    async def draft_changelog(self, payload: ChangelogInput) -> ChangelogDraft:
        """Release notes for the changes since the last release (nothing is published)."""
        from_tag, to_ref, sections = await self._collect_changes(payload.owner, payload.repo, payload.from_tag,
                                                                  payload.to_ref)
        suggested, bump, _ = suggest_version(from_tag, sections)
        notes, ai_used, note = render_notes(sections), False, None
        if payload.use_ai and any(sections.values()):
            grouped = "\n\n".join(f"{name}:\n" + "\n".join(f"- {e}" for e in sections[name])
                                  for name in SECTIONS if sections[name])
            user = (f"Repository: {payload.owner}/{payload.repo}\nChanges from {from_tag or 'the first commit'} "
                    f"to {to_ref} (next version {suggested}):\n\n{grouped}")
            from src import llm
            try:
                notes = (await asyncio.to_thread(llm.chat, CHANGELOG_SYSTEM, user, 2500)).strip() + "\n"
                ai_used = True
            except Exception as exc:
                note = f"AI notes failed ({exc}); the grouped list was used instead."
        return ChangelogDraft(owner=payload.owner, repo=payload.repo, from_tag=from_tag, to_ref=to_ref,
                              sections={k: v for k, v in sections.items() if v}, suggested_version=suggested,
                              bump=bump, notes=notes, ai_used=ai_used, note=note)
