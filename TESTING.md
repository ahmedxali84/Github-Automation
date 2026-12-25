# Manual test checklist (real GitHub)

The automated tests (`python -m pytest`) use a fake GitHub. This checklist exercises every group against the real
API with **throwaway repositories**, so nothing you care about is touched. It takes about 30–45 minutes.

Conventions below: `ME` is your GitHub username; the throwaway repositories are `gae-test-1` and `gae-test-2`.
Tick each box as you go. Every write also appears in `logs/actions.jsonl` (`python main.py list_actions`).

## 0. Setup

- [ ] `pip install -e ".[dev]"` and `python -m pytest`: everything passes.
- [ ] `.env` has `GITHUB_CLIENT_ID` (OAuth App with Device Flow) and `GROQ_API_KEY`.
- [ ] `python main.py logout`, then `python main.py auth_status`: the device login starts and the browser opens.
      Approve it. The output shows your login, scopes `delete_repo, repo, workflow` and a rate limit.
- [ ] `python main.py help` lists all groups. `python main.py help merge_pr` explains one command.

## 1. Repos, README, branches, files, collaborators

- [ ] `python main.py create_repo gae-test-1 description="Throwaway test" gitignore_template=Python license_template=mit`
      creates the repo with README.md, .gitignore and LICENSE (check on github.com).
- [ ] `python main.py create_repo gae-test-2 private=true readme_prompt="A tiny CLI that greets people"`
      gives a private repo with an AI-written README.
- [ ] `python main.py create_repo gae-test-1 --dry-run` prints what would happen and creates nothing.
- [ ] `python main.py update_repo ME gae-test-1 description="Updated"` and `set_topics ME gae-test-1 topics=test,demo`.
- [ ] `python main.py write_file ME gae-test-1 src/app.py content="print('hi')"`, then `read_file ME gae-test-1 src/app.py`.
- [ ] `python main.py generate_readmes ME gae-test-1 overwrite=true`: a folder README for `src/`.
- [ ] `python main.py create_branch ME gae-test-1 dev`, then `protect_branch ME gae-test-1 main require_pr_reviews=0`.
- [ ] `python main.py delete_branch ME gae-test-1 main` is refused (default branch).
- [ ] `python main.py delete_branch ME gae-test-1 dev`: type `no`, nothing happens. Run again and type `YES`.

## 2. Issues and pull requests

- [ ] `python main.py apply_label_set ME gae-test-1` creates 9 labels. Run it again: all `unchanged`.
- [ ] `python main.py create_milestone ME gae-test-1 v1.0 due_on=2030-01-31`
- [ ] `python main.py create_issue ME gae-test-1 "Test issue" labels=bug milestone=v1.0`, then `comment_issue`,
      `lock_issue ... reason=resolved`, `unlock_issue`, `close_issue`, `reopen_issue` on its number.
- [ ] `python main.py draft_issue ME gae-test-1 "clicking save twice creates two records"` prints a bug-style draft.
      Type `YES` and the issue is created with the suggested labels.
- [ ] `python main.py create_branch ME gae-test-1 feature`, then `write_file ME gae-test-1 src/feature.py content="x = 1" branch=feature`.
- [ ] `python main.py draft_pr_description ME gae-test-1 feature` writes a title and description. Type `YES` to open the PR.
- [ ] `python main.py list_issues ME gae-test-1 state=all` shows issues only (not the PR).
- [ ] `python main.py get_pr ME gae-test-1 <pr>` lists the changed files and the review status.
- [ ] `python main.py review_pr ME gae-test-1 <pr>` prints findings. Type `YES` to post them as a review.
- [ ] Make a conflict: edit `README.md` on `main` and on `feature` (two `write_file` calls with different
      content), then `merge_pr ME gae-test-1 <pr>` and type `YES`. It is refused with a "merge conflicts" message.
- [ ] Resolve by overwriting `README.md` on `feature` with `main`'s content (`read_file` + `write_file ... branch=feature`),
      then `merge_pr ME gae-test-1 <pr> method=squash delete_branch_after=true`. Merged, and the branch is deleted.

## 3. Releases and Actions

- [ ] `python main.py create_release ME gae-test-1 v0.1.0 generate_notes=true`, then `get_latest_release ME gae-test-1`.
- [ ] `python main.py upload_release_asset ME gae-test-1 v0.1.0 ./README.md`: the asset appears on the release page.
- [ ] Make a commit (`write_file ... content="fix" message="fix: small fix"`), then `draft_changelog ME gae-test-1`
      groups it under Fixes and suggests `v0.1.1`. Type `no`.
- [ ] `python main.py add_workflow ME gae-test-1 python-ci` writes `.github/workflows/python-ci.yml`. (If it says
      the `workflow` scope is missing: `logout`, then log in again.)
- [ ] Add a failing test: `write_file ME gae-test-1 test_fail.py content="def test_x(): assert 1 == 2"`.
- [ ] After a minute: `list_workflow_runs ME gae-test-1 status=failure` shows the run. `get_run ME gae-test-1 <id>`
      shows its jobs and steps.
- [ ] `get_run_logs ME gae-test-1 <id>` shows the failing step's log tail with the `assert 1 == 2` line.
- [ ] `explain_failure ME gae-test-1 <id>` explains the failing assertion and suggests a fix.
- [ ] `rerun_failed_jobs ME gae-test-1 <id>` starts a new attempt. `cancel_run` on a running run cancels it.
- [ ] `python main.py add_workflow ME gae-test-1 lint`, then edit it to add `workflow_dispatch:` under `on:`
      (`write_file`) and run `trigger_workflow ME gae-test-1 lint.yml`.
- [ ] `set_repo_secret ME gae-test-1 TEST_SECRET value=abc123`, then `list_repo_secrets` shows the name only.
      `grep abc123 logs/*` finds nothing. Then `delete_repo_secret ME gae-test-1 TEST_SECRET` and type `YES`.
- [ ] `python main.py delete_release ME gae-test-1 v0.1.0 delete_tag=true` and type `YES`.

## 4. Bulk and jobs

- [ ] `python main.py bulk_apply_labels match_name="gae-test-*"`: the preview lists both repositories. Type `YES`:
      `gae-test-2` gets the labels, and `gae-test-1` reports `unchanged`.
- [ ] `python main.py bulk_add_file match_name="gae-test-*" file=code_of_conduct dry_run=true` shows the preview only.
- [ ] `python main.py bulk_update_settings match_name="gae-test-*" has_wiki=false`, then type `YES`.
- [ ] `python main.py repo_report match_name="gae-test-*"` writes `reports/repo-report-<date>.csv` and `.md`.
- [ ] `python main.py cleanup_merged_branches repos=gae-test-1` previews and never lists `main`.
- [ ] `python main.py close_stale_issues repos=gae-test-1 days=1 grace_days=0` (on a day-old issue) previews
      `label #…`.
- [ ] `python main.py weekly_summary match_name="gae-test-*"` writes `reports/weekly-summary-<date>.md`.
- [ ] `python main.py schedule_job test-summary weekly_summary "every 1 hours" args='{"repos": ["gae-test-1"]}'`,
      then `python main.py scheduler` runs it. Running it again right away reports `nothing due`. Check
      `logs/scheduler.log`.
- [ ] Windows: `python main.py install_windows_task` and check Task Scheduler for `GitHubAutomationScheduler`.
      Then `install_windows_task remove=true`, and `remove_job test-summary`.

## 5. Agent and GUI

- [ ] `python -m src.entry` (interactive): "create repo gae-test-3 with a Python gitignore, MIT license, python CI
      and an issue for the login page". The plan shows 3–4 steps. Approve, and each step reports ✅.
- [ ] In the same session: "now add a dev branch to it". The plan targets `gae-test-3` without asking.
- [ ] "delete the dev branch": the plan names *Delete branch 'dev' of ME/gae-test-3* and asks for `YES`.
- [ ] "add a branch called x": the agent asks which repository instead of guessing.
- [ ] `python main.py` (GUI): status bar shows user, scopes, model and rate limit. The owner is prefilled, and
      the repo dropdown lists your repositories.
- [ ] Each tab opens and its first command's form appears. `list_repos` shows a table, and double-clicking a row
      opens GitHub.
- [ ] Ticking Dry run for `write_file` gives a "Dry run – nothing was changed" result.
- [ ] Bulk tab: `bulk_apply_labels` with name pattern `gae-test-*` previews. With Dry run unticked, an Apply dialog
      lists the repositories. Cancel stops between repositories.
- [ ] Settings: change the theme and the default visibility. The 🌙/☀ button switches themes.
- [ ] Assistant tab: send a request. The plan appears with Approve / Edit / Cancel, previews open in a window, and
      progress updates per step.

## 6. Clean up (delete the test repositories)

Each delete asks you to type `YES` (it names the exact repository):

```bash
python main.py delete_repo ME gae-test-1
python main.py delete_repo ME gae-test-2
python main.py delete_repo ME gae-test-3
python main.py list_repos limit=100        # check that no gae-test-* repository is left
python main.py remove_job test-summary     # if it still exists
```

Also delete the local files from the test: `reports/repo-report-*`, `reports/weekly-summary-*`, and optionally
`logs/actions.jsonl`. All of these are gitignored.
