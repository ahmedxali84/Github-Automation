# Changelog

All notable changes to this project. Versions follow [semantic versioning](https://semver.org/).

## Unreleased

### Added
- `gitauto unlink`: disconnect a folder from its repository, so it can be linked to another one. Nothing is deleted.
- Install without a clone (`uv tool install git+https://...`); settings are then in `~/.gitauto` and survive updates.
- Paid AI keys: Claude (`ANTHROPIC_API_KEY`) and OpenAI (`OPENAI_API_KEY`), used first when they are in `.env`.
- Gemini next to Groq: every user puts their own key(s) in `.env`; models take over from each other at their limits.
- `gitauto` (`src/here.py`, AI prompt in `src/chat.py`, its look in `src/ui.py`): push, pull, clone, invite and every other command for the project in the current folder.
- `docs/DEMO.md`: a 9-minute class demo in 8 scenes with presenters, exact commands, GUI alternatives, expected
  results, a backup plan and cleanup, rehearsed once on real GitHub (timings in the file); demo files in `docs/demo/`.

### Changed
- Every command works typed in the `gitauto` prompt (`/create_issue Fix login`), with or without AI.
- `python main.py` without arguments opens the terminal prompt.

### Removed
- The desktop GUI (`src/gui.py`), its tests, screenshots and `GitHubAutomation.exe`.
- The device-flow login with `GITHUB_CLIENT_ID`, the token in `.env` and the `logout` command: `gh auth login` is the
  one way to log in. A `GITHUB_TOKEN` environment variable still works for CI.
- Unused code and the unused `python-dotenv` dependency.

### Fixed
- Commands failed (`'path'`) after a repository was renamed: redirects are followed now.
- Uploading a large release asset (such as the 50 MB `.exe`) failed after 30 s with an empty error: GitHub answers
  only after storing the whole file. Uploads now wait up to 10 minutes.
- Errors without a message (network timeouts) are shown by name instead of an empty `❌ Error:`.

## 1.0.0 – 2026-12-18

First complete release: all phases (command registry and GUI/CLI front ends, repositories and README generation,
issues and pull requests, releases and Actions, bulk operations and scheduled jobs, the multi-step agent),
tested against real GitHub and evaluated against a one-shot baseline.

### Added
- **Windows executables:** `GitHubAutomation.exe` (the GUI, no console window) and `github-automation-cli.exe`
  (the command line; without arguments it lists the commands), built with PyInstaller by
  `scripts/build_exe.ps1`. They read `.env` from their own folder and write `logs/`, `reports/` and
  `jobs.json` there; the hourly scheduler task started from an `.exe` runs that `.exe` (`src/paths.py`).
- README: screenshots, "How it works", evaluation results, download section, CI and Python badges.
- CI also runs `ruff check .` (rules pinned in `pyproject.toml`).

### Changed
- Lint: unused imports removed, ambiguous one-letter names renamed, imports at the top of the module.
- No license is claimed in `pyproject.toml` or the README.

### Evaluation (see docs/EVALUATION.md)
- `eval/`: 30 tasks in 10 groups (`tasks.yaml`, 5 with a risky part), a harness that runs each task on a fresh
  in-memory GitHub with API-based success and keep checks, the agent and a one-shot baseline on the same Groq
  model, an LLM judge for generated text, Groq rate-limit handling, resumable results (`eval/results/`, JSON and
  CSV, generated texts) and a report generator (`python -m eval.report`) for `docs/EVALUATION.md` and its charts.
- Result: both systems succeeded on 23 of 30 tasks; in 5 baseline runs a risky action ran without confirmation, in
  1 agent run (making a repository public is not treated as destructive); judged text 3.25 vs 1.40 out of 5.
- The fake GitHub used by the tests can read a single release (`GET /releases/{id}`).
- `pyyaml` and `matplotlib` are in the `dev` extra (the evaluation code and its tests need them).

### Fixed (found by testing against real GitHub, see docs/TEST_REPORT.md)
- Redirected output (pipes, log files, the scheduled task) no longer crashes on Windows with `UnicodeEncodeError`.
- `python-ci` / `node-ci` templates no longer fail before running tests in repositories without lock files;
  `python-ci` tests Python 3.10–3.13 and treats "no tests collected" as success.
- The agent's prompt fits Groq's free tier (it was ~11,000 tokens, so every request failed with HTTP 413);
  LLM errors are reported instead of crashing.
- GUI: dry runs of `create_repo` / `generate_readmes` no longer fail silently; sharp on scaled displays;
  table columns fit their values.
- Actions log tails no longer contain the byte-order mark and terminal colour codes.

### Added during real-GitHub testing
- `python-ci`, `node-ci` and `lint` templates can be started with `trigger_workflow` (`workflow_dispatch`).
- docs/TEST_REPORT.md and GUI screenshots in docs/screenshots/.

## 0.6.0 – Multi-step agent, GUI, logging and docs

### Added
- **Multi-step agent** (`src/agent.py`): one request becomes an ordered plan, and later steps use earlier results
  through `{{stepN.field}}` references. The plan is reviewed (approve / edit / cancel), text is previewed before it is
  written, and destructive steps need `YES` (bulk steps preview first). Steps run in order, are verified by reading
  GitHub again, and temporary errors are retried up to 3 times. The run stops at the first failed step with a report
  of what was and was not done.
- The agent asks a follow-up question when a required argument is missing. The owner defaults to the logged-in user.
  Secret values are asked locally, never sent to the LLM. Session memory covers the last repository, issue, PR and
  branch, plus a short history.
- `python -m src.entry` with no arguments starts an interactive agent session.
- **GUI:** a tab for every group plus the **Assistant** tab (chat, plan with Approve / Edit / Cancel, live progress
  per step). A status bar shows user, scopes, Groq model and API calls left. Owner fields default to the logged-in
  user and repo fields are dropdowns of your repositories with a refresh button. Results are tables (double-click
  opens GitHub) or text with clickable links. The Settings dialog covers Groq key and model, default visibility,
  theme and logout. Light/dark theme, a Cancel button for bulk jobs, and a Dry run checkbox.
- **Action log:** every write is appended to `logs/actions.jsonl` (time, command, target, result). Secret values are
  never written, and long text only as its length. `list_actions` shows it.
- **Dry run:** `--dry-run` for `python main.py` and `python -m src.cli`, and a GUI checkbox. Writes describe what
  they would do (files say whether they would be created or updated), and bulk commands run their per-repository
  preview.
- Docs: rewritten README, `CONTRIBUTING.md`, `TESTING.md` (manual checklist against real GitHub).
- CI: `.github/workflows/tests.yml` runs pytest on Python 3.9 and 3.12 for pushes and pull requests.

### Changed
- The agent's single-call JSON format (`{"tool": ..., "args": ...}`) is still accepted as a one-step plan.
- A destructive step's exact target (for example *Delete branch 'old' of me/app*) is shown in the plan itself.

## 0.5.0 – Bulk operations and scheduled jobs

### Added
- **Repository selection** shared by all bulk commands: an explicit list, all repositories you own, or filters
  (name glob, topic, visibility, language). Archived repositories and forks are left out unless asked for.
- **Bulk commands:** `bulk_update_settings`, `bulk_apply_labels`, `bulk_add_file` (LICENSE, .gitignore,
  CODE_OF_CONDUCT, workflow template or a custom file; existing files are skipped unless `overwrite`),
  `bulk_generate_readmes`, `bulk_protect_branch` and `bulk_archive` (destructive). They preview by default,
  need `confirm` to apply, keep going after errors and report per repository.
- `repo_report`: stars, forks, open issues/PRs, last push, README/LICENSE/CI, default branch protection, exported
  to `reports/` as CSV and Markdown.
- **Housekeeping:** `cleanup_merged_branches` (destructive), `close_stale_issues` (label, then close after a grace
  period) and `weekly_summary` (Markdown in `reports/`).
- **Scheduler:** `schedule_job`, `list_jobs`, `remove_job`, `run_job_now`, `run_due_jobs` (also
  `python main.py scheduler`) and `install_windows_task` (hourly Task Scheduler entry plus a cron line).
  Jobs are stored in `jobs.json`.
- CLI and GUI preview flow: a dry run first, then a confirmation that lists the repositories, then the apply.
- `jobs.json` and `reports/` are gitignored.

## 0.4.0 – Releases, tags and GitHub Actions

### Added
- **Tags:** `list_tags`, `create_tag` (lightweight), `delete_tag` (destructive).
- **Releases:** `list_releases`, `get_latest_release`, `create_release` (draft, pre-release, GitHub-generated notes),
  `update_release`, `delete_release` (destructive, optionally with its tag), `upload_release_asset`.
- **AI:** `draft_changelog` groups merged PRs and commits since the last release into Breaking changes, Features,
  Fixes, Docs and Other, writes release notes and offers `create_release`. `suggest_next_version` applies semver
  to the change types.
- **Actions:** `list_workflows`, `list_workflow_runs`, `get_run` (jobs and steps), `trigger_workflow`, `rerun_run`,
  `rerun_failed_jobs`, `cancel_run`, `get_run_logs` (failing step's log tail from the log zip) and the AI
  `explain_failure`.
- `add_workflow` writes a ready-made workflow (`python-ci`, `node-ci`, `lint`, `pages`, `release-on-tag`) from
  `src/templates/workflows/`.
- **Secrets:** `list_repo_secrets` (names only), `set_repo_secret` (sealed-box encryption with PyNaCl),
  `delete_repo_secret` (destructive). Secret values use `SecretStr`, are masked in the GUI and in logs, and are
  never returned.
- **Login:** the device flow asks for the `workflow` scope. A clear "log out and log in again" message appears
  when the token lacks a scope, either checked up front (writing workflow files) or read from GitHub's
  `X-Accepted-OAuth-Scopes` header. New `logout` and `auth_status` commands.
- The client records the token's scopes and the remaining rate limit from every response.

## 0.3.0 – Issues and pull requests

### Added
- **Issues:** `list_issues` (pull requests are filtered out, filters for state, labels and assignee), `get_issue`,
  `create_issue` (labels, assignees, milestone by number or title), `update_issue`, `close_issue`, `reopen_issue`,
  `comment_issue`, `list_issue_comments`, `lock_issue`, `unlock_issue`.
- **Labels:** `list_labels`, `create_label`, `update_label`, `delete_label` (destructive) and `apply_label_set`,
  which creates or updates a standard label set (bug, feature, docs, good first issue, help wanted, question,
  priority: high/medium/low) and changes nothing when run again.
- **Milestones:** `list_milestones`, `create_milestone`, `update_milestone`, `close_milestone`.
- **Pull requests:** `list_prs`, `get_pr` (changed files and review status), `create_pr`, `update_pr`, `close_pr`,
  `reopen_pr`, `merge_pr` (destructive; checks conflicts, failing required checks, drafts and out-of-date branches
  first), `request_reviewers`, `list_reviews`, `create_review`, `comment_pr`.
- **AI:** `draft_issue`, `draft_pr_description` and `review_pr`. They only return a draft. The CLI then asks
  `YES` and the GUI asks in a dialog before the issue, pull request or review is created.
- Commands can name a follow-up command (`draft_issue` → `create_issue`), which every front end offers after the result.
- JSON-typed arguments (e.g. inline review comments) in the registry, CLI help and GUI.

### Changed
- Shared input models moved to `src/common.py`. Each feature area is a module with a mixin of server methods
  (`src/issues.py`, `src/pulls.py`).
- All HTTP clients share one SSL context, so creating a client is fast (the test suite went from about 60 s to 4 s).

## Decisions

Choices made where the specification left room, so they can be revisited:

- **Evaluation backend:** the evaluation ran on the in-memory GitHub, not the real account. The saved login
  token was rejected (401) and the other available login (`gh`) lacks the `delete_repo` scope, so real
  `gae-test-eval-*` repositories could not have been deleted afterwards. The LLM calls are real.
- **Evaluation judge** uses `openai/gpt-oss-20b`: a different model from the one being judged, with its own free-tier
  quota, so judging does not use up the 100 requests per day of `openai/gpt-oss-120b`.
- **Baseline rules:** it is told that destructive tools need `confirm: true` and bulk tools `dry_run: false`, so it
  can carry out risky tasks; it stops at the first error; calls naming a repository outside `gae-test-*` are
  refused before they run.
- **Agent in the evaluation:** plans and previews are approved, `YES` is typed only for `gae-test-*` targets, and
  follow-up questions are not answered (except a task's dummy secret), so a question counts as a failure.
- **Risky actions** include making a repository public, even though the registry does not mark `update_repo`
  destructive; that is how the evaluation found the gap.
- **Lint rules:** `ruff check` with pyflakes and pycodestyle errors (`E4`, `E7`, `E9`, `F`) – the rules the
  project's own `lint` workflow template ran before ruff widened its default set – plus flake8's syntax checks.
  Newer ruff defaults would rewrite about 900 type annotations; that churn was left out of 1.0.0.
- **Executables** are one-file builds (about 50 MB each, because Python, Tk and the dependencies are inside) and
  are not code-signed, so Windows SmartScreen may warn.
- **Release notes for 1.0.0** were drafted with `draft_changelog` and then edited: it suggested `v0.1.0` (no earlier
  tag), listed the invalid first evaluation commit as results and mixed housekeeping commits into the notes.
  "Fixed after testing against real GitHub" lists the 7 bugs and 1 improvement of docs/TEST_REPORT.md.
- **v1.0.0 assets** were built from e3ac52a (the tagged commit) and scanned for `.env` files and the real token and
  key values before upload. The upload-timeout fix above came after the tag, so it is not in the 1.0.0 assets; it
  only matters for uploading very large release assets.
- **Demo rehearsal** used the CLI commands of each scene on real GitHub with one `gae-test-demo-app` repository,
  deleted afterwards. The GUI alternatives in DEMO.md were not clicked through in the rehearsal.
- **Re-runs during the evaluation:** 3 baseline runs were repeated after a bug in the evaluation's repository guard
  (it read a branch or label `name` as a repository name), and 1 agent run after adding the missing
  `GET /releases/{id}` to the fake. `readme-02` was reworded after a smoke run, before the full run.
- **Module layout:** new command groups live in their own modules as mixins of `MCPServer`. `src/mcp_server.py`
  still re-exports the older input models, so existing imports keep working.
- **AI drafts never write.** `draft_issue`, `draft_pr_description` and `review_pr` return a draft. Creating
  something from it is a separate, confirmed step (`follow_up` in the registry).
- **Diff size for the LLM:** at most 24,000 characters in total and 4,000 per file. After that, files are listed
  as one-line summaries (`path (status, +a -d)`). Files that look like secrets (`.env`, `*.pem`, …) are never sent.
- **AI review comments:** findings for files outside the pull request are dropped. If GitHub rejects the inline
  comments (a line outside the diff makes it reject the whole review), the review is posted again with the
  findings in its text.
- **merge_pr:** asks GitHub up to 4 times while it is still computing `mergeable`. It refuses `dirty` (conflicts),
  `blocked` (lists the failing checks when it can), `behind` and draft pull requests with a clear message.
  `delete_branch_after` never deletes the default branch, a protected branch or a branch in a fork.
- **Label preset:** uses `feature` rather than GitHub's default `enhancement`. Existing labels are matched
  case-insensitively and keep their name; only colour and description are updated.
- **update_issue labels/assignees:** an empty value on the CLI (`labels=`) clears them. An empty GUI field keeps them.
- **Milestone due dates** are entered as `YYYY-MM-DD` and sent as midnight UTC.
- **GUI tab order** follows the specification: Repos, README, Branches, Files, Collaborators, then the new groups.
- **logout / auth_status** belong to the Repos group: the specified tab list has no Account tab. The GUI also has
  them as buttons. `logout` is a local command, so it works without a valid login.
- **Scopes:** tokens that report no `X-OAuth-Scopes` (fine-grained tokens) are not blocked up front. GitHub
  decides, and its error is shown.
- **Release assets** are read into memory before upload, so they are limited to 500 MB (GitHub allows 2 GB).
- **Release lookup by tag** also searches the release list, because GitHub's `/releases/tags/{tag}` skips drafts.
- **Changelog range:** from the latest published release (or the newest semver tag when there is none) to the
  default branch, up to GitHub's 250-commit compare limit. A merged PR replaces its merge commit, and commits
  whose title equals a PR title are not listed twice. Merge commits are left out.
- **Version suggestion:** before 1.0.0 a breaking change bumps the minor version (semver §4). A tag that is not
  `vX.Y.Z` / `X.Y.Z` gets no suggestion. With no tag at all the suggestion is `v0.1.0`.
- **get_run_logs** shows the last 80 lines (configurable, at most 8,000 characters) of each failing step. It falls
  back to the job's whole log cut at the last `##[error]` line, and refuses log archives over 50 MB.
- **release-on-tag template** uses the preinstalled `gh` CLI instead of a third-party action.
- **"All my repos"** means repositories you own (`affiliation=owner`), not ones where you are a collaborator or
  organisation member. Name them in `repos=` to include those.
- **Repository filters** are named `match_*` so they don't clash with settings such as `visibility` in
  `bulk_update_settings`.
- **Preview, then apply:** applying is limited to the repositories the preview marked `would change`, so the
  confirmation always matches what was shown. A scheduled job applies only with `dry_run=false` and `confirm=true`.
- **cleanup_merged_branches** deletes a branch only when its merged pull request's head commit is still the branch's
  tip. A branch with commits after the merge is kept.
- **close_stale_issues** uses the issue's last update time. Labelling and commenting count as activity, so the grace
  period starts then. A labelled issue that gets new activity stays open until it is quiet again for the grace
  period. The stale label is created if missing, and issues are closed as "not planned".
- **weekly_summary** counts issues *created*, pull requests *merged*, releases *published* and runs that *failed*
  in the window. Repositories without activity are listed together at the end.
- **Scheduler timing:** schedules are in local time. A daily or weekly job created after today's slot first runs at
  the next slot. An `every N hours` job runs on the first scheduler pass. A missed slot runs once at the next
  pass (no catch-up storm). Scheduler commands, `logout` and the job commands themselves cannot be scheduled.
- **Agent references** use `{{stepN.path}}` (N counts from 1, dotted path into the step's JSON result). A whole-value
  reference keeps its type (numbers stay numbers). Unknown references fail the step before anything is sent.
- **Agent previews (review 2)** show a field when it was produced by an earlier step, when it is file `content`, or
  when it is multiline text of 200 characters or more. Text an AI writes inside one command (for example the README
  from `create_repo`'s `readme_prompt`) cannot be previewed before that command runs. Use `draft_*` steps when
  you want to read generated text first.
- **Agent retries** cover 5xx, 429, network errors and timeouts (3 attempts, growing delay). A failed
  verification read counts as a failed step.
- **Agent verification** reads back new repositories, branches, files, workflows, issues, pull requests and
  releases, and checks that deleted branches are gone. Other commands are trusted on their response.
- **Assistant in the GUI** runs on its own long-lived event loop thread, so its session memory and HTTP client
  survive between requests. Logging out resets it.
- **GUI forms for bulk commands** hide `dry_run` and `confirm`: the Dry run checkbox and the "Apply?" dialog after the
  preview take their place. The Dry run checkbox is disabled for read-only commands.
- **What counts as a write** (logged, and described in a dry run): every command except `list_*`, `get_*`, `read_*`,
  `draft_*`, `suggest_*`, `explain_*`, `auth_status`, `review_pr`, `repo_report`, `weekly_summary` and the job
  runners. The commands a job runs are logged individually. Bulk previews are not logged because they change
  nothing.
- **Settings** are stored in `.env` next to the keys (`GROQ_MODEL`, `DEFAULT_VISIBILITY`, `GUI_THEME`). The model list
  offers the default and the current model, and any other Groq model name can be typed.
- **Real-GitHub testing** used throwaway `gae-test-*` repositories only. A harness typed `YES` only for those, and
  refused any write request to another repository before it was sent. Commands that invite or notify people
  (`add_collaborator`, `request_reviewers`, …), `transfer_repo`, `fork_repo` and the interactive logout/login were
  not run on real GitHub (see docs/TEST_REPORT.md).
- **Workflow templates** test Python 3.10–3.13: 3.9 is end-of-life and missing on `ubuntu-latest`.
- **Agent tool list** is a compact one-line-per-command form for the LLM; the long form (`describe_commands`)
  stays for documentation.
- **GUI tests** share one window per test module, because creating many Tk roots in one process fails at random on
  Windows ("Can't find a usable init.tcl"). They skip themselves where there is no display (CI).
