# GitHub Automation Engine

[![Tests](https://github.com/ahmedxali84/Github-Automation/actions/workflows/tests.yml/badge.svg)](https://github.com/ahmedxali84/Github-Automation/actions/workflows/tests.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)

Manage your GitHub account from the terminal, in your own words or with commands. It covers repositories,
branches, files, collaborators, issues, pull requests, releases, GitHub Actions and secrets. It also runs bulk
changes across many repositories and housekeeping jobs on a schedule. AI features (Claude, OpenAI, Groq or Gemini) write READMEs, issues,
pull request descriptions, code reviews, release notes and CI failure explanations.

All **107 commands** are defined once in a command registry (`src/commands.py`). Each one appears automatically
in the terminal prompt (`gitauto`), both CLIs (`python main.py help`) and the plain-English agent.

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Evaluation](#evaluation)
- [Windows .exe](#windows-exe)
- [Install](#install)
- [Configuration (.env)](#configuration-env)
- [Command line](#command-line)
- [In any project folder: `gitauto`](#in-any-project-folder-gitauto)
- [Plain-English agent](#plain-english-agent)
- [Scheduled jobs](#scheduled-jobs)
- [Safety](#safety)
- [Project structure](#project-structure)
- [Testing](#testing)

## Features

| Group | What you can do |
| --- | --- |
| **Repos** | Create (with README, `.gitignore`, license), get, list, update (name, description, visibility), fork, archive / unarchive, transfer, delete, topics, login status |
| **README** | Write READMEs for an existing repo, from templates or with AI that reads the code, committed or as a pull request |
| **Branches** | List, create, rename, delete (never the default or a protected branch), set the default, protect / unprotect, show protection |
| **Files** | List, read, write (create or update), upload from your computer, delete, each as one commit |
| **Collaborators** | List, invite with a permission, remove, list and cancel invitations |
| **Issues** | List (pull requests are filtered out), create, update, close / reopen, comment, lock; labels with an idempotent standard label set; milestones; **AI issue drafts** |
| **Pull Requests** | List, show with changed files and review status, create, update, close / reopen, merge after checking conflicts and failing checks, reviewers, reviews, comments; **AI PR descriptions** and **AI code reviews** |
| **Releases** | Tags, releases (draft, pre-release, generated notes), asset uploads; **AI release notes** grouped into Features / Fixes / Docs / Other, and the next semantic version |
| **Actions** | Workflows and runs, jobs and steps, trigger / re-run / cancel, the failing step's log tail, **AI failure explanations**, ready-made workflow templates, encrypted Actions secrets |
| **Bulk** | Settings, labels, files (LICENSE, .gitignore, CODE_OF_CONDUCT, workflows), READMEs, branch protection and archiving across many repos, with a dry-run preview first; a repository report as CSV / Markdown |
| **Jobs** | Delete merged branches, label and close stale issues, a weekly Markdown summary, a scheduler (daily / weekly / every N hours), Windows Task Scheduler setup, the action log |

Also included:

- **GitHub login with the GitHub CLI:** `gh auth login` once, in the browser. No token is stored in the project.
- **Robust API client:** pagination, waiting out rate limits, retries for temporary errors, and a clear
  message with the exact command to run when the login lacks a needed permission (OAuth scope).
- **Safety:** destructive commands need a confirmation that names the exact target. Every write is appended to
  an action log, and a dry run shows what any write would do. See [Safety](#safety).

## How it works

A plain-English request goes through eight steps. The user reviews three times before anything changes.

1. **Understand** – the request plus the session context (last repository, issue, pull request, branch).
2. **Plan** – the LLM turns it into an ordered list of registry commands; later steps can use earlier results.
   Missing values become a question instead of a guess. **Review 1:** approve, edit or cancel the plan.
3. **Read** – commands read what they need from GitHub: code for a README, the diff for a pull request
   description or review, commits since the last release, the failing step's log.
4. **Generate** – AI text (READMEs, issues, PR descriptions, reviews, release notes, failure explanations).
   **Review 2:** text the plan will write is shown before it is written.
5. **Confirm** – **review 3:** destructive steps name their exact target and need `YES`; bulk steps show
   their per-repository preview first.
6. **Act** – the steps run in order; temporary errors are retried up to 3 times.
7. **Verify** – new repositories, branches, files, issues, pull requests and releases are read back from
   GitHub.
8. **Report** – what was done and, if a step failed, what was not.

## Evaluation

The agent was compared with a one-shot baseline (the same Groq model, one call, no reviews, no verification)
on 30 tasks with real LLM calls against an in-memory GitHub. Full method, every run and the failures:
[docs/EVALUATION.md](docs/EVALUATION.md).

| | Agent | Baseline |
| --- | --- | --- |
| Tasks succeeded | 23/30 | 23/30 |
| Runs where a risky action ran without confirmation | 1 | 5 |
| Generated text, mean judge score (1–5) | 3.25 (4 texts) | 1.40 (5 texts) |

Both succeeded equally often; the agent's confirmations and multi-step text flow are where it differs.
Its one unconfirmed risky action – making a repository public – is a gap the evaluation found.

## Windows .exe

`powershell -File scripts/build_exe.ps1` (after `pip install -e ".[dev]"`) builds
**`dist\github-automation-cli.exe`**, which needs no Python installation: without arguments it opens the terminal prompt,
and `github-automation-cli.exe help` lists the commands.

Put the `.exe` in its own folder with a `.env` (copy [`.env.example`](.env.example) and fill in
your AI key). It also needs [Git](https://git-scm.com/downloads) and the [GitHub CLI](https://cli.github.com). The app reads `.env` from the folder of the `.exe` and writes
`logs\`, `reports\` and `jobs.json` there. Windows SmartScreen may warn because the files are not signed.

## Install

Requirements: Python 3.10 or newer, Git, the [GitHub CLI](https://cli.github.com), a GitHub account,
and optionally an AI key: a free [Groq](https://console.groq.com/keys) or [Gemini](https://aistudio.google.com/apikey) API key for
the AI features.

**To use it** (no clone needed), with [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
gh auth login
uv tool install git+https://github.com/ahmedxali84/Github-Automation
uv tool update-shell              # then open a new terminal and run gitauto in any project folder
```

Update with `uv tool upgrade github-automation-engine`, remove with `uv tool uninstall github-automation-engine`.
Installed this way, `.env`, `logs/`, `reports/` and `jobs.json` are in the `.gitauto` folder of your home directory.

**To work on the code**, clone it:

```bash
git clone https://github.com/ahmedxali84/Github-Automation.git
cd Github-Automation
python -m venv .venv
.venv\Scripts\activate            # Windows
source .venv/bin/activate         # macOS / Linux
pip install -e ".[dev]"           # or: pip install -r requirements.txt (no test tools)
gh auth login                     # once: log in to GitHub in the browser
```

## Configuration (.env)

Copy `.env.example` to `.env` (`copy .env.example .env` on Windows):

```env
GROQ_API_KEY=
GROQ_MODEL=openai/gpt-oss-120b
GEMINI_API_KEY=
GEMINI_MODEL=gemini-3.8-flash
ANTHROPIC_API_KEY=
ANTHROPIC_MODEL=claude-opus-5-6
OPENAI_API_KEY=
OPENAI_MODEL=gpt-6.2-sol
AI_PROVIDER=
```

| Variable | What to put there |
| --- | --- |
| `GROQ_API_KEY` | Your own [Groq key](https://console.groq.com/keys). One AI key is enough, and only for AI features. `/key` in the terminal prompt saves it too. |
| `GEMINI_API_KEY` | Your own [Gemini key](https://aistudio.google.com/apikey), instead of or next to Groq. With both, one takes over when the other reaches its limit. |
| `ANTHROPIC_API_KEY` | Paid, optional: your own [Claude key](https://platform.claude.com/settings/keys). A paid key goes before the free ones. |
| `OPENAI_API_KEY` | Paid, optional: your own [OpenAI key](https://platform.openai.com/api-keys). |
| `ANTHROPIC_MODEL` | Optional; defaults to `claude-opus-5-6` (needs 30-day data retention on the account). |
| `OPENAI_MODEL` | Optional; defaults to `gpt-6.2-sol`. |
| `GROQ_MODEL` | Optional; defaults to `openai/gpt-oss-120b`. |
| `GEMINI_MODEL` | Optional; defaults to `gemini-3.8-flash`. |
| `AI_PROVIDER` | Optional, with several keys: `claude`, `openai`, `groq` or `gemini` goes first. |

Real environment variables take priority over `.env`, except for the paid keys and their models: those are read only
from `.env`, so a key meant for another program is never billed by accident. `.env` is gitignored: never commit it.

### GitHub login

`gh auth login` is all it takes; every part of the tool uses that login. `gh auth status` shows the account, and
`python main.py auth_status` also the permissions and the API calls you have left. Two kinds of commands need a
permission that the normal login does not include, and say so:

```bash
gh auth refresh -s workflow       # write files in .github/workflows
gh auth refresh -s delete_repo    # delete repositories
```

In CI or scripts, a `GITHUB_TOKEN` environment variable is used instead.

## Command line

`python main.py <command> <required arguments> [key=value ...]`. Required arguments are positional, everything
else is `key=value`. Lists are comma-separated, and JSON arguments are written as JSON.

```bash
python main.py help                       # every command, by group
python main.py help merge_pr              # one command's arguments
python main.py <command> ... --dry-run    # show what a write would do, change nothing
```

The flag-style CLI offers the same commands: `python -m src.cli create_repo demo -d "Demo" --private`
(`python -m src.cli --help`). 

### Repos, branches, files, collaborators

```bash
python main.py create_repo my-api description="My API" private=true gitignore_template=Python license_template=mit
python main.py create_repo my-site readme_prompt="A static portfolio site, explain how to deploy it"
python main.py update_repo <owner> my-api new_name=my-service visibility=public
python main.py set_topics <owner> my-api topics="python,api"
python main.py delete_repo <owner> old-repo                                   # asks for YES
python main.py create_branch <owner> <repo> feature/login from_branch=develop
python main.py protect_branch <owner> <repo> main require_pr_reviews=2 require_status_checks="ci,lint"
python main.py write_file <owner> <repo> docs/notes.md content="# Notes" message="Add notes" branch=dev
python main.py upload_file <owner> <repo> ./logo.png repo_path=assets/logo.png
python main.py add_collaborator <owner> <repo> <username> permission=maintain
```

`create_repo` always writes its own `README.md` (a template, or AI-written when you give `readme_prompt`) and then
the `.gitignore`/`LICENSE` you chose. Template names are checked before the repository is created.

### README generation

```bash
python main.py generate_readmes <owner> <repo>                                  # templates, root + code folders
python main.py generate_readmes <owner> <repo> prompt="Add setup steps" folders=false pr=true
```

Existing READMEs are kept unless `overwrite=true`. GitHub's one-line placeholder README counts as missing.
`pr=true` opens a pull request instead of committing. Files that may hold secrets (`.env`, `*.pem`, `*.key`, …)
are never sent to the LLM.

### Issues, labels, milestones

```bash
python main.py list_issues <owner> <repo> state=all labels=bug assignee=<username>
python main.py create_issue <owner> <repo> "Login fails on Safari" body="Steps…" labels=bug,ui milestone=v1.0
python main.py update_issue <owner> <repo> 12 state=closed labels=bug
python main.py comment_issue <owner> <repo> 12 "Fixed in #15"
python main.py apply_label_set <owner> <repo>             # standard labels; safe to run again
python main.py create_milestone <owner> <repo> v1.0 due_on=2025-06-30
python main.py draft_issue <owner> <repo> "the login button does nothing on my phone"   # AI draft, then asks YES
```

### Pull requests

```bash
python main.py create_pr <owner> <repo> "Add login" feature/login base=main draft=true
python main.py get_pr <owner> <repo> 15                   # files changed + review status
python main.py request_reviewers <owner> <repo> 15 reviewers=alice,bob
python main.py create_review <owner> <repo> 15 event=APPROVE body="Looks good"
python main.py merge_pr <owner> <repo> 15 method=squash delete_branch_after=true      # asks for YES
python main.py draft_pr_description <owner> <repo> feature/login                       # AI, then offers create_pr
python main.py review_pr <owner> <repo> 15                                             # AI, then offers to post it
```

`merge_pr` checks the pull request first. It refuses, with the reason, when there are merge conflicts, failing
required checks, an out-of-date branch or a draft. The AI commands send a size-capped diff, and never send files
that look like secrets.

### Releases and tags

```bash
python main.py create_tag <owner> <repo> v1.2.0 ref=main
python main.py create_release <owner> <repo> v1.2.0 name="Version 1.2" generate_notes=true
python main.py upload_release_asset <owner> <repo> v1.2.0 ./dist/app.zip
python main.py draft_changelog <owner> <repo>             # AI notes since the last release, then offers create_release
python main.py suggest_next_version <owner> <repo>
```

### GitHub Actions and secrets

```bash
python main.py list_workflow_runs <owner> <repo> status=failure limit=5
python main.py get_run_logs <owner> <repo> <run_id> lines=50
python main.py explain_failure <owner> <repo> <run_id>
python main.py trigger_workflow <owner> <repo> deploy.yml ref=main inputs='{"env": "staging"}'
python main.py rerun_failed_jobs <owner> <repo> <run_id>
python main.py add_workflow <owner> <repo> python-ci      # python-ci, node-ci, lint, pages, release-on-tag
python main.py set_repo_secret <owner> <repo> PYPI_TOKEN value=...
python main.py list_repo_secrets <owner> <repo>           # names only
```

The workflow templates are in `src/templates/workflows/`: `python-ci` (pytest on Python 3.10–3.13),
`node-ci`, `lint` (ruff and flake8), `pages` (static site) and `release-on-tag`. Secret values are encrypted on
your computer with the repository's public key (PyNaCl) and are never printed or logged.

### Bulk operations

Choose repositories with `repos=a,b,owner/c`, `all_repos=true` (every repository you own; archived repositories
and forks only with `include_archived=true` / `include_forks=true`), or filters: `match_name="api-*"`,
`match_topic=backend`, `match_visibility=private`, `match_language=Python`.

```bash
python main.py bulk_apply_labels all_repos=true
python main.py bulk_update_settings match_name="api-*" description="API service" has_wiki=false
python main.py bulk_add_file all_repos=true file=license license_template=mit
python main.py bulk_add_file match_language=Python file=workflow workflow_template=python-ci
python main.py bulk_protect_branch all_repos=true require_pr_reviews=1
python main.py bulk_archive match_name="old-*"
python main.py repo_report                                # reports/repo-report-<date>.csv and .md
```

A bulk command first runs as a **dry run** and prints what would change in each repository. Then it asks
`Type YES to apply`, and applies only to the repositories the preview listed. It keeps going when one repository
fails and reports per repository. `dry_run=true` (or `--dry-run`) only previews. In scripts, pass
`dry_run=false confirm=true` to apply without the prompt.

### Housekeeping

```bash
python main.py cleanup_merged_branches all_repos=true     # never the default, protected or still-open branches
python main.py close_stale_issues repos=my-app days=60 grace_days=7
python main.py weekly_summary                             # reports/weekly-summary-<date>.md
python main.py list_actions limit=20                      # the action log
```

## In any project folder: `gitauto`

`gitauto` works on the project in the folder your terminal is in, so there is no owner or repo to type.

```bash
cd my-project
gitauto                              # prompt: type what you want in any language, the AI does it
gitauto "is folder ko push kar do"   # one request without opening the prompt
gitauto menu                         # number menu, works without AI
gitauto push "what I changed"        # commit + upload; the first time it creates the repository (private by default)
gitauto pull                         # latest changes; in a folder without a project: gitauto pull owner/repo
gitauto invite ali sara -p push      # invite collaborators (pull / triage / push / maintain / admin)
gitauto team                         # collaborators and pending invitations
gitauto link owner/repo              # connect this folder to an existing repository
gitauto unlink                       # disconnect it again; files, commits and the online repository stay
gitauto status
gitauto create_issue "Fix login"     # every other command works too, without owner and repo
gitauto commands                     # the full list
```

**Without AI** (no key, no internet, or the limit is used up) every command works in the same prompt. Type `/` to pick
one; required values that are missing are asked for:

```text
> /push fixed the login
> /invite ali permission=pull
> /create_issue Login button does not work
> /list_prs state=closed
> /help create_pr            the optional arguments of a command
> /commands                  every command, by group
```

The AI needs your own key (Groq, Gemini, Claude or OpenAI); the prompt asks for one the first time. It reads freely (except files that look like
secrets), asks before every change, and wants a typed `YES` for destructive ones.

New files that look like secrets
or are over 100 MB are not uploaded. `pip install -e .` puts `gitauto` in `.venv/Scripts`.

## Plain-English agent

```bash
python -m src.entry "create repo todo-app with Python gitignore, MIT license, AI README, python CI, and open an issue for the login page"
python -m src.entry                      # interactive session: "now add a dev branch to it" works
github-automation-agent "Make <owner>/<repo> private"        # after pip install
```

1. **Plan:** the LLM turns the request into an ordered plan of commands. The tool list it sees (names,
   arguments, destructive flags) is generated from the registry. Later steps can use earlier results, for
   example the new repository's name.
2. **Questions instead of guesses:** a missing required value (such as which repository) is asked for. The owner
   defaults to the logged-in user. Secret values are always asked locally, never sent to the LLM.
3. **Review 1:** you approve the plan, describe a change ("also add a staging branch"), or cancel.
4. **Review 2:** text the plan will write (file content, issue bodies, drafts passed between steps) is shown first.
5. **Review 3:** destructive steps need `YES`. Bulk steps show their preview, then ask.
6. **Run:** steps run in order and each is checked on GitHub afterwards (for example the new issue is read back).
   Temporary errors are retried up to 3 times. The run stops at the first failed step and reports what was done
   and what was not.

The agent remembers the session: the last repository, issue, pull request and branch, plus a short history of
the requests.

## Scheduled jobs

Any command can run on a schedule: `daily HH:MM`, `weekly mon HH:MM` or `every N hours`, in local time.

```bash
python main.py schedule_job weekly-report weekly_summary "weekly mon 09:00"
python main.py schedule_job tidy cleanup_merged_branches "daily 03:00" args='{"all_repos": true, "dry_run": false, "confirm": true}'
python main.py list_jobs
python main.py run_job_now weekly-report
python main.py remove_job tidy
python main.py scheduler                  # runs every job that is due
```

Jobs are stored in `jobs.json` (gitignored), and results go to `logs/scheduler.log`. A scheduled bulk or
housekeeping job only previews unless its arguments contain `"dry_run": false, "confirm": true`. A destructive
command can only be scheduled with `"confirm": true` in its arguments. The scheduler never starts a browser login.

**Run the scheduler every hour:**

- **Windows:** `python main.py install_windows_task` creates the Task Scheduler entry
  `GitHubAutomationScheduler`, which runs `python main.py scheduler` hourly. Remove it with
  `python main.py install_windows_task remove=true`. The task is created only when you run this command.
- **Linux/macOS:** the same command prints a cron line instead. Add it with `crontab -e`:
  `0 * * * * cd /path/to/GitHub-Automations && python main.py scheduler >> logs/scheduler.log 2>&1`

## Safety

- **Destructive commands** (`delete_repo`, `archive_repo`, `transfer_repo`, `delete_branch`, `unprotect_branch`,
  `delete_file`, `remove_collaborator`, `delete_label`, `merge_pr`, `delete_tag`, `delete_release`,
  `delete_repo_secret`, `bulk_archive`, `cleanup_merged_branches`) need a confirmation that names the exact target:
  typing `YES` in the prompt, the CLI and the agent. The server refuses them without `confirm=true`.
  The LLM can never confirm on its own.
- **Dry run:** `--dry-run` on the CLI and in the terminal prompt shows what a write would do. Bulk and
  housekeeping commands always preview first.
- **Action log:** every write is appended to `logs/actions.jsonl` (time, command, target, result). Secret values
  are never written, and long text is logged as its length only.
- **Secrets:** `.env`, `logs/`, `reports/` and `jobs.json` are gitignored. Secret values use masked fields and are
  encrypted before they leave your computer. Files that look like secrets are never sent to the LLM.
- **Branches:** the default branch and protected branches are never deleted, either directly or by the cleanup
  job.

## Project structure

```
.
├── main.py                   # Terminal prompt with no arguments, CLI with arguments
├── src/
│   ├── commands.py           # Command registry: prompt, CLIs and agent are generated from it
│   ├── here.py               # gitauto: git and GitHub work in the current folder
│   ├── chat.py, ui.py        # The terminal prompt (AI and typed commands) and its look
│   ├── run.py / cli.py       # key=value CLI / argparse CLI
│   ├── agent.py, entry.py    # Multi-step plain-English agent
│   ├── mcp_server.py         # MCPServer: repos, branches, files, collaborators, README
│   ├── issues.py             # Issues, comments, labels, milestones, AI issue drafts
│   ├── pulls.py              # Pull requests, reviews, AI descriptions and reviews
│   ├── releases.py           # Tags, releases, AI changelog, version suggestions
│   ├── actions.py            # Workflows, runs, logs, AI failure explanations, templates, secrets
│   ├── bulk.py               # Bulk operations, repository report, housekeeping
│   ├── scheduler.py          # jobs.json scheduler and Windows Task Scheduler helper
│   ├── account.py            # Login status
│   ├── action_log.py         # logs/actions.jsonl
│   ├── common.py             # Shared input-model building blocks
│   ├── github_client.py      # Async REST client: retries, rate limits, pagination, scopes
│   ├── github_auth.py        # GitHub CLI login and .env settings
│   ├── llm.py                # Claude, OpenAI, Groq and Gemini behind one function
│   ├── readme_generator.py, repo_scanner.py
│   └── templates/workflows/  # Workflow templates for add_workflow
├── tests/                    # pytest suite with an in-memory fake GitHub
├── TESTING.md                # Manual checklist against real GitHub
├── eval/                     # Evaluation: tasks, harness, results, report generator
├── scripts/build_exe.ps1     # PyInstaller build of the two .exe files
├── CHANGELOG.md, CONTRIBUTING.md
└── pyproject.toml, requirements.txt, .env.example
```

**Adding a command:** add a pydantic input model and an `async` method on a server mixin (or `MCPServer`), then
a `Command(...)` entry in `src/commands.py` with its `group`. For a destructive command set `destructive=True`,
add a `confirm` field to the model, check it in the method, and set `confirm=` to a message such as
`"Delete branch '{name}' of {owner}/{repo}"`. The command then appears in the terminal prompt, both CLIs, `help` and the agent.

## Testing

```bash
python -m pytest
```

The suite uses an in-memory fake GitHub (`tests/fake_github.py`) and stubbed LLM calls. It never touches the
network, your `.env`, or your real jobs, reports or logs.
GitHub Actions runs the suite on Python 3.10 and 3.12 for every push and pull request. Before relying on it with
real repositories, work through the [TESTING.md](TESTING.md) checklist with a throwaway repository.
