"""Issues, comments, labels and milestones – plus the AI issue drafter."""
import asyncio
import re
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

from pydantic import BaseModel, Field, field_validator

from src.common import NumberInput, RepoIdentifier, ServerBase, StrList, _confirm, _require_confirm, _text, drop_none, qname
from src.github_client import GitHubAPIError

# apply_label_set presets: name -> (colour, description)
LABEL_PRESETS: Dict[str, Dict[str, tuple]] = {
    "standard": {
        "bug": ("d73a4a", "Something isn't working"),
        "feature": ("a2eeef", "New feature or request"),
        "docs": ("0075ca", "Improvements or additions to documentation"),
        "good first issue": ("7057ff", "Good for newcomers"),
        "help wanted": ("008672", "Extra attention is needed"),
        "question": ("d876e3", "Further information is requested"),
        "priority: high": ("b60205", "Needs attention soon"),
        "priority: medium": ("fbca04", "Normal priority"),
        "priority: low": ("0e8a16", "Can wait"),
    },
}

DRAFT_ISSUE_SYSTEM = (
    "You turn a rough description into a well-written GitHub issue. Answer with JSON only: "
    '{"kind": "bug" | "feature" | "other", "title": "...", "body": "...", "labels": ["..."]}. '
    "The title is short and specific (max 80 characters). The body is GitHub Markdown. "
    "For a bug use the sections '## Steps to reproduce' (numbered), '## Expected behaviour' and "
    "'## Actual behaviour', plus '## Environment' only if the description mentions one. "
    "For a feature use '## Goal' and '## Tasks' (a - [ ] checklist). "
    "Never invent details the description does not support; write 'TODO' where information is missing. "
    "Pick labels only from the list you are given."
)


# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------
class IssueInfo(BaseModel):
    number: int
    title: str
    state: str
    labels: List[str] = []
    assignees: List[str] = []
    milestone: Optional[str] = None
    comments: int = 0
    locked: bool = False
    user: Optional[str] = None
    body: Optional[str] = None
    html_url: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class CommentInfo(BaseModel):
    id: int
    user: Optional[str] = None
    body: str = ""
    created_at: Optional[str] = None
    html_url: Optional[str] = None


class LabelInfo(BaseModel):
    name: str
    color: str
    description: Optional[str] = None


class MilestoneInfo(BaseModel):
    number: int
    title: str
    state: str
    description: Optional[str] = None
    due_on: Optional[str] = None
    open_issues: int = 0
    closed_issues: int = 0
    html_url: Optional[str] = None


class LabelSetResult(BaseModel):
    preset: str
    created: List[str] = []
    updated: List[str] = []
    unchanged: List[str] = []


class IssueDraft(BaseModel):
    owner: str
    repo: str
    kind: str = "other"
    title: str
    body: str
    labels: List[str] = []

    def follow_up_args(self) -> Dict[str, Any]:
        return {"owner": self.owner, "repo": self.repo, "title": self.title, "body": self.body, "labels": self.labels}


def _issue(data: Dict[str, Any]) -> IssueInfo:
    return IssueInfo(
        number=data["number"],
        title=data.get("title", ""),
        state=data.get("state", "open"),
        labels=[lab["name"] if isinstance(lab, dict) else lab for lab in data.get("labels", [])],
        assignees=[a["login"] for a in data.get("assignees") or []],
        milestone=(data.get("milestone") or {}).get("title"),
        comments=data.get("comments", 0),
        locked=data.get("locked", False),
        user=(data.get("user") or {}).get("login"),
        body=data.get("body"),
        html_url=data.get("html_url"),
        created_at=data.get("created_at"),
        updated_at=data.get("updated_at"),
    )


def _comment(data: Dict[str, Any]) -> CommentInfo:
    return CommentInfo(id=data["id"], user=(data.get("user") or {}).get("login"), body=data.get("body") or "",
                       created_at=data.get("created_at"), html_url=data.get("html_url"))


def _milestone(data: Dict[str, Any]) -> MilestoneInfo:
    return MilestoneInfo(**{k: data.get(k) for k in ("number", "title", "state", "description", "due_on", "html_url")},
                         open_issues=data.get("open_issues", 0), closed_issues=data.get("closed_issues", 0))


def _hex_colour(value: str) -> str:
    value = value.strip().lstrip("#").lower()
    if not re.fullmatch(r"[0-9a-f]{6}", value):
        raise ValueError("colour must be 6 hex digits, e.g. d73a4a")
    return value


def _due_on(value: Optional[str]) -> Optional[str]:
    """"2025-06-30" -> "2025-06-30T00:00:00Z" (GitHub wants a timestamp)."""
    if value and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        return value.strip() + "T00:00:00Z"
    return value or None


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------
class ListIssuesInput(RepoIdentifier):
    state: Literal["open", "closed", "all"] = Field("open", title="State", description="Which issues to list")
    labels: StrList = Field(default_factory=list, title="Labels (optional)",
                            description="Comma-separated; only issues with all of these labels")
    assignee: Optional[str] = Field(None, title="Assignee (optional)",
                                    description='Username, "none" for unassigned or "*" for any')
    limit: int = Field(30, ge=1, title="Limit", description="Maximum number of issues to return")


class CreateIssueInput(RepoIdentifier):
    title: str = Field(title="Title", description="Issue title")
    body: Optional[str] = _text("Body (optional)", "Issue text in Markdown")
    labels: StrList = Field(default_factory=list, title="Labels (optional)", description="Comma-separated label names")
    assignees: StrList = Field(default_factory=list, title="Assignees (optional)", description="Comma-separated usernames")
    milestone: Optional[Union[int, str]] = Field(None, title="Milestone (optional)",
                                                 description="Milestone number or title")


class UpdateIssueInput(NumberInput):
    title: Optional[str] = Field(None, title="New title (optional)", description="Empty = keep")
    body: Optional[str] = _text("New body (optional)", "Empty = keep")
    state: Optional[Literal["open", "closed"]] = Field(None, title="State (empty = keep)", description="open or closed")
    labels: Optional[StrList] = Field(None, title="Labels (optional)",
                                      description="Comma-separated; replaces all labels. Empty = keep")
    assignees: Optional[StrList] = Field(None, title="Assignees (optional)",
                                         description="Comma-separated; replaces all assignees. Empty = keep")

    @field_validator("state", mode="before")
    @classmethod
    def _blank_state(cls, v: Any) -> Any:
        return (v.strip().lower() or None) if isinstance(v, str) else v


class CommentInput(NumberInput):
    body: str = _text("Comment", "Comment text in Markdown", ...)


class LockIssueInput(NumberInput):
    reason: Optional[Literal["off-topic", "too heated", "resolved", "spam"]] = Field(
        None, title="Reason (optional)", description="Why the conversation is locked",
    )


class LabelInput(RepoIdentifier):
    name: str = Field(title="Label", description="Label name")
    color: str = Field("ededed", title="Colour", description='Hex colour without "#", e.g. d73a4a')
    description: Optional[str] = Field(None, title="Description (optional)", description="Short label description")

    @field_validator("color")
    @classmethod
    def _hex(cls, v: str) -> str:
        return _hex_colour(v)


class UpdateLabelInput(RepoIdentifier):
    name: str = Field(title="Label", description="Current label name")
    new_name: Optional[str] = Field(None, title="New name (optional)", description="Empty = keep")
    color: Optional[str] = Field(None, title="Colour (optional)", description='Hex colour without "#"; empty = keep')
    description: Optional[str] = Field(None, title="Description (optional)", description="Empty = keep")

    @field_validator("color")
    @classmethod
    def _hex(cls, v: Optional[str]) -> Optional[str]:
        return _hex_colour(v) if v else None


class DeleteLabelInput(RepoIdentifier):
    name: str = Field(title="Label", description="Label to delete (it is removed from every issue)")
    confirm: bool = _confirm("the label is removed from every issue and pull request")


class ApplyLabelSetInput(RepoIdentifier):
    preset: Literal["standard"] = Field(
        "standard", title="Preset",
        description="standard = bug, feature, docs, good first issue, help wanted, question, priority: high/medium/low",
    )


class ListMilestonesInput(RepoIdentifier):
    state: Literal["open", "closed", "all"] = Field("open", title="State", description="Which milestones to list")


class CreateMilestoneInput(RepoIdentifier):
    title: str = Field(title="Title", description="Milestone title, e.g. v1.0")
    description: Optional[str] = _text("Description (optional)", "What the milestone covers")
    due_on: Optional[str] = Field(None, title="Due date (optional)", description="YYYY-MM-DD")


class UpdateMilestoneInput(RepoIdentifier):
    number: int = Field(ge=1, title="Milestone number", description="Number from list_milestones")
    title: Optional[str] = Field(None, title="New title (optional)", description="Empty = keep")
    description: Optional[str] = _text("Description (optional)", "Empty = keep")
    due_on: Optional[str] = Field(None, title="Due date (optional)", description="YYYY-MM-DD; empty = keep")
    state: Optional[Literal["open", "closed"]] = Field(None, title="State (empty = keep)", description="open or closed")


class MilestoneNumberInput(RepoIdentifier):
    number: int = Field(ge=1, title="Milestone number", description="Number from list_milestones")


class DraftIssueInput(RepoIdentifier):
    description: str = _text("Rough description", "What is wrong or what you want, in your own words", ...)


# ---------------------------------------------------------------------------
# Server methods
# ---------------------------------------------------------------------------
class IssuesMixin(ServerBase):
    def _repo_url(self, p: RepoIdentifier) -> str:
        return f"/repos/{p.owner}/{p.repo}"

    async def list_issues(self, payload: ListIssuesInput) -> List[IssueInfo]:
        params: Dict[str, Any] = {"state": payload.state}
        if payload.labels:
            params["labels"] = ",".join(payload.labels)
        if payload.assignee:
            params["assignee"] = payload.assignee
        # The issues endpoint returns pull requests too; they carry a "pull_request" key
        data = await self.client.paginate(f"{self._repo_url(payload)}/issues", params=params, limit=payload.limit,
                                          keep=lambda item: "pull_request" not in item)
        return [_issue(i) for i in data]

    async def get_issue(self, payload: NumberInput) -> IssueInfo:
        data = await self.client.request("GET", f"{self._repo_url(payload)}/issues/{payload.number}")
        if "pull_request" in data:
            raise ValueError(f"#{payload.number} is a pull request – use get_pr")
        return _issue(data)

    async def _milestone_number(self, payload: RepoIdentifier, milestone: Union[int, str]) -> int:
        if isinstance(milestone, int) or str(milestone).isdigit():
            return int(milestone)
        found = await self.client.paginate(f"{self._repo_url(payload)}/milestones", params={"state": "all"})
        for m in found:
            if m["title"].lower() == str(milestone).lower():
                return m["number"]
        raise ValueError(f"No milestone called '{milestone}' in {payload.owner}/{payload.repo} (see list_milestones)")

    async def create_issue(self, payload: CreateIssueInput) -> IssueInfo:
        body: Dict[str, Any] = {"title": payload.title, "body": payload.body or ""}
        if payload.labels:
            body["labels"] = payload.labels
        if payload.assignees:
            body["assignees"] = payload.assignees
        if payload.milestone is not None:
            body["milestone"] = await self._milestone_number(payload, payload.milestone)
        return _issue(await self.client.request("POST", f"{self._repo_url(payload)}/issues", json=body))

    async def update_issue(self, payload: UpdateIssueInput) -> IssueInfo:
        body = drop_none({"title": payload.title, "body": payload.body, "state": payload.state,
                          "labels": payload.labels, "assignees": payload.assignees})
        if not body:
            raise ValueError("Nothing to change – give a title, body, state, labels or assignees")
        return await self._patch_issue(payload, body)

    async def _patch_issue(self, payload: NumberInput, body: Dict[str, Any]) -> IssueInfo:
        url = f"{self._repo_url(payload)}/issues/{payload.number}"
        return _issue(await self.client.request("PATCH", url, json=body))

    async def close_issue(self, payload: NumberInput) -> IssueInfo:
        return await self._patch_issue(payload, {"state": "closed"})

    async def reopen_issue(self, payload: NumberInput) -> IssueInfo:
        return await self._patch_issue(payload, {"state": "open"})

    async def comment_issue(self, payload: CommentInput) -> CommentInfo:
        url = f"{self._repo_url(payload)}/issues/{payload.number}/comments"
        return _comment(await self.client.request("POST", url, json={"body": payload.body}))

    async def list_issue_comments(self, payload: NumberInput) -> List[CommentInfo]:
        url = f"{self._repo_url(payload)}/issues/{payload.number}/comments"
        return [_comment(c) for c in await self.client.paginate(url)]

    async def lock_issue(self, payload: LockIssueInput) -> Dict[str, Any]:
        body = {"lock_reason": payload.reason} if payload.reason else {}
        await self.client.request("PUT", f"{self._repo_url(payload)}/issues/{payload.number}/lock", json=body)
        return {"status": "locked", "number": payload.number, "reason": payload.reason}

    async def unlock_issue(self, payload: NumberInput) -> Dict[str, Any]:
        await self.client.request("DELETE", f"{self._repo_url(payload)}/issues/{payload.number}/lock")
        return {"status": "unlocked", "number": payload.number}

    # Labels ---------------------------------------------------------------
    async def list_labels(self, payload: RepoIdentifier) -> List[LabelInfo]:
        return [LabelInfo(**lab) for lab in await self.client.paginate(f"{self._repo_url(payload)}/labels")]

    async def create_label(self, payload: LabelInput) -> LabelInfo:
        body = drop_none({"name": payload.name, "color": payload.color, "description": payload.description})
        return LabelInfo(**await self.client.request("POST", f"{self._repo_url(payload)}/labels", json=body))

    async def update_label(self, payload: UpdateLabelInput) -> LabelInfo:
        body = drop_none({"new_name": payload.new_name, "color": payload.color, "description": payload.description})
        if not body:
            raise ValueError("Nothing to change – give a new name, colour or description")
        url = f"{self._repo_url(payload)}/labels/{qname(payload.name)}"
        return LabelInfo(**await self.client.request("PATCH", url, json=body))

    async def delete_label(self, payload: DeleteLabelInput) -> Dict[str, Any]:
        _require_confirm(payload, "Deleting a label")
        await self.client.request("DELETE", f"{self._repo_url(payload)}/labels/{qname(payload.name)}")
        return {"status": "deleted", "label": payload.name, "repo": f"{payload.owner}/{payload.repo}"}

    async def _label_plan(self, owner: str, repo: str, preset: str) -> Tuple[List[LabelInput], List[UpdateLabelInput], List[str]]:
        """(labels to create, labels to update, names already right) for a preset."""
        existing = {lab.name.lower(): lab for lab in await self.list_labels(RepoIdentifier(owner=owner, repo=repo))}
        create, update, unchanged = [], [], []
        for name, (color, description) in LABEL_PRESETS[preset].items():
            current = existing.get(name.lower())
            if current is None:
                create.append(LabelInput(owner=owner, repo=repo, name=name, color=color, description=description))
            elif current.color.lower() != color or (current.description or "") != description:
                # Matched case-insensitively; the existing name is kept
                update.append(UpdateLabelInput(owner=owner, repo=repo, name=current.name, color=color,
                                               description=description))
            else:
                unchanged.append(name)
        return create, update, unchanged

    async def _apply_label_plan(self, owner: str, repo: str, create: List["LabelInput"],
                                update: List["UpdateLabelInput"]) -> None:
        for label in create:
            await self.create_label(label)
        for label in update:
            await self.update_label(label)

    async def apply_label_set(self, payload: ApplyLabelSetInput) -> LabelSetResult:
        """Create or update the preset's labels; running it twice changes nothing."""
        create, update, unchanged = await self._label_plan(payload.owner, payload.repo, payload.preset)
        await self._apply_label_plan(payload.owner, payload.repo, create, update)
        by_lower = {n.lower(): n for n in LABEL_PRESETS[payload.preset]}
        return LabelSetResult(preset=payload.preset, created=[lab.name for lab in create],
                              updated=[by_lower[lab.name.lower()] for lab in update], unchanged=unchanged)

    # Milestones -----------------------------------------------------------
    async def list_milestones(self, payload: ListMilestonesInput) -> List[MilestoneInfo]:
        data = await self.client.paginate(f"{self._repo_url(payload)}/milestones", params={"state": payload.state})
        return [_milestone(m) for m in data]

    async def create_milestone(self, payload: CreateMilestoneInput) -> MilestoneInfo:
        body = drop_none({"title": payload.title, "description": payload.description, "due_on": _due_on(payload.due_on)})
        return _milestone(await self.client.request("POST", f"{self._repo_url(payload)}/milestones", json=body))

    async def update_milestone(self, payload: UpdateMilestoneInput) -> MilestoneInfo:
        body = drop_none({"title": payload.title, "description": payload.description,
                          "due_on": _due_on(payload.due_on), "state": payload.state})
        if not body:
            raise ValueError("Nothing to change – give a title, description, due date or state")
        url = f"{self._repo_url(payload)}/milestones/{payload.number}"
        return _milestone(await self.client.request("PATCH", url, json=body))

    async def close_milestone(self, payload: MilestoneNumberInput) -> MilestoneInfo:
        url = f"{self._repo_url(payload)}/milestones/{payload.number}"
        return _milestone(await self.client.request("PATCH", url, json={"state": "closed"}))

    # AI -------------------------------------------------------------------
    async def draft_issue(self, payload: DraftIssueInput) -> IssueDraft:
        """Turn a rough description into a title, structured body and label suggestions (nothing is created)."""
        try:
            repo_labels = [lab.name for lab in await self.list_labels(payload)]
        except GitHubAPIError:
            repo_labels = []
        allowed = sorted(set(repo_labels) | set(LABEL_PRESETS["standard"]), key=str.lower)
        user = (f"Repository: {payload.owner}/{payload.repo}\nAvailable labels: {', '.join(allowed)}\n\n"
                f"Description:\n{payload.description}")
        data = await asyncio.to_thread(self._ai_json, DRAFT_ISSUE_SYSTEM, user, 1500)
        if not isinstance(data, dict) or not data.get("title"):
            raise RuntimeError("The AI did not return an issue title – try a more detailed description")
        by_lower = {name.lower(): name for name in allowed}
        labels = [by_lower[str(lab).lower()] for lab in data.get("labels") or [] if str(lab).lower() in by_lower]
        return IssueDraft(owner=payload.owner, repo=payload.repo, kind=str(data.get("kind") or "other"),
                          title=str(data["title"]).strip()[:256], body=str(data.get("body") or "").strip(),
                          labels=list(dict.fromkeys(labels)))
