"""Pull requests: list, create, update, merge, reviews – plus AI descriptions and AI reviews."""
import asyncio
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from src.common import (
    JsonList, NumberInput, RepoIdentifier, ServerBase, StrList, _confirm, _require_confirm, _text, drop_none, qname,
)
from src.github_client import GitHubAPIError
from src.issues import CommentInfo, CommentInput, _comment
from src.readme_generator import _is_secret

# What the LLM sees of a diff: the whole diff is capped, and so is every file's patch.
MAX_DIFF_CHARS = 24_000
MAX_FILE_PATCH_CHARS = 4_000
# mergeable is computed in the background on GitHub; ask again a few times
MERGEABLE_POLLS = 4
MERGEABLE_POLL_DELAY = 1.5

PR_DESCRIPTION_SYSTEM = (
    "You write pull request descriptions. You get the commits and the diff between two branches. "
    'Answer with JSON only: {"title": "...", "summary": "...", "changes": ["..."], "testing": ["..."]}. '
    "title: short, imperative, max 72 characters (a conventional-commit prefix such as feat:/fix:/docs: is welcome). "
    "summary: 1-3 sentences on what changes and why. changes: one bullet per meaningful change, naming files "
    "where useful. testing: how a reviewer can check it (commands, manual steps); say 'Not tested' if nothing "
    "suggests tests. Only describe what the diff shows."
)
REVIEW_SYSTEM = (
    "You are a careful senior code reviewer. Review the pull request diff for bugs, security problems, "
    "missing error handling, unclear code and missing tests. Answer with JSON only: "
    '{"summary": "...", "findings": [{"file": "path", "line": 12, "severity": "high" | "medium" | "low", '
    '"comment": "..."}]}. "line" is a line number in the NEW version of the file that appears in the diff '
    "(a line starting with '+' or ' '). Report only real, specific problems – no praise, no style nitpicks, "
    "at most 15 findings. Return an empty findings list if the change looks fine."
)


# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------
class PRInfo(BaseModel):
    number: int
    title: str
    state: str
    draft: bool = False
    merged: bool = False
    head: Optional[str] = None
    base: Optional[str] = None
    user: Optional[str] = None
    html_url: Optional[str] = None
    body: Optional[str] = None
    mergeable: Optional[bool] = None
    mergeable_state: Optional[str] = None


class PRFile(BaseModel):
    filename: str
    status: str
    additions: int = 0
    deletions: int = 0


class ReviewInfo(BaseModel):
    id: int
    user: Optional[str] = None
    state: str
    body: Optional[str] = None
    submitted_at: Optional[str] = None


class PRDetails(PRInfo):
    files: List[PRFile] = []
    requested_reviewers: List[str] = []
    reviews: List[ReviewInfo] = []
    review_status: str = "no reviews"  # approved / changes requested / commented / review required / no reviews


class PRDraft(BaseModel):
    owner: str
    repo: str
    head: str
    base: str
    title: str
    body: str
    files_changed: int = 0
    truncated: bool = False  # the diff was too big and the AI saw only part of it

    def follow_up_args(self) -> Dict[str, Any]:
        return {"owner": self.owner, "repo": self.repo, "title": self.title, "head": self.head,
                "base": self.base, "body": self.body}


class Finding(BaseModel):
    file: str
    line: Optional[int] = None
    severity: Literal["high", "medium", "low"] = "medium"
    comment: str


class PRReview(BaseModel):
    owner: str
    repo: str
    number: int
    summary: str = ""
    findings: List[Finding] = []
    truncated: bool = False

    def follow_up_args(self) -> Dict[str, Any]:
        comments = [{"path": f.file, "line": f.line, "body": f"**{f.severity}**: {f.comment}"}
                    for f in self.findings if f.line]
        unplaced = [f"- `{f.file}` (**{f.severity}**): {f.comment}" for f in self.findings if not f.line]
        body = "\n\n".join(part for part in (self.summary, "\n".join(unplaced)) if part) or "Automated review"
        return {"owner": self.owner, "repo": self.repo, "number": self.number, "event": "COMMENT",
                "body": body, "comments": comments}


def _pr(data: Dict[str, Any]) -> PRInfo:
    return PRInfo(
        number=data["number"], title=data.get("title", ""), state=data.get("state", "open"),
        draft=data.get("draft", False), merged=bool(data.get("merged") or data.get("merged_at")),
        head=(data.get("head") or {}).get("ref"), base=(data.get("base") or {}).get("ref"),
        user=(data.get("user") or {}).get("login"), html_url=data.get("html_url"), body=data.get("body"),
        mergeable=data.get("mergeable"), mergeable_state=data.get("mergeable_state"),
    )


def _review(data: Dict[str, Any]) -> ReviewInfo:
    return ReviewInfo(id=data["id"], user=(data.get("user") or {}).get("login"), state=data.get("state", ""),
                      body=data.get("body"), submitted_at=data.get("submitted_at"))


def review_status(reviews: List[ReviewInfo], requested: List[str]) -> str:
    """Overall status from each reviewer's latest decisive review."""
    latest: Dict[str, str] = {}
    for r in reviews:
        if r.state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") or r.user not in latest:
            latest[r.user or "?"] = r.state
    states = set(latest.values())
    if "CHANGES_REQUESTED" in states:
        return "changes requested"
    if "APPROVED" in states:
        return "approved" if not requested else "approved, more reviews requested"
    if requested:
        return "review required"
    return "commented" if "COMMENTED" in states else "no reviews"


def diff_context(files: List[Dict[str, Any]], budget: int = MAX_DIFF_CHARS) -> Tuple[str, bool]:
    """Diff text for the LLM: full patches while they fit, a one-line summary per file after that.

    Returns (text, truncated). Files that may hold secrets are listed but never shown.
    """
    parts, summaries, used, truncated = [], [], 0, False
    for f in files:
        name = f.get("filename", "?")
        stats = f"{name} ({f.get('status', 'modified')}, +{f.get('additions', 0)} -{f.get('deletions', 0)})"
        patch = f.get("patch") or ""
        if _is_secret(name) or not patch:
            summaries.append(stats + (" – content hidden" if _is_secret(name) else " – no text diff"))
            continue
        if len(patch) > MAX_FILE_PATCH_CHARS:
            patch, truncated = patch[:MAX_FILE_PATCH_CHARS] + "\n... (patch truncated)", True
        block = f"--- {stats}\n{patch}\n"
        if used + len(block) > budget:
            summaries.append(stats + " – diff not shown (too large)")
            truncated = True
            continue
        parts.append(block)
        used += len(block)
    text = "\n".join(parts)
    if summaries:
        text += "\n\nOther changed files:\n" + "\n".join(f"- {s}" for s in summaries)
    return text, truncated


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------
class ListPRsInput(RepoIdentifier):
    state: Literal["open", "closed", "all"] = Field("open", title="State", description="Which pull requests to list")
    base: Optional[str] = Field(None, title="Base branch (optional)", description="Only PRs into this branch")
    head: Optional[str] = Field(None, title="Head branch (optional)", description="Only PRs from this branch")
    limit: int = Field(30, ge=1, title="Limit", description="Maximum number of pull requests to return")


class CreatePRInput(RepoIdentifier):
    title: str = Field(title="Title", description="Pull request title")
    head: str = Field(title="Head branch", description="Branch with the changes")
    base: Optional[str] = Field(None, title="Base branch (optional)", description="Branch to merge into; empty = default branch")
    body: Optional[str] = _text("Description (optional)", "Pull request description in Markdown")
    draft: bool = Field(False, title="Draft", description="Open as a draft pull request")


class UpdatePRInput(NumberInput):
    title: Optional[str] = Field(None, title="New title (optional)", description="Empty = keep")
    body: Optional[str] = _text("New description (optional)", "Empty = keep")
    base: Optional[str] = Field(None, title="New base branch (optional)", description="Empty = keep")


class MergePRInput(NumberInput):
    method: Literal["merge", "squash", "rebase"] = Field("merge", title="Merge method", description="merge, squash or rebase")
    commit_title: Optional[str] = Field(None, title="Commit title (optional)", description="Empty = GitHub's default")
    delete_branch_after: bool = Field(False, title="Delete branch after merge",
                                      description="Delete the head branch once merged")
    confirm: bool = _confirm("the pull request is merged into its base branch")


class RequestReviewersInput(NumberInput):
    reviewers: StrList = Field(default_factory=list, title="Reviewers", description="Comma-separated usernames")
    team_reviewers: StrList = Field(default_factory=list, title="Team reviewers (optional)",
                                    description="Comma-separated team slugs (organisation repos)")


class CreateReviewInput(NumberInput):
    event: Literal["APPROVE", "REQUEST_CHANGES", "COMMENT"] = Field(
        "COMMENT", title="Review", description="APPROVE, REQUEST_CHANGES or COMMENT",
    )
    body: Optional[str] = _text("Review text (optional)", "Overall review comment (required for REQUEST_CHANGES)")
    comments: Optional[JsonList] = Field(
        None, title="Inline comments (optional, JSON)",
        description='JSON list such as [{"path": "app.py", "line": 3, "body": "..."}]',
        json_schema_extra={"multiline": True, "json": True},
    )


class DraftPRInput(RepoIdentifier):
    head: str = Field(title="Head branch", description="Branch with the changes")
    base: Optional[str] = Field(None, title="Base branch (optional)", description="Empty = default branch")


# ---------------------------------------------------------------------------
# Server methods
# ---------------------------------------------------------------------------
class PullsMixin(ServerBase):
    async def list_prs(self, payload: ListPRsInput) -> List[PRInfo]:
        params: Dict[str, Any] = {"state": payload.state}
        if payload.base:
            params["base"] = payload.base
        if payload.head:
            # GitHub filters by "user:branch"
            params["head"] = payload.head if ":" in payload.head else f"{payload.owner}:{payload.head}"
        data = await self.client.paginate(f"/repos/{payload.owner}/{payload.repo}/pulls", params=params,
                                          limit=payload.limit)
        return [_pr(p) for p in data]

    async def _get_pr(self, owner: str, repo: str, number: int) -> Dict[str, Any]:
        return await self.client.request("GET", f"/repos/{owner}/{repo}/pulls/{number}")

    async def get_pr(self, payload: NumberInput) -> PRDetails:
        base_url = f"/repos/{payload.owner}/{payload.repo}/pulls/{payload.number}"
        data = await self._get_pr(payload.owner, payload.repo, payload.number)
        files = await self.client.paginate(f"{base_url}/files")
        reviews = [_review(r) for r in await self.client.paginate(f"{base_url}/reviews")]
        requested = [u["login"] for u in data.get("requested_reviewers") or []]
        return PRDetails(
            **_pr(data).model_dump(),
            files=[PRFile(**{k: f.get(k, 0 if k in ("additions", "deletions") else "") for k in PRFile.model_fields})
                   for f in files],
            requested_reviewers=requested,
            reviews=reviews,
            review_status=review_status(reviews, requested),
        )

    async def create_pr(self, payload: CreatePRInput) -> PRInfo:
        base = payload.base or await self._default_branch(payload.owner, payload.repo)
        body = {"title": payload.title, "head": payload.head, "base": base, "body": payload.body or "",
                "draft": payload.draft}
        return _pr(await self.client.request("POST", f"/repos/{payload.owner}/{payload.repo}/pulls", json=body))

    async def _patch_pr(self, payload: NumberInput, body: Dict[str, Any]) -> PRInfo:
        url = f"/repos/{payload.owner}/{payload.repo}/pulls/{payload.number}"
        return _pr(await self.client.request("PATCH", url, json=body))

    async def update_pr(self, payload: UpdatePRInput) -> PRInfo:
        body = drop_none({"title": payload.title, "body": payload.body, "base": payload.base})
        if not body:
            raise ValueError("Nothing to change – give a title, description or base branch")
        return await self._patch_pr(payload, body)

    async def close_pr(self, payload: NumberInput) -> PRInfo:
        return await self._patch_pr(payload, {"state": "closed"})

    async def reopen_pr(self, payload: NumberInput) -> PRInfo:
        return await self._patch_pr(payload, {"state": "open"})

    async def _failing_checks(self, owner: str, repo: str, sha: str) -> List[str]:
        failing = []
        try:
            runs = await self.client.paginate(f"/repos/{owner}/{repo}/commits/{sha}/check-runs")
            failing += [r["name"] for r in runs
                        if r.get("conclusion") in ("failure", "timed_out", "cancelled", "action_required")]
            pending = [r["name"] for r in runs if r.get("status") != "completed"]
            failing += [f"{name} (still running)" for name in pending]
            status = await self.client.request("GET", f"/repos/{owner}/{repo}/commits/{sha}/status")
            failing += [s["context"] for s in status.get("statuses", []) if s.get("state") in ("failure", "error")]
        except GitHubAPIError:
            pass
        return failing

    async def _check_mergeable(self, payload: NumberInput) -> Dict[str, Any]:
        """Return the PR once GitHub says it can be merged, otherwise raise a clear error."""
        target = f"PR #{payload.number} of {payload.owner}/{payload.repo}"
        for attempt in range(MERGEABLE_POLLS):
            data = await self._get_pr(payload.owner, payload.repo, payload.number)
            if data.get("merged"):
                raise ValueError(f"{target} is already merged")
            if data.get("state") != "open":
                raise ValueError(f"{target} is closed – reopen it first")
            if data.get("mergeable") is not None:
                break
            await asyncio.sleep(MERGEABLE_POLL_DELAY)
        else:
            raise ValueError(f"GitHub is still checking whether {target} can be merged – try again in a minute")
        state = data.get("mergeable_state")
        if data.get("draft") or state == "draft":
            raise ValueError(f"{target} is a draft – mark it ready for review first")
        if data["mergeable"] is False or state == "dirty":
            raise ValueError(f"{target} has merge conflicts with '{(data.get('base') or {}).get('ref')}'. "
                             "Resolve them (merge the base branch into the head branch) and try again.")
        if state == "blocked":
            failing = await self._failing_checks(payload.owner, payload.repo, (data.get("head") or {}).get("sha", ""))
            reason = (f"required checks are not passing: {', '.join(failing)}" if failing
                      else "branch protection rules are not met (required reviews or checks)")
            raise ValueError(f"{target} cannot be merged yet – {reason}")
        if state == "behind":
            raise ValueError(f"{target} is behind its base branch and the branch rules require it to be up to date – "
                             "update the branch first")
        return data

    async def merge_pr(self, payload: MergePRInput) -> Dict[str, Any]:
        _require_confirm(payload, "Merging a pull request")
        data = await self._check_mergeable(payload)
        body = drop_none({"merge_method": payload.method, "commit_title": payload.commit_title})
        url = f"/repos/{payload.owner}/{payload.repo}/pulls/{payload.number}/merge"
        try:
            merged = await self.client.request("PUT", url, json=body)
        except GitHubAPIError as exc:
            if exc.status_code in (405, 409):
                raise ValueError(f"GitHub refused the merge: {exc}") from None
            raise
        result: Dict[str, Any] = {"status": "merged", "number": payload.number, "method": payload.method,
                                  "sha": merged.get("sha")}
        if payload.delete_branch_after:
            result["branch_deleted"] = await self._delete_head_branch(payload, data)
        return result

    async def _delete_head_branch(self, payload: NumberInput, data: Dict[str, Any]) -> Any:
        head = data.get("head") or {}
        branch = head.get("ref")
        head_repo = (head.get("repo") or {}).get("full_name")
        if head_repo and head_repo.lower() != f"{payload.owner}/{payload.repo}".lower():
            return f"not deleted – '{branch}' lives in the fork {head_repo}"
        repo = await self.client.get_repo(payload.owner, payload.repo)
        if branch == repo.default_branch:
            return "not deleted – it is the default branch"
        if (await self.client.get_branch(payload.owner, payload.repo, branch)).protected:
            return "not deleted – the branch is protected"
        await self.client.delete_branch(payload.owner, payload.repo, branch)
        return branch

    async def request_reviewers(self, payload: RequestReviewersInput) -> PRInfo:
        if not payload.reviewers and not payload.team_reviewers:
            raise ValueError("Give at least one reviewer")
        url = f"/repos/{payload.owner}/{payload.repo}/pulls/{payload.number}/requested_reviewers"
        body = {"reviewers": payload.reviewers, "team_reviewers": payload.team_reviewers}
        return _pr(await self.client.request("POST", url, json=body))

    async def list_reviews(self, payload: NumberInput) -> List[ReviewInfo]:
        url = f"/repos/{payload.owner}/{payload.repo}/pulls/{payload.number}/reviews"
        return [_review(r) for r in await self.client.paginate(url)]

    async def create_review(self, payload: CreateReviewInput) -> ReviewInfo:
        if payload.event == "REQUEST_CHANGES" and not payload.body:
            raise ValueError("REQUEST_CHANGES needs a review text")
        url = f"/repos/{payload.owner}/{payload.repo}/pulls/{payload.number}/reviews"
        body: Dict[str, Any] = {"event": payload.event, "body": payload.body or ""}
        comments = [c for c in payload.comments or [] if c.get("path") and c.get("body")]
        if comments:
            body["comments"] = [{"path": c["path"], "line": int(c["line"]), "side": "RIGHT", "body": c["body"]}
                                if c.get("line") else {"path": c["path"], "body": c["body"], "subject_type": "file"}
                                for c in comments]
        try:
            return _review(await self.client.request("POST", url, json=body))
        except GitHubAPIError as exc:
            if exc.status_code != 422 or not comments:
                raise
        # A line outside the diff makes GitHub reject the whole review: put the comments in the body instead
        listed = "\n".join(f"- `{c['path']}`" + (f" line {c['line']}" if c.get("line") else "") + f": {c['body']}"
                           for c in comments)
        body = {"event": payload.event, "body": "\n\n".join(p for p in (payload.body, listed) if p)}
        return _review(await self.client.request("POST", url, json=body))

    async def comment_pr(self, payload: CommentInput) -> CommentInfo:
        # Conversation comments on a PR go through the issues API
        url = f"/repos/{payload.owner}/{payload.repo}/issues/{payload.number}/comments"
        return _comment(await self.client.request("POST", url, json={"body": payload.body}))

    # AI -------------------------------------------------------------------
    async def _compare(self, owner: str, repo: str, base: str, head: str) -> Dict[str, Any]:
        return await self.client.request("GET", f"/repos/{owner}/{repo}/compare/{qname(base)}...{qname(head)}")

    async def draft_pr_description(self, payload: DraftPRInput) -> PRDraft:
        """Read the diff between two branches and write a title and description (nothing is created)."""
        base = payload.base or await self._default_branch(payload.owner, payload.repo)
        compare = await self._compare(payload.owner, payload.repo, base, payload.head)
        files = compare.get("files") or []
        if not files:
            raise ValueError(f"'{payload.head}' has no file changes compared with '{base}'")
        diff, truncated = diff_context(files)
        commits = "\n".join(f"- {(c.get('commit') or {}).get('message', '').splitlines()[0]}"
                            for c in (compare.get("commits") or [])[:50] if (c.get("commit") or {}).get("message"))
        user = (f"Repository: {payload.owner}/{payload.repo}\nMerging '{payload.head}' into '{base}'\n\n"
                f"Commits:\n{commits or '(none)'}\n\nDiff:\n{diff}")
        data = await asyncio.to_thread(self._ai_json, PR_DESCRIPTION_SYSTEM, user, 2000)
        if not isinstance(data, dict) or not data.get("title"):
            raise RuntimeError("The AI did not return a pull request title")
        body = [f"## Summary\n\n{str(data.get('summary') or '').strip()}"]
        if data.get("changes"):
            body.append("## Changes\n\n" + "\n".join(f"- {c}" for c in data["changes"]))
        if data.get("testing"):
            body.append("## Testing\n\n" + "\n".join(f"- {t}" for t in data["testing"]))
        return PRDraft(owner=payload.owner, repo=payload.repo, head=payload.head, base=base,
                       title=str(data["title"]).strip()[:256], body="\n\n".join(body) + "\n",
                       files_changed=len(files), truncated=truncated)

    async def review_pr(self, payload: NumberInput) -> PRReview:
        """AI review of a PR's diff; returns findings and posts nothing."""
        url = f"/repos/{payload.owner}/{payload.repo}/pulls/{payload.number}"
        pr = await self._get_pr(payload.owner, payload.repo, payload.number)
        files = await self.client.paginate(f"{url}/files")
        if not files:
            raise ValueError(f"PR #{payload.number} has no changed files")
        diff, truncated = diff_context(files)
        user = (f"Pull request #{payload.number}: {pr.get('title', '')}\n\n{pr.get('body') or ''}\n\nDiff:\n{diff}")
        data = await asyncio.to_thread(self._ai_json, REVIEW_SYSTEM, user, 3000)
        if not isinstance(data, dict):
            raise RuntimeError("The AI review was not a JSON object")
        changed = {f["filename"] for f in files}
        findings = []
        for item in data.get("findings") or []:
            if not isinstance(item, dict) or item.get("file") not in changed or not item.get("comment"):
                continue  # only findings about files in this PR
            line = item.get("line")
            severity = str(item.get("severity", "medium")).lower()
            findings.append(Finding(file=item["file"], line=int(line) if str(line).isdigit() else None,
                                    severity=severity if severity in ("high", "medium", "low") else "medium",
                                    comment=str(item["comment"]).strip()))
        return PRReview(owner=payload.owner, repo=payload.repo, number=payload.number,
                        summary=str(data.get("summary") or "").strip(), findings=findings, truncated=truncated)
