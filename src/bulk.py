"""Bulk operations over many repositories, the repository report and housekeeping jobs.

Every bulk command picks its repositories the same way (explicit list, all my repos, or filters),
previews by default (dry_run=true) and needs confirm=true to change anything. It carries on after
an error and reports per repository.
"""
import csv
import datetime
import fnmatch
import io
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, field_validator, model_validator

from src.common import ServerBase, StrList, _text, drop_none
from src.github_client import GitHubAPIError
from src.readme_generator import GenerateReadmeInput, ReadmeGenerator, is_placeholder_readme
from src.paths import APP_DIR

PROJECT_ROOT = APP_DIR
REPORTS_DIR = PROJECT_ROOT / "reports"
CODE_OF_CONDUCT_CONTACT = "the repository owner (open an issue or contact them on GitHub)"

Status = Literal["would change", "changed", "unchanged", "skipped", "error", "cancelled"]


# ---------------------------------------------------------------------------
# Choosing repositories
# ---------------------------------------------------------------------------
class RepoSelection(BaseModel):
    repos: StrList = Field(default_factory=list, title="Repositories (optional)",
                           description='Comma-separated "repo" or "owner/repo"; empty = use the filters below')
    all_repos: bool = Field(False, title="All my repositories", description="Every repository you own")
    match_name: Optional[str] = Field(None, title="Name pattern (optional)", description='Glob such as "api-*"')
    match_topic: Optional[str] = Field(None, title="Topic (optional)", description="Only repositories with this topic")
    match_visibility: Optional[Literal["public", "private"]] = Field(
        None, title="Visibility filter (optional)", description="Only public or only private repositories",
    )
    match_language: Optional[str] = Field(None, title="Language (optional)", description="Primary language, e.g. Python")
    include_archived: bool = Field(False, title="Include archived", description="Also pick archived repositories")
    include_forks: bool = Field(False, title="Include forks", description="Also pick forks")

    @field_validator("match_visibility", mode="before")
    @classmethod
    def _blank(cls, v: Any) -> Any:
        return (v.strip().lower() or None) if isinstance(v, str) else v

    @model_validator(mode="after")
    def _something_chosen(self) -> "RepoSelection":
        if not (self.repos or self.all_repos or self.match_name or self.match_topic or self.match_visibility
                or self.match_language):
            raise ValueError("choose repositories: give repos, all_repos=true or a match_* filter")
        return self


class BulkInput(RepoSelection):
    dry_run: bool = Field(True, title="Dry run (preview only)", description="true = only show what would change")
    confirm: bool = Field(False, title="Confirm", description="Must be true (with dry_run=false) to apply the changes")


class RepoResult(BaseModel):
    repo: str
    status: Status
    detail: str = ""


class BulkReport(BaseModel):
    dry_run: bool
    targets: List[str]
    results: List[RepoResult] = []
    summary: Dict[str, int] = {}


def _matches(repo: Dict[str, Any], sel: RepoSelection) -> bool:
    if repo.get("archived") and not sel.include_archived:
        return False
    if repo.get("fork") and not sel.include_forks:
        return False
    if sel.match_name and not fnmatch.fnmatch(repo["name"].lower(), sel.match_name.lower()):
        return False
    if sel.match_topic and sel.match_topic.lower() not in [t.lower() for t in repo.get("topics") or []]:
        return False
    if sel.match_visibility and ("private" if repo.get("private") else "public") != sel.match_visibility:
        return False
    if sel.match_language and (repo.get("language") or "").lower() != sel.match_language.lower():
        return False
    return True


# ---------------------------------------------------------------------------
# Inputs of the bulk commands
# ---------------------------------------------------------------------------
class BulkSettingsInput(BulkInput):
    description: Optional[str] = Field(None, title="Description (optional)", description="New description; empty = keep")
    topics: Optional[StrList] = Field(None, title="Topics (optional)", description="Comma-separated; replaces all topics")
    visibility: Optional[Literal["public", "private"]] = Field(None, title="Set visibility (optional)",
                                                               description="public or private; empty = keep")
    has_issues: Optional[bool] = Field(None, title="Issues (empty = keep)", description="Turn the Issues tab on or off")
    has_wiki: Optional[bool] = Field(None, title="Wiki (empty = keep)", description="Turn the wiki on or off")
    has_projects: Optional[bool] = Field(None, title="Projects (empty = keep)", description="Turn Projects on or off")

    @field_validator("visibility", mode="before")
    @classmethod
    def _blank_visibility(cls, v: Any) -> Any:
        return (v.strip().lower() or None) if isinstance(v, str) else v

    @model_validator(mode="after")
    def _something_to_change(self) -> "BulkSettingsInput":
        if all(getattr(self, f) is None for f in ("description", "topics", "visibility", "has_issues", "has_wiki",
                                                   "has_projects")):
            raise ValueError("give at least one setting to change")
        return self


class BulkLabelsInput(BulkInput):
    preset: Literal["standard"] = Field("standard", title="Preset", description="Label set to apply")


class BulkFileInput(BulkInput):
    file: Literal["license", "gitignore", "code_of_conduct", "workflow", "custom"] = Field(
        title="File", description="license, gitignore, code_of_conduct, workflow (a template) or custom (path + content)",
    )
    license_template: str = Field("mit", title="License", description='License key, e.g. "mit"',
                                  json_schema_extra={"choices_from": "list_licenses"})
    gitignore_template: str = Field("Python", title=".gitignore template", description='e.g. "Python" or "Node"',
                                    json_schema_extra={"choices_from": "list_gitignore_templates"})
    workflow_template: Literal["python-ci", "node-ci", "lint", "pages", "release-on-tag"] = Field(
        "python-ci", title="Workflow template", description="Used when file=workflow",
    )
    path: Optional[str] = Field(None, title="Path (custom)", description="Repository path when file=custom")
    content: Optional[str] = _text("Content (custom)", "File content when file=custom")
    overwrite: bool = Field(False, title="Overwrite", description="Replace the file where it already exists")

    @model_validator(mode="after")
    def _custom_needs_path(self) -> "BulkFileInput":
        if self.file == "custom" and (not self.path or self.content is None):
            raise ValueError("file=custom needs a path and content")
        return self


class BulkReadmeInput(BulkInput):
    user_prompt: Optional[str] = _text("README prompt (optional)", "Instructions for AI READMEs; empty = templates")
    overwrite_existing: bool = Field(False, title="Overwrite existing", description="Replace READMEs that already exist")
    folder_readmes: bool = Field(False, title="Folder READMEs", description="Also write a README in every code folder")


class BulkProtectInput(BulkInput):
    branch: Optional[str] = Field(None, title="Branch (optional)", description="Empty = each repository's default branch")
    require_pr_reviews: int = Field(1, ge=0, le=6, title="Required approvals", description="0 = pull requests not required")
    require_status_checks: StrList = Field(default_factory=list, title="Required status checks (optional)",
                                           description="Comma-separated check names")
    enforce_admins: bool = Field(False, title="Enforce for admins", description="Apply the rules to administrators too")


class BulkArchiveInput(BulkInput):
    pass


class RepoReportInput(RepoSelection):
    all_repos: bool = Field(True, title="All my repositories", description="Every repository you own")
    export: Literal["none", "csv", "markdown", "both"] = Field(
        "both", title="Export", description="Save the table to reports/ as CSV and/or Markdown",
    )


class ReportRow(BaseModel):
    repo: str
    visibility: str
    stars: int = 0
    forks: int = 0
    open_issues: int = 0
    open_prs: int = 0
    last_push: Optional[str] = None
    has_readme: bool = False
    has_license: bool = False
    has_ci: bool = False
    default_branch: str = "main"
    protected: bool = False
    error: Optional[str] = None


class RepoReport(BaseModel):
    rows: List[ReportRow]
    files: List[str] = []


class CleanupBranchesInput(BulkInput):
    pass


class StaleIssuesInput(BulkInput):
    days: int = Field(60, ge=1, title="Inactive days", description="Issues without activity for this long get the label")
    grace_days: int = Field(7, ge=0, title="Grace days",
                            description="Labelled issues still inactive this long after labelling are closed")
    label: str = Field("stale", title="Label", description="Label that marks stale issues")
    comment: str = _text("Comment", "Comment added when an issue is labelled",
                         "This issue has had no activity for a while and will be closed soon unless there is new activity.")


class WeeklySummaryInput(RepoSelection):
    all_repos: bool = Field(True, title="All my repositories", description="Every repository you own")
    days: int = Field(7, ge=1, le=90, title="Days", description="How far back to look")


class RepoWeek(BaseModel):
    repo: str
    new_issues: List[str] = []
    merged_prs: List[str] = []
    releases: List[str] = []
    failed_runs: List[str] = []
    error: Optional[str] = None


class WeeklySummary(BaseModel):
    since: str
    path: str
    repos: List[RepoWeek]


def _summarise(report: BulkReport) -> BulkReport:
    counts: Dict[str, int] = {}
    for r in report.results:
        counts[r.status] = counts.get(r.status, 0) + 1
    report.summary = counts
    return report


def _iso(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(value: Optional[str]) -> Optional[datetime.datetime]:
    if not value:
        return None
    return datetime.datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def report_csv(rows: List[ReportRow]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(ReportRow.model_fields), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row.model_dump())
    return buffer.getvalue()


def report_markdown(rows: List[ReportRow]) -> str:
    def mark(flag: bool) -> str:
        return "✅" if flag else "—"

    lines = ["| Repository | Visibility | ★ | Forks | Issues | PRs | Last push | README | LICENSE | CI | Default branch | Protected |",
             "| --- | --- | ---: | ---: | ---: | ---: | --- | :---: | :---: | :---: | --- | :---: |"]
    for r in rows:
        if r.error:
            lines.append(f"| {r.repo} | error: {r.error} |" + " |" * 10)
            continue
        lines.append(f"| {r.repo} | {r.visibility} | {r.stars} | {r.forks} | {r.open_issues} | {r.open_prs} | "
                     f"{(r.last_push or '')[:10]} | {mark(r.has_readme)} | {mark(r.has_license)} | {mark(r.has_ci)} | "
                     f"{r.default_branch} | {mark(r.protected)} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Server methods
# ---------------------------------------------------------------------------
RepoAction = Callable[[Dict[str, Any], bool], Awaitable[Tuple[str, str]]]


class BulkMixin(ServerBase):
    # Set by the GUI's Cancel button; checked between repositories
    cancel_event: Any = None

    async def _select_repos(self, sel: RepoSelection) -> List[Dict[str, Any]]:
        """The repositories a bulk command works on, as GitHub's repository objects."""
        if sel.repos:
            login = None
            found = []
            for name in sel.repos:
                if "/" not in name:
                    login = login or await self._login()
                    name = f"{login}/{name}"
                owner, repo = name.split("/", 1)
                found.append(await self.client.request("GET", f"/repos/{owner}/{repo}"))
            # Named explicitly: archived repos and forks are not filtered out
            return [r for r in found if _matches({**r, "archived": False, "fork": False}, sel)]
        mine = await self.client.paginate("/user/repos", params={"affiliation": "owner", "sort": "full_name"})
        return [r for r in mine if _matches(r, sel)]

    def _cancelled(self) -> bool:
        return bool(self.cancel_event is not None and self.cancel_event.is_set())

    async def _bulk(self, payload: BulkInput, action: RepoAction) -> BulkReport:
        if not payload.dry_run and not payload.confirm:
            raise ValueError("Applying bulk changes requires confirm=True – run with dry_run=true first to preview")
        targets = await self._select_repos(payload)
        report = BulkReport(dry_run=payload.dry_run, targets=[t["full_name"] for t in targets])
        for i, repo in enumerate(targets):
            if self._cancelled():
                report.results += [RepoResult(repo=t["full_name"], status="cancelled") for t in targets[i:]]
                break
            try:
                status, detail = await action(repo, payload.dry_run)
            except Exception as exc:
                status, detail = "error", str(exc) or type(exc).__name__
            report.results.append(RepoResult(repo=repo["full_name"], status=status, detail=detail))
        return _summarise(report)

    @staticmethod
    def _owner_repo(repo: Dict[str, Any]) -> Tuple[str, str]:
        return repo["owner"]["login"], repo["name"]

    # Settings -----------------------------------------------------------------
    async def bulk_update_settings(self, payload: BulkSettingsInput) -> BulkReport:
        async def action(repo: Dict[str, Any], dry_run: bool) -> Tuple[str, str]:
            owner, name = self._owner_repo(repo)
            patch = drop_none({"description": payload.description, "has_issues": payload.has_issues,
                               "has_wiki": payload.has_wiki, "has_projects": payload.has_projects,
                               "private": None if payload.visibility is None else payload.visibility == "private"})
            patch = {k: v for k, v in patch.items() if repo.get(k) != v}
            new_topics = None
            if payload.topics is not None and sorted(payload.topics) != sorted(repo.get("topics") or []):
                new_topics = payload.topics
            changes = [("visibility" if k == "private" else k) for k in patch] + (["topics"] if new_topics is not None else [])
            if not changes:
                return "unchanged", "already as requested"
            if dry_run:
                return "would change", ", ".join(changes)
            if patch:
                await self.client.request("PATCH", f"/repos/{owner}/{name}", json=patch)
            if new_topics is not None:
                await self.client.set_topics(owner, name, new_topics)
            return "changed", ", ".join(changes)

        return await self._bulk(payload, action)

    # Labels -------------------------------------------------------------------
    async def bulk_apply_labels(self, payload: BulkLabelsInput) -> BulkReport:
        async def action(repo: Dict[str, Any], dry_run: bool) -> Tuple[str, str]:
            owner, name = self._owner_repo(repo)
            create, update, _ = await self._label_plan(owner, name, payload.preset)
            if not create and not update:
                return "unchanged", "all labels present"
            detail = f"create {len(create)}, update {len(update)}"
            if dry_run:
                return "would change", detail
            await self._apply_label_plan(owner, name, create, update)
            return "changed", detail

        return await self._bulk(payload, action)

    # Files --------------------------------------------------------------------
    async def _bulk_file_content(self, payload: BulkFileInput, owner: str) -> Tuple[str, str]:
        """(path, content) of the file to add; templates are fetched once."""
        from src.actions import workflow_template
        from src.mcp_server import fill_license

        cache = getattr(self, "_bulk_file_cache", {})
        self._bulk_file_cache = cache
        if payload.file == "custom":
            return payload.path, payload.content
        if payload.file == "workflow":
            return f".github/workflows/{payload.workflow_template}.yml", workflow_template(payload.workflow_template)
        if payload.file not in cache:
            if payload.file == "license":
                cache["license"] = await self.client.get_license(payload.license_template.lower())
            elif payload.file == "gitignore":
                cache["gitignore"] = await self.client.get_gitignore_template(payload.gitignore_template)
            else:
                body = (await self.client.request("GET", "/codes_of_conduct/contributor_covenant"))["body"]
                cache["code_of_conduct"] = body.replace("[INSERT CONTACT METHOD]", CODE_OF_CONDUCT_CONTACT)
        content = cache[payload.file]
        path = {"license": "LICENSE", "gitignore": ".gitignore", "code_of_conduct": "CODE_OF_CONDUCT.md"}[payload.file]
        return path, fill_license(content, owner) if payload.file == "license" else content

    async def bulk_add_file(self, payload: BulkFileInput) -> BulkReport:
        if payload.file == "workflow" or (payload.path or "").startswith(".github/workflows/"):
            await self._ensure_scopes("workflow")

        async def action(repo: Dict[str, Any], dry_run: bool) -> Tuple[str, str]:
            owner, name = self._owner_repo(repo)
            path, content = await self._bulk_file_content(payload, owner)
            exists = await self.client.file_sha(owner, name, path) is not None
            if exists and not payload.overwrite:
                return "skipped", f"{path} already exists"
            verb = "replace" if exists else "add"
            if dry_run:
                return "would change", f"{verb} {path}"
            await self._commit_file(owner, name, path, content, f"chore: {verb} {path}", None)
            return "changed", f"{verb}d {path}"

        return await self._bulk(payload, action)

    # READMEs ------------------------------------------------------------------
    async def bulk_generate_readmes(self, payload: BulkReadmeInput) -> BulkReport:
        async def action(repo: Dict[str, Any], dry_run: bool) -> Tuple[str, str]:
            owner, name = self._owner_repo(repo)
            if dry_run:
                if await self.client.file_sha(owner, name, "README.md") is None:
                    return "would change", "write README.md"
                existing = (await self.client.read_file(owner, name, "README.md")).content
                if is_placeholder_readme(existing, name) or payload.overwrite_existing:
                    return "would change", "replace README.md"
                if payload.user_prompt:
                    return "would change", "rewrite README.md with AI"
                return "skipped", "README.md exists"
            generator = ReadmeGenerator(client=self.client)
            try:
                result = await generator.generate_and_push_readmes(GenerateReadmeInput(
                    owner=owner, repo=name, user_prompt=payload.user_prompt,
                    overwrite_existing=payload.overwrite_existing, folder_readmes=payload.folder_readmes,
                ))
            finally:
                await generator.close()
            if not result.created_files:
                return "skipped", "README files exist: " + ", ".join(result.skipped_files)
            return "changed", "wrote " + ", ".join(result.created_files)

        return await self._bulk(payload, action)

    # Branch protection ----------------------------------------------------------
    async def bulk_protect_branch(self, payload: BulkProtectInput) -> BulkReport:
        async def action(repo: Dict[str, Any], dry_run: bool) -> Tuple[str, str]:
            owner, name = self._owner_repo(repo)
            branch = payload.branch or repo.get("default_branch", "main")
            current = await self.client.get_branch_protection(owner, name, branch)
            wanted_reviews = payload.require_pr_reviews or None
            if current.protected and current.required_approving_review_count == wanted_reviews \
                    and sorted(current.required_status_checks) == sorted(payload.require_status_checks) \
                    and current.enforce_admins == payload.enforce_admins:
                return "unchanged", f"'{branch}' already protected this way"
            detail = f"protect '{branch}' ({payload.require_pr_reviews} approval(s))"
            if dry_run:
                return "would change", detail
            await self.client.protect_branch(owner, name, branch, review_count=payload.require_pr_reviews,
                                             status_checks=payload.require_status_checks,
                                             enforce_admins=payload.enforce_admins)
            return "changed", detail

        return await self._bulk(payload, action)

    # Archive ------------------------------------------------------------------
    async def bulk_archive(self, payload: BulkArchiveInput) -> BulkReport:
        async def action(repo: Dict[str, Any], dry_run: bool) -> Tuple[str, str]:
            owner, name = self._owner_repo(repo)
            if repo.get("archived"):
                return "unchanged", "already archived"
            if dry_run:
                return "would change", "archive (read-only)"
            await self.client.set_archived(owner, name, True)
            return "changed", "archived"

        return await self._bulk(payload, action)

    # Report -------------------------------------------------------------------
    async def _report_row(self, repo: Dict[str, Any]) -> ReportRow:
        owner, name = self._owner_repo(repo)
        row = ReportRow(repo=repo["full_name"], visibility="private" if repo.get("private") else "public",
                        stars=repo.get("stargazers_count", 0), forks=repo.get("forks_count", 0),
                        last_push=repo.get("pushed_at"), default_branch=repo.get("default_branch", "main"))
        try:
            prs = await self.client.paginate(f"/repos/{owner}/{name}/pulls", params={"state": "open"})
            row.open_prs = len(prs)
            # GitHub's open_issues_count includes open pull requests
            row.open_issues = max(0, repo.get("open_issues_count", 0) - row.open_prs)
            try:
                root = await self.client.list_files(owner, name)
            except GitHubAPIError as exc:
                if exc.status_code not in (404, 409):  # empty repository
                    raise
                root = []
            names = [f.path.lower() for f in root]
            row.has_readme = any(n.startswith("readme") for n in names)
            row.has_license = any(n.startswith(("license", "licence", "copying")) for n in names)
            try:
                row.has_ci = bool(await self.client.list_files(owner, name, ".github/workflows"))
            except GitHubAPIError as exc:
                if exc.status_code != 404:
                    raise
            if root:
                row.protected = (await self.client.get_branch(owner, name, row.default_branch)).protected
        except Exception as exc:
            row.error = str(exc) or type(exc).__name__
        return row

    async def repo_report(self, payload: RepoReportInput) -> RepoReport:
        rows = []
        for repo in await self._select_repos(payload):
            if self._cancelled():
                break
            rows.append(await self._report_row(repo))
        report = RepoReport(rows=rows)
        if payload.export != "none":
            REPORTS_DIR.mkdir(exist_ok=True)
            stamp = datetime.date.today().isoformat()
            if payload.export in ("csv", "both"):
                path = REPORTS_DIR / f"repo-report-{stamp}.csv"
                path.write_text(report_csv(rows), encoding="utf-8")
                report.files.append(str(path))
            if payload.export in ("markdown", "both"):
                path = REPORTS_DIR / f"repo-report-{stamp}.md"
                path.write_text(f"# Repository report – {stamp}\n\n" + report_markdown(rows), encoding="utf-8")
                report.files.append(str(path))
        return report

    # Housekeeping ---------------------------------------------------------------
    async def cleanup_merged_branches(self, payload: CleanupBranchesInput) -> BulkReport:
        """Delete branches whose pull request was merged – never the default branch, a protected branch,
        a branch with an open PR, or a branch that got new commits after the merge."""
        async def action(repo: Dict[str, Any], dry_run: bool) -> Tuple[str, str]:
            owner, name = self._owner_repo(repo)
            branches = {b.name: b for b in await self.client.list_branches(owner, name)}
            pulls = await self.client.paginate(f"/repos/{owner}/{name}/pulls", params={"state": "all"})
            open_heads = {p["head"]["ref"] for p in pulls if p["state"] == "open"}
            candidates = []
            for pr in pulls:
                head = pr.get("head") or {}
                ref = head.get("ref")
                if not pr.get("merged_at") or ref not in branches or ref in candidates:
                    continue
                if (head.get("repo") or {}).get("full_name", repo["full_name"]).lower() != repo["full_name"].lower():
                    continue  # the branch lives in a fork
                branch = branches[ref]
                if ref == repo.get("default_branch") or branch.protected or ref in open_heads:
                    continue
                if head.get("sha") and branch.sha and head["sha"] != branch.sha:
                    continue  # new commits since the merge
                candidates.append(ref)
            if not candidates:
                return "unchanged", "no merged branches to delete"
            if dry_run:
                return "would change", "delete " + ", ".join(candidates)
            deleted, failed = [], []
            for ref in candidates:
                try:
                    await self.client.delete_branch(owner, name, ref)
                    deleted.append(ref)
                except GitHubAPIError as exc:
                    failed.append(f"{ref} ({exc.status_code})")
            detail = "deleted " + ", ".join(deleted) if deleted else ""
            if failed:
                return ("changed" if deleted else "error"), (detail + "; failed " + ", ".join(failed)).lstrip("; ")
            return "changed", detail

        return await self._bulk(payload, action)

    async def close_stale_issues(self, payload: StaleIssuesInput) -> BulkReport:
        """Label inactive issues (with a comment); close labelled issues that stay inactive for the grace period."""
        now = _now()
        stale_before = now - datetime.timedelta(days=payload.days)
        close_before = now - datetime.timedelta(days=payload.grace_days)

        async def action(repo: Dict[str, Any], dry_run: bool) -> Tuple[str, str]:
            owner, name = self._owner_repo(repo)
            issues = await self.client.paginate(f"/repos/{owner}/{name}/issues", params={"state": "open"},
                                                keep=lambda i: "pull_request" not in i)
            to_label, to_close = [], []
            for issue in issues:
                updated = _parse_time(issue.get("updated_at")) or now
                labelled = payload.label.lower() in [lab["name"].lower() for lab in issue.get("labels") or []]
                if labelled and updated <= close_before:
                    to_close.append(issue)
                elif not labelled and updated <= stale_before:
                    to_label.append(issue)
            if not to_label and not to_close:
                return "unchanged", "no stale issues"
            detail = ", ".join(part for part in (
                f"label {' '.join('#' + str(i['number']) for i in to_label)}" if to_label else "",
                f"close {' '.join('#' + str(i['number']) for i in to_close)}" if to_close else "",
            ) if part)
            if dry_run:
                return "would change", detail
            if to_label:
                try:
                    await self.client.request("POST", f"/repos/{owner}/{name}/labels",
                                              json={"name": payload.label, "color": "ededed",
                                                    "description": "No recent activity"})
                except GitHubAPIError as exc:
                    if exc.status_code != 422:  # 422 = the label exists already
                        raise
            for issue in to_label:
                base = f"/repos/{owner}/{name}/issues/{issue['number']}"
                await self.client.request("POST", f"{base}/labels", json={"labels": [payload.label]})
                await self.client.request("POST", f"{base}/comments", json={"body": payload.comment})
            for issue in to_close:
                await self.client.request("PATCH", f"/repos/{owner}/{name}/issues/{issue['number']}",
                                          json={"state": "closed", "state_reason": "not_planned"})
            return "changed", detail

        return await self._bulk(payload, action)

    async def _repo_week(self, repo: Dict[str, Any], since: datetime.datetime) -> RepoWeek:
        owner, name = self._owner_repo(repo)
        week = RepoWeek(repo=repo["full_name"])

        def recent(value: Optional[str]) -> bool:
            when = _parse_time(value)
            return when is not None and when >= since

        try:
            issues = await self.client.paginate(f"/repos/{owner}/{name}/issues",
                                                params={"state": "all", "since": _iso(since)},
                                                keep=lambda i: "pull_request" not in i)
            week.new_issues = [f"#{i['number']} {i['title']}" for i in issues if recent(i.get("created_at"))]
            pulls = await self.client.paginate(f"/repos/{owner}/{name}/pulls",
                                               params={"state": "closed", "sort": "updated", "direction": "desc"},
                                               limit=100)
            week.merged_prs = [f"#{p['number']} {p['title']}" for p in pulls if recent(p.get("merged_at"))]
            releases = await self.client.paginate(f"/repos/{owner}/{name}/releases", limit=20)
            week.releases = [r["tag_name"] for r in releases if recent(r.get("published_at"))]
            runs = await self.client.paginate(f"/repos/{owner}/{name}/actions/runs",
                                              params={"status": "failure", "created": f">={since.date().isoformat()}"},
                                              limit=50)
            week.failed_runs = [f"{r.get('name')} on {r.get('head_branch')} ({r.get('html_url')})"
                                for r in runs if r.get("conclusion") == "failure" and recent(r.get("created_at"))]
        except Exception as exc:
            week.error = str(exc) or type(exc).__name__
        return week

    async def weekly_summary(self, payload: WeeklySummaryInput) -> WeeklySummary:
        since = _now() - datetime.timedelta(days=payload.days)
        weeks = []
        for repo in await self._select_repos(payload):
            if self._cancelled():
                break
            weeks.append(await self._repo_week(repo, since))
        lines = [f"# Weekly summary – {datetime.date.today().isoformat()}", "",
                 f"Activity since {since.date().isoformat()} ({payload.days} days).", ""]
        quiet = []
        for w in weeks:
            if w.error:
                lines += [f"## {w.repo}", "", f"Could not read this repository: {w.error}", ""]
                continue
            if not (w.new_issues or w.merged_prs or w.releases or w.failed_runs):
                quiet.append(w.repo)
                continue
            lines += [f"## {w.repo}", ""]
            for title, items in (("New issues", w.new_issues), ("Merged pull requests", w.merged_prs),
                                 ("Releases", w.releases), ("Failed workflow runs", w.failed_runs)):
                if items:
                    lines += [f"**{title}** ({len(items)})", ""] + [f"- {item}" for item in items] + [""]
        if quiet:
            lines += ["## No activity", "", ", ".join(quiet), ""]
        REPORTS_DIR.mkdir(exist_ok=True)
        path = REPORTS_DIR / f"weekly-summary-{datetime.date.today().isoformat()}.md"
        path.write_text("\n".join(lines), encoding="utf-8")
        return WeeklySummary(since=since.date().isoformat(), path=str(path), repos=weeks)
