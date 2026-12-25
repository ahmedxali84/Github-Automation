"""Command registry shared by the GUI, the CLIs and the agent.

Add a command once here – an input model plus an MCPServer method – and it
shows up in the GUI command menu, ``python main.py <command>``,
``python -m src.cli`` and the agent's tool list.
"""
import types
import typing
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Type, Union

from pydantic import BaseModel, ValidationError

from src import action_log

from src.mcp_server import (
    AddCollaboratorInput,
    ArchiveRepoInput,
    BranchInput,
    BranchNameInput,
    CancelInvitationInput,
    CreateBranchInput,
    CreateRepoInput,
    DeleteBranchInput,
    DeleteFileInput,
    DeleteRepoInput,
    ForkRepoInput,
    ListFilesInput,
    ListReposInput,
    NoInput,
    ProtectBranchInput,
    ReadFileInput,
    RemoveCollaboratorInput,
    RenameBranchInput,
    RepoIdentifier,
    SetTopicsInput,
    TransferRepoInput,
    UnprotectBranchInput,
    UpdateRepoInput,
    UploadFileInput,
    WriteFileInput,
)
from src.common import NumberInput
from src.issues import (
    ApplyLabelSetInput,
    CommentInput,
    CreateIssueInput,
    CreateMilestoneInput,
    DeleteLabelInput,
    DraftIssueInput,
    LabelInput,
    ListIssuesInput,
    ListMilestonesInput,
    LockIssueInput,
    MilestoneNumberInput,
    UpdateIssueInput,
    UpdateLabelInput,
    UpdateMilestoneInput,
)
from src.pulls import (
    CreatePRInput,
    CreateReviewInput,
    DraftPRInput,
    ListPRsInput,
    MergePRInput,
    RequestReviewersInput,
    UpdatePRInput,
)
from src.actions import (
    AddWorkflowInput,
    DeleteSecretInput,
    ListRunsInput,
    RunIdInput,
    RunLogsInput,
    SetSecretInput,
    TriggerWorkflowInput,
)
from src.bulk import (
    BulkArchiveInput,
    BulkFileInput,
    BulkLabelsInput,
    BulkProtectInput,
    BulkReadmeInput,
    BulkSettingsInput,
    CleanupBranchesInput,
    RepoReportInput,
    StaleIssuesInput,
    WeeklySummaryInput,
)
from src.readme_generator import GenerateReadmeInput
from src.scheduler import InstallTaskInput, JobNameInput, ListActionsInput, ScheduleJobInput
from src.releases import (
    ChangelogInput,
    CreateReleaseInput,
    CreateTagInput,
    DeleteReleaseInput,
    DeleteTagInput,
    ListReleasesInput,
    UpdateReleaseInput,
    UploadAssetInput,
    VersionInput,
)

# GUI tabs / help sections, in display order
GROUPS = ("Repos", "README", "Branches", "Files", "Collaborators", "Issues", "Pull Requests", "Releases", "Actions",
          "Bulk", "Jobs")


@dataclass(frozen=True)
class Command:
    name: str
    input_model: Type[BaseModel]
    method: str  # name of the MCPServer coroutine that runs it
    description: str
    destructive: bool = False  # needs an explicit "YES" before it runs
    # Other names for arguments (CLI flags, key=value, LLM args) -> model field.
    # One-letter aliases become short flags such as "-d".
    aliases: Dict[str, str] = field(default_factory=dict)
    # Other names for the command itself
    names: Tuple[str, ...] = ()
    group: str = "Repos"
    # What a destructive command is about to do, formatted with the payload's fields
    confirm: str = ""
    # Command offered next with the result's follow_up_args(), e.g. draft_issue -> create_issue.
    # Front ends show the result and ask before running it.
    follow_up: Optional[str] = None
    # Runs without a GitHub login (e.g. logout)
    local: bool = False
    # Bulk/housekeeping: runs as a dry run first, shows the per-repo preview, then asks before applying
    preview: bool = False

    @property
    def writes(self) -> bool:
        """Changes something (on GitHub or local settings): logged, and dry-run shows instead of doing."""
        return not (self.name.startswith(READ_ONLY_PREFIXES) or self.name in READ_ONLY_COMMANDS)


# Commands that only read (or write local reports): never logged, safe in a dry run
READ_ONLY_PREFIXES = ("list_", "get_", "read_", "draft_", "suggest_", "explain_")
READ_ONLY_COMMANDS = {"auth_status", "review_pr", "repo_report", "weekly_summary", "run_due_jobs", "run_job_now"}

# Destructive commands accept "yes"/"-y" as well as "confirm"
_YES = {"y": "confirm", "yes": "confirm"}
_BRANCH = {"b": "branch"}
_NUM = {"n": "number", "issue": "number", "pr": "number"}
# Repository selection shared by the bulk commands
_SEL = {"all": "all_repos", "name": "match_name", "topic": "match_topic", "language": "match_language",
        "only": "match_visibility", "dry": "dry_run", **_YES}

COMMANDS: List[Command] = [
    # Repos ---------------------------------------------------------------
    Command(
        "create_repo", CreateRepoInput, "create_repo",
        "Create a new repository; by default it gets a README (AI-written when a README prompt is given), "
        "plus an optional .gitignore and LICENSE",
        aliases={"d": "description", "p": "private", "i": "auto_init", "readme": "auto_init",
                 "gitignore": "gitignore_template", "license": "license_template"},
    ),
    Command("get_repo", RepoIdentifier, "get_repo", "Show a repository's details"),
    Command(
        "list_repos", ListReposInput, "list_repos", "List the logged-in user's repositories",
        aliases={"v": "visibility", "l": "limit"},
    ),
    Command(
        "update_repo", UpdateRepoInput, "update_repo", "Rename a repository or change its description or visibility",
        aliases={"n": "new_name", "d": "description"},
    ),
    Command(
        "delete_repo", DeleteRepoInput, "delete_repo", "Delete a repository permanently",
        destructive=True, aliases=_YES, confirm="Delete the repository {owner}/{repo} permanently",
    ),
    Command("fork_repo", ForkRepoInput, "fork_repo", "Fork a repository into your account", aliases={"n": "name"}),
    Command(
        "archive_repo", ArchiveRepoInput, "archive_repo", "Archive a repository (it becomes read-only)",
        destructive=True, aliases=_YES, confirm="Archive {owner}/{repo} (it becomes read-only)",
    ),
    Command("unarchive_repo", RepoIdentifier, "unarchive_repo", "Unarchive a repository so it can be changed again"),
    Command(
        "transfer_repo", TransferRepoInput, "transfer_repo", "Transfer a repository to another user or organisation",
        destructive=True, aliases=_YES, confirm="Transfer {owner}/{repo} to {new_owner}",
    ),
    Command("get_topics", RepoIdentifier, "get_topics", "Show a repository's topics"),
    Command("set_topics", SetTopicsInput, "set_topics", "Replace a repository's topics with the given list"),
    Command("auth_status", NoInput, "auth_status", "Show the logged-in user, token scopes and remaining API rate limit",
            names=("whoami",)),
    Command("logout", NoInput, "logout", "Log out: remove the saved GitHub token from .env", local=True),
    Command("list_gitignore_templates", NoInput, "list_gitignore_templates", "List GitHub's .gitignore templates"),
    Command("list_licenses", NoInput, "list_licenses", "List the license templates GitHub offers"),
    # Branches ------------------------------------------------------------
    Command("list_branches", RepoIdentifier, "list_branches", "List a repository's branches", group="Branches"),
    Command(
        "create_branch", CreateBranchInput, "create_branch", "Create a branch from another branch (default: the default branch)",
        group="Branches", aliases={"from": "from_branch"},
    ),
    Command(
        "delete_branch", DeleteBranchInput, "delete_branch", "Delete a branch (never the default or a protected branch)",
        group="Branches", destructive=True, aliases=_YES, confirm="Delete branch '{name}' of {owner}/{repo}",
    ),
    Command("rename_branch", RenameBranchInput, "rename_branch", "Rename a branch", group="Branches"),
    Command("set_default_branch", BranchNameInput, "set_default_branch", "Make a branch the default branch", group="Branches"),
    Command(
        "protect_branch", ProtectBranchInput, "protect_branch",
        "Protect a branch: require pull request reviews and status checks, block force pushes",
        group="Branches", aliases={"reviews": "require_pr_reviews", "checks": "require_status_checks"},
    ),
    Command(
        "unprotect_branch", UnprotectBranchInput, "unprotect_branch", "Remove all protection rules from a branch",
        group="Branches", destructive=True, aliases=_YES,
        confirm="Remove all protection rules from branch '{branch}' of {owner}/{repo}",
    ),
    Command("get_branch_protection", BranchInput, "get_branch_protection", "Show a branch's protection rules", group="Branches"),
    # Files ---------------------------------------------------------------
    Command("list_files", ListFilesInput, "list_files", "List the files and folders in a repository folder",
            group="Files", aliases=_BRANCH),
    Command("read_file", ReadFileInput, "read_file", "Show the content of a text file", group="Files", aliases=_BRANCH),
    Command(
        "write_file", WriteFileInput, "write_file", "Create or update a text file in one commit",
        group="Files", aliases={**_BRANCH, "m": "message"},
    ),
    Command(
        "upload_file", UploadFileInput, "upload_file", "Upload a file from this computer (text or binary)",
        group="Files", aliases={**_BRANCH, "m": "message", "file": "local_path", "to": "repo_path"},
    ),
    Command(
        "delete_file", DeleteFileInput, "delete_file", "Delete a file in a new commit",
        group="Files", destructive=True, aliases={**_YES, **_BRANCH, "m": "message"},
        confirm="Delete file '{path}' from {owner}/{repo}",
    ),
    # Collaborators ---------------------------------------------------------
    Command("list_collaborators", RepoIdentifier, "list_collaborators", "List a repository's collaborators",
            group="Collaborators"),
    Command(
        "add_collaborator", AddCollaboratorInput, "add_collaborator", "Invite a user to a repository with a permission",
        group="Collaborators", aliases={"user": "username"},
    ),
    Command(
        "remove_collaborator", RemoveCollaboratorInput, "remove_collaborator", "Remove a collaborator's access",
        group="Collaborators", destructive=True, aliases={**_YES, "user": "username"},
        confirm="Remove {username}'s access to {owner}/{repo}",
    ),
    Command("list_invitations", RepoIdentifier, "list_invitations", "List pending collaborator invitations",
            group="Collaborators"),
    Command(
        "cancel_invitation", CancelInvitationInput, "cancel_invitation",
        "Cancel a pending invitation (by invitation ID or username)",
        group="Collaborators", aliases={"id": "invitation_id", "user": "username"},
    ),
    # Issues ----------------------------------------------------------------
    Command("list_issues", ListIssuesInput, "list_issues", "List a repository's issues (pull requests are left out)",
            group="Issues", aliases={"l": "limit", "label": "labels"}),
    Command("get_issue", NumberInput, "get_issue", "Show one issue", group="Issues", aliases=_NUM),
    Command("create_issue", CreateIssueInput, "create_issue", "Open a new issue with optional labels, assignees and milestone",
            group="Issues", aliases={"t": "title", "label": "labels", "assignee": "assignees"}),
    Command("update_issue", UpdateIssueInput, "update_issue", "Change an issue's title, body, state, labels or assignees",
            group="Issues", aliases={**_NUM, "label": "labels", "assignee": "assignees"}),
    Command("close_issue", NumberInput, "close_issue", "Close an issue", group="Issues", aliases=_NUM),
    Command("reopen_issue", NumberInput, "reopen_issue", "Reopen a closed issue", group="Issues", aliases=_NUM),
    Command("comment_issue", CommentInput, "comment_issue", "Add a comment to an issue", group="Issues",
            aliases={**_NUM, "comment": "body", "m": "body"}),
    Command("list_issue_comments", NumberInput, "list_issue_comments", "List the comments on an issue or pull request",
            group="Issues", aliases=_NUM),
    Command("lock_issue", LockIssueInput, "lock_issue", "Lock an issue's conversation", group="Issues", aliases=_NUM),
    Command("unlock_issue", NumberInput, "unlock_issue", "Unlock an issue's conversation", group="Issues", aliases=_NUM),
    Command("list_labels", RepoIdentifier, "list_labels", "List a repository's labels", group="Issues"),
    Command("create_label", LabelInput, "create_label", "Create a label", group="Issues",
            aliases={"c": "color", "colour": "color"}),
    Command("update_label", UpdateLabelInput, "update_label", "Rename a label or change its colour or description",
            group="Issues", aliases={"colour": "color"}),
    Command("delete_label", DeleteLabelInput, "delete_label", "Delete a label from a repository", group="Issues",
            destructive=True, aliases=_YES, confirm="Delete the label '{name}' from {owner}/{repo} (and from every issue)"),
    Command("apply_label_set", ApplyLabelSetInput, "apply_label_set",
            "Create or update a standard label set (bug, feature, docs, priorities, ...) without duplicates",
            group="Issues"),
    Command("list_milestones", ListMilestonesInput, "list_milestones", "List a repository's milestones", group="Issues"),
    Command("create_milestone", CreateMilestoneInput, "create_milestone", "Create a milestone", group="Issues",
            aliases={"due": "due_on"}),
    Command("update_milestone", UpdateMilestoneInput, "update_milestone",
            "Change a milestone's title, description, due date or state", group="Issues", aliases={"due": "due_on"}),
    Command("close_milestone", MilestoneNumberInput, "close_milestone", "Close a milestone", group="Issues"),
    Command("draft_issue", DraftIssueInput, "draft_issue",
            "AI: turn a rough description into an issue title, structured body and suggested labels "
            "(nothing is created until you confirm)",
            group="Issues", aliases={"d": "description", "text": "description"}, follow_up="create_issue"),
    # Pull requests -----------------------------------------------------------
    Command("list_prs", ListPRsInput, "list_prs", "List a repository's pull requests", group="Pull Requests",
            aliases={"l": "limit"}),
    Command("get_pr", NumberInput, "get_pr", "Show a pull request with its changed files and review status",
            group="Pull Requests", aliases=_NUM),
    Command("create_pr", CreatePRInput, "create_pr", "Open a pull request from one branch into another",
            group="Pull Requests", aliases={"t": "title", "from": "head", "into": "base"}),
    Command("update_pr", UpdatePRInput, "update_pr", "Change a pull request's title, description or base branch",
            group="Pull Requests", aliases=_NUM),
    Command("close_pr", NumberInput, "close_pr", "Close a pull request without merging", group="Pull Requests",
            aliases=_NUM),
    Command("reopen_pr", NumberInput, "reopen_pr", "Reopen a closed pull request", group="Pull Requests", aliases=_NUM),
    Command("merge_pr", MergePRInput, "merge_pr",
            "Merge a pull request after checking for conflicts and failing required checks",
            group="Pull Requests", destructive=True,
            aliases={**_YES, **_NUM, "m": "method", "delete_branch": "delete_branch_after"},
            confirm="Merge PR #{number} of {owner}/{repo} ({method})"),
    Command("request_reviewers", RequestReviewersInput, "request_reviewers", "Ask users or teams to review a pull request",
            group="Pull Requests", aliases={**_NUM, "reviewer": "reviewers", "teams": "team_reviewers"}),
    Command("list_reviews", NumberInput, "list_reviews", "List a pull request's reviews", group="Pull Requests",
            aliases=_NUM),
    Command("create_review", CreateReviewInput, "create_review",
            "Approve, request changes on, or comment on a pull request", group="Pull Requests", aliases=_NUM),
    Command("comment_pr", CommentInput, "comment_pr", "Add a comment to a pull request's conversation",
            group="Pull Requests", aliases={**_NUM, "comment": "body", "m": "body"}),
    Command("draft_pr_description", DraftPRInput, "draft_pr_description",
            "AI: read the diff between two branches and write a PR title, summary, change list and testing notes",
            group="Pull Requests", aliases={"from": "head", "into": "base"}, follow_up="create_pr"),
    Command("review_pr", NumberInput, "review_pr",
            "AI: review a pull request's diff and list findings (file, line, severity); you choose whether to post them",
            group="Pull Requests", aliases=_NUM, follow_up="create_review"),
    # Releases and tags ---------------------------------------------------------
    Command("list_tags", RepoIdentifier, "list_tags", "List a repository's tags", group="Releases"),
    Command("create_tag", CreateTagInput, "create_tag", "Create a lightweight tag on a branch or commit",
            group="Releases", aliases={"t": "tag", "at": "ref"}),
    Command("delete_tag", DeleteTagInput, "delete_tag", "Delete a tag", group="Releases", destructive=True,
            aliases={**_YES, "t": "tag"}, confirm="Delete the tag '{tag}' of {owner}/{repo}"),
    Command("list_releases", ListReleasesInput, "list_releases", "List a repository's releases", group="Releases",
            aliases={"l": "limit"}),
    Command("get_latest_release", RepoIdentifier, "get_latest_release", "Show the latest published release",
            group="Releases"),
    Command("create_release", CreateReleaseInput, "create_release",
            "Create a release (and its tag if it does not exist), optionally with GitHub-generated notes",
            group="Releases", aliases={"t": "tag", "notes": "body", "generate": "generate_notes"}),
    Command("update_release", UpdateReleaseInput, "update_release", "Change a release's title, notes or draft/pre-release state",
            group="Releases", aliases={"t": "tag", "notes": "body"}),
    Command("delete_release", DeleteReleaseInput, "delete_release", "Delete a release (optionally its tag too)",
            group="Releases", destructive=True, aliases={**_YES, "t": "tag"},
            confirm="Delete the release '{tag}' of {owner}/{repo}"),
    Command("upload_release_asset", UploadAssetInput, "upload_release_asset", "Attach a file from this computer to a release",
            group="Releases", aliases={"t": "tag", "file": "local_path"}),
    Command("draft_changelog", ChangelogInput, "draft_changelog",
            "AI: group the merged PRs and commits since the last release (Features, Fixes, Docs, Other), write "
            "release notes and suggest the next version (nothing is published until you confirm)",
            group="Releases", aliases={"from": "from_tag", "to": "to_ref", "ai": "use_ai"}, follow_up="create_release"),
    Command("suggest_next_version", VersionInput, "suggest_next_version",
            "Suggest the next semantic version from the latest tag and the kinds of change since it",
            group="Releases", aliases={"from": "from_tag", "to": "to_ref"}),
    # Actions -----------------------------------------------------------------
    Command("list_workflows", RepoIdentifier, "list_workflows", "List a repository's GitHub Actions workflows",
            group="Actions"),
    Command("list_workflow_runs", ListRunsInput, "list_workflow_runs", "List workflow runs (filter by workflow, branch, status)",
            group="Actions", aliases={"w": "workflow", "b": "branch", "l": "limit"}, names=("list_runs",)),
    Command("get_run", RunIdInput, "get_run", "Show a workflow run with its jobs and steps", group="Actions",
            aliases={"id": "run_id", "run": "run_id"}),
    Command("trigger_workflow", TriggerWorkflowInput, "trigger_workflow", "Start a workflow that has a workflow_dispatch trigger",
            group="Actions", aliases={"w": "workflow", "b": "ref", "branch": "ref"}),
    Command("rerun_run", RunIdInput, "rerun_run", "Re-run a whole workflow run", group="Actions",
            aliases={"id": "run_id", "run": "run_id"}),
    Command("rerun_failed_jobs", RunIdInput, "rerun_failed_jobs", "Re-run only the failed jobs of a workflow run",
            group="Actions", aliases={"id": "run_id", "run": "run_id"}),
    Command("cancel_run", RunIdInput, "cancel_run", "Cancel a queued or running workflow run", group="Actions",
            aliases={"id": "run_id", "run": "run_id"}),
    Command("get_run_logs", RunLogsInput, "get_run_logs", "Download a run's logs and show the end of each failing step's log",
            group="Actions", aliases={"id": "run_id", "run": "run_id"}),
    Command("explain_failure", RunIdInput, "explain_failure",
            "AI: read a failed run's logs and explain the likely cause and a fix", group="Actions",
            aliases={"id": "run_id", "run": "run_id"}),
    Command("add_workflow", AddWorkflowInput, "add_workflow",
            "Add a ready-made workflow to .github/workflows (python-ci, node-ci, lint, pages, release-on-tag)",
            group="Actions", aliases={"t": "template", **_BRANCH}),
    Command("list_repo_secrets", RepoIdentifier, "list_repo_secrets", "List a repository's Actions secrets (names only)",
            group="Actions"),
    Command("set_repo_secret", SetSecretInput, "set_repo_secret",
            "Create or update an Actions secret (encrypted with the repository's public key)", group="Actions"),
    Command("delete_repo_secret", DeleteSecretInput, "delete_repo_secret", "Delete an Actions secret", group="Actions",
            destructive=True, aliases=_YES, confirm="Delete the secret '{name}' of {owner}/{repo}"),
    # Bulk ------------------------------------------------------------------
    Command("bulk_update_settings", BulkSettingsInput, "bulk_update_settings",
            "Change description, topics, visibility or features (issues, wiki, projects) on many repositories",
            group="Bulk", preview=True, aliases=_SEL, confirm="Apply these settings to the repositories above"),
    Command("bulk_apply_labels", BulkLabelsInput, "bulk_apply_labels", "Apply a label preset to many repositories",
            group="Bulk", preview=True, aliases=_SEL, confirm="Apply the '{preset}' labels to the repositories above"),
    Command("bulk_add_file", BulkFileInput, "bulk_add_file",
            "Add a LICENSE, .gitignore, CODE_OF_CONDUCT, workflow or custom file to many repositories "
            "(skipped where it exists unless overwrite)",
            group="Bulk", preview=True, aliases={**_SEL, "license": "license_template", "gitignore": "gitignore_template",
                                                "workflow": "workflow_template"},
            confirm="Add {file} to the repositories above"),
    Command("bulk_generate_readmes", BulkReadmeInput, "bulk_generate_readmes",
            "Write README files for many repositories (templates, or AI with a prompt)",
            group="Bulk", preview=True, aliases={**_SEL, "prompt": "user_prompt", "overwrite": "overwrite_existing"},
            confirm="Write README files in the repositories above"),
    Command("bulk_protect_branch", BulkProtectInput, "bulk_protect_branch",
            "Protect the default (or a named) branch in many repositories", group="Bulk", preview=True,
            aliases={**_SEL, "reviews": "require_pr_reviews", "checks": "require_status_checks"},
            confirm="Protect branches in the repositories above"),
    Command("bulk_archive", BulkArchiveInput, "bulk_archive", "Archive many repositories (they become read-only)",
            group="Bulk", preview=True, destructive=True, aliases=_SEL,
            confirm="Archive the repositories above (they become read-only)"),
    Command("repo_report", RepoReportInput, "repo_report",
            "Table of your repositories: stars, forks, open issues/PRs, last push, README/LICENSE/CI, protection; "
            "saved as CSV and Markdown in reports/",
            group="Bulk", aliases={k: v for k, v in _SEL.items() if k not in ("dry", "y", "yes")}),
    # Jobs ------------------------------------------------------------------
    Command("cleanup_merged_branches", CleanupBranchesInput, "cleanup_merged_branches",
            "Delete branches whose pull requests were merged (never the default, protected or still-open branches)",
            group="Jobs", preview=True, destructive=True, aliases=_SEL,
            confirm="Delete the merged branches listed above"),
    Command("close_stale_issues", StaleIssuesInput, "close_stale_issues",
            "Label inactive issues as stale with a comment; close them after a grace period",
            group="Jobs", preview=True, aliases=_SEL, confirm="Label/close the stale issues listed above"),
    Command("weekly_summary", WeeklySummaryInput, "weekly_summary",
            "Per repository: new issues, merged PRs, releases and failed runs; saved as Markdown in reports/",
            group="Jobs", aliases={k: v for k, v in _SEL.items() if k not in ("dry", "y", "yes")}),
    Command("schedule_job", ScheduleJobInput, "schedule_job",
            "Save a command to run on a schedule (daily HH:MM, weekly mon HH:MM, every N hours)",
            group="Jobs", local=True, aliases={"every": "schedule", "at": "schedule"}),
    Command("list_jobs", NoInput, "list_jobs", "List scheduled jobs and whether they are due", group="Jobs", local=True),
    Command("remove_job", JobNameInput, "remove_job", "Remove a scheduled job", group="Jobs", local=True),
    Command("run_job_now", JobNameInput, "run_job_now", "Run a scheduled job immediately", group="Jobs", local=True),
    Command("run_due_jobs", NoInput, "run_due_jobs",
            "Run every job that is due (what `python main.py scheduler` does every hour)",
            group="Jobs", local=True, names=("scheduler",)),
    Command("list_actions", ListActionsInput, "list_actions",
            "Show the action log: every change made through this tool (logs/actions.jsonl)",
            group="Jobs", local=True, aliases={"l": "limit"}),
    Command("install_windows_task", InstallTaskInput, "install_windows_task",
            "Create an hourly Windows Task Scheduler entry for the scheduler (also prints the cron line for Linux/macOS)",
            group="Jobs", local=True),
    # README ----------------------------------------------------------------
    Command(
        "generate_readmes", GenerateReadmeInput, "generate_and_push_readmes",
        "Write README files for a repository (root plus code folders) from templates, or with AI when a prompt is given",
        aliases={"b": "branch", "o": "overwrite_existing", "overwrite": "overwrite_existing",
                 "p": "create_pr", "pr": "create_pr", "prompt": "user_prompt", "folders": "folder_readmes"},
        names=("generate_and_push_readmes",), group="README",
    ),
]


def commands_in(group: str) -> List[Command]:
    return [c for c in COMMANDS if c.group == group]


def confirm_message(command: Command, payload: BaseModel) -> str:
    """The exact action a destructive command is about to take, e.g. "Delete branch 'dev' of me/app"."""
    if command.confirm:
        return command.confirm.format(**payload.model_dump())
    return f"Run {command.name}"


def get_command(name: str) -> Optional[Command]:
    for command in COMMANDS:
        if name == command.name or name in command.names:
            return command
    return None


# ---------------------------------------------------------------------------
# Field introspection – how each front end renders an input model
# ---------------------------------------------------------------------------
@dataclass
class FieldSpec:
    name: str
    label: str
    help: str
    kind: str  # "bool", "int", "list" (of strings), "json" or "str"
    required: bool
    default: Any
    choices: Optional[List[str]]
    nullable: bool
    multiline: bool
    gui_default: Any
    secret: bool = False  # never shown, logged or sent to the LLM
    file: bool = False  # a path on this computer (GUI file picker)
    choices_from: Optional[str] = None  # command whose result fills a GUI dropdown


_UNION_TYPES = (Union, getattr(types, "UnionType", Union))


def field_specs(model: Type[BaseModel]) -> List[FieldSpec]:
    specs = []
    for name, info in model.model_fields.items():
        annotation, nullable = info.annotation, False
        if typing.get_origin(annotation) in _UNION_TYPES:
            args = [a for a in typing.get_args(annotation) if a is not type(None)]
            nullable = len(args) < len(typing.get_args(annotation))
            # Optional[int | str] (a number or a name) is entered as text
            annotation = args[0] if len(args) == 1 else str
        if typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
        extra = info.json_schema_extra if isinstance(info.json_schema_extra, dict) else {}
        choices = None
        if extra.get("json"):
            kind = "json"
        elif typing.get_origin(annotation) is typing.Literal:
            choices, kind = [str(a) for a in typing.get_args(annotation)], "str"
        elif annotation is bool and nullable:
            # Optional[bool]: true / false / leave unchanged
            choices, kind = ["true", "false"], "str"
        elif annotation is bool:
            kind = "bool"
        elif annotation is int:
            kind = "int"
        elif typing.get_origin(annotation) in (list, List):
            kind = "list"
        else:
            kind = "str"
        default = None if info.is_required() else info.get_default(call_default_factory=True)
        specs.append(FieldSpec(
            name=name,
            label=info.title or name.replace("_", " ").capitalize(),
            help=info.description or "",
            kind=kind,
            required=info.is_required(),
            default=default,
            choices=choices,
            nullable=nullable,
            multiline=bool(extra.get("multiline")),
            gui_default=extra.get("gui_default", default),
            file=bool(extra.get("file")),
            choices_from=extra.get("choices_from"),
            secret=bool(extra.get("secret")),
        ))
    return specs


def build_payload(command: Command, data: Dict[str, Any]) -> BaseModel:
    """Validate raw arguments (aliases allowed, e.g. ``prompt`` or ``yes``) into the command's model."""
    fields = command.input_model.model_fields
    resolved: Dict[str, Any] = {}
    for key, value in data.items():
        key = key.replace("-", "_")
        name = command.aliases.get(key, key)
        # "private" is an accepted legacy name in UpdateRepoInput
        if name not in fields and not (name == "private" and "visibility" in fields):
            raise ValueError(f"Unknown argument '{key}' for {command.name}. Valid: {', '.join(fields)}")
        resolved[name] = value
    return command.input_model.model_validate(resolved)


def format_validation_error(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'input'}: {e['msg']}" for e in exc.errors())


async def execute(server: Any, command: Command, payload: BaseModel, dry_run: bool = False) -> Any:
    """Run a command. Writes are appended to logs/actions.jsonl; with *dry_run* they only say what would happen."""
    if dry_run:
        return await dry_run_preview(server, command, payload)
    method = getattr(server, command.method)
    # A bulk command in preview mode changes nothing, so it is not logged
    logged = command.writes and not getattr(payload, "dry_run", False)
    try:
        result = await method(payload)
    except Exception as exc:
        if logged:
            action_log.record(command.name, payload, error=exc)
        raise
    if logged:
        action_log.record(command.name, payload, result=result)
    return result


async def dry_run_preview(server: Any, command: Command, payload: BaseModel) -> Any:
    """What a command would do, without doing it.

    Read-only commands simply run; bulk commands run their own per-repo preview; other
    writes describe the action (and, for files, whether they would be created or updated).
    """
    if not command.writes:
        return await execute(server, command, payload)
    if command.preview:
        return await execute(server, command, payload.model_copy(update={"dry_run": True, "confirm": False}))
    preview: Dict[str, Any] = {
        "dry_run": True,
        "command": command.name,
        "would": confirm_message(command, payload) if command.confirm else command.description,
        "target": action_log.describe_target(payload),
        "args": action_log._short_args(payload),
    }
    path = getattr(payload, "path", None) or getattr(payload, "repo_path", None)
    if command.name in ("write_file", "upload_file") and path and server is not None and server.client is not None:
        exists = await server.client.file_sha(payload.owner, payload.repo, path, getattr(payload, "branch", None))
        preview["would"] = f"{'Update' if exists else 'Create'} {path} in {payload.owner}/{payload.repo}"
    if command.destructive:
        preview["note"] = "Destructive: a real run asks you to confirm first."
    return preview


def safe_dump(payload: BaseModel) -> Dict[str, Any]:
    """Payload fields for logs and displays, with secret values masked."""
    secret = {s.name for s in field_specs(type(payload)) if s.secret}
    return {k: ("***" if k in secret else v) for k, v in payload.model_dump(mode="json").items()}


def to_jsonable(result: Any) -> Any:
    if isinstance(result, BaseModel):
        return result.model_dump()
    if isinstance(result, list):
        return [to_jsonable(r) for r in result]
    return result


def follow_up_for(command: Command, result: Any) -> Optional[Tuple[Command, Dict[str, Any]]]:
    """The command offered after *result* (e.g. create_issue after draft_issue) and its arguments."""
    if not command.follow_up or not hasattr(result, "follow_up_args"):
        return None
    args = result.follow_up_args()
    return (get_command(command.follow_up), args) if args else None


# Repository selection of the bulk commands, documented once for the LLM
_SELECTION_FIELDS = {"repos", "all_repos", "match_name", "match_topic", "match_visibility", "match_language",
                     "include_archived", "include_forks"}
# Set by the user or the front end, never by the LLM
_HIDDEN_FROM_LLM = {"confirm", "dry_run"}
MAX_LLM_DESCRIPTION = 90


def describe_commands_compact() -> str:
    """Short tool list for the agent: one line per command.

    The full list (describe_commands) is ~11,000 tokens – more than Groq's free tier allows per minute.
    """
    tags = {"bool": ":bool", "int": ":int", "list": ":list", "json": ":json", "str": ""}
    lines = [
        "Notation: name(arg, optional?, typed:int, choice:a|b). <repos> = pick repositories with "
        "repos:list (\"name\" or \"owner/name\") or all_repos:bool or match_name (glob) / match_topic / "
        "match_visibility:public|private / match_language.",
    ]
    for command in COMMANDS:
        args: List[str] = []
        specs = [s for s in field_specs(command.input_model) if s.name not in _HIDDEN_FROM_LLM]
        if any(s.name in _SELECTION_FIELDS for s in specs):
            args.append("<repos>")
        for spec in specs:
            if spec.name in _SELECTION_FIELDS:
                continue
            choices = "|".join(spec.choices) if spec.choices else ""
            tag = ":" + choices if choices and len(choices) <= 60 else tags[spec.kind]
            args.append(spec.name + ("" if spec.required else "?") + tag)
        flags = " [destructive]" if command.destructive else ""
        flags += " [previews first]" if command.preview else ""
        description = command.description
        if len(description) > MAX_LLM_DESCRIPTION:
            description = description[:MAX_LLM_DESCRIPTION].rsplit(" ", 1)[0] + "…"
        lines.append(f"- {command.name}({', '.join(args)}){flags}: {description}")
    return "\n".join(lines)


def describe_commands() -> str:
    """Tool documentation for the LLM, generated from the input models."""
    type_names = {"bool": "boolean", "int": "integer", "str": "string", "list": "list of strings", "json": "JSON"}
    lines = []
    for command in COMMANDS:
        lines.append(f"- {command.name}: {command.description}"
                     + (" (destructive – the user must confirm)" if command.destructive else ""))
        for spec in field_specs(command.input_model):
            type_name = " | ".join(f'"{c}"' for c in spec.choices) if spec.choices else type_names[spec.kind]
            status = "required" if spec.required else f"optional, default {spec.default!r}"
            lines.append(f"    {spec.name} ({type_name}, {status}): {spec.help}")
    return "\n".join(lines)
