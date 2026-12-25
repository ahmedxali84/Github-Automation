# Real-GitHub test report

> Written for version 1.0.0. The desktop GUI and the device-flow login it mentions have been removed since.

Date: 2026-12-15. Account: the project owner's GitHub account (logged in with the OAuth device flow,
scopes `repo`, `delete_repo`, `workflow`). LLM: Groq `openai/gpt-oss-120b` on the free tier.

Every [TESTING.md](../TESTING.md) section was run against the real GitHub API with throwaway repositories
(`gae-test-1` … `gae-test-5`). Commands went through the normal CLI (`python main.py …` with `key=value`
arguments and the same confirmations a user sees). A test harness typed `YES` only when the target was a
`gae-test-*` repository. A second safety layer refused any write request (POST/PUT/PATCH/DELETE) to a repository
not named `gae-test-*` before it left the computer. Every bulk command used an explicit `repos=gae-test-…`
list. All test repositories were deleted at the end and `list_repos` confirmed none remained.

## Summary

| | |
| --- | --- |
| CLI calls against real GitHub | 164 (152 checklist and extra checks + 12 in the last coverage run) |
| Commands exercised on real GitHub | 102 of 108 |
| Plain-English agent requests | 6 (4 multi-step plans), all completed |
| GUI | every tab opened and one read command run per tab; the Assistant ran a 2-step plan |
| Bugs found and fixed | 7 (each with a regression test against the fake GitHub, then re-checked on real GitHub) |
| Automated tests after the fixes | 257 passed |

## Results by TESTING.md section

| Section | Result | Notes |
| --- | --- | --- |
| 0. Setup | Pass (partly) | `pytest` passes, `auth_status` shows login, scopes and rate limit, `help` works. **logout → device login was not run** – it deletes the saved token and needs a person to approve the code in the browser. |
| 1. Repos, README, branches, files | Pass | Repos created with `.gitignore` + MIT license and with an AI README (private); `--dry-run` changes nothing; description and topics updated; file written and read back; folder README generated; branch created and protected; deleting the default branch refused; `no` cancels, `YES` deletes. |
| 2. Issues and pull requests | Pass | Label preset created 5 + updated 4, second run 9 unchanged; milestone, issue with label and milestone, comment, lock/unlock, close/reopen; AI issue draft created after `YES`; AI PR description; issue list excludes the PR; `get_pr` files and review status; AI review posted as a review; a real merge conflict was refused with a clear message; squash merge deleted the branch. |
| 3. Releases and Actions | Pass after fixes 2 and 7 | Release with generated notes, latest release, asset upload; AI changelog grouped the `fix:` commit and suggested `v0.1.1`; failing CI run found; failing step's log tail contains `assert 1 == 2`; the AI explanation named the failing assertion; re-run of failed jobs and cancel; `trigger_workflow`; dummy secret set, listed by name only, deleted, and the value appears in no log; release and tag deleted. |
| 4. Bulk and jobs | Pass | Bulk labels (preview, `YES`, only the repository that needed it changed), bulk file dry run asks nothing, bulk settings, repo report (CSV + Markdown), merged-branch cleanup (deleted only the merged branch, never `main`), stale issues preview, weekly summary, scheduler (both due jobs ran; second pass "nothing due"), Windows task created, checked with `schtasks /Query`, removed. |
| 5. Agent and GUI | Pass after fixes 3–6 | See below. |
| 6. Clean up | Pass | All `gae-test-*` repositories deleted; `list_repos` shows the original 32 repositories and none named `gae-test-*`; `jobs.json` empty; no scheduled task left. |

### Agent requests (real Groq + real GitHub, one session)

| Request | Plan | Result |
| --- | --- | --- |
| create repo gae-test-3 with a Python gitignore, MIT license, python CI and an issue for the login page | create_repo → add_workflow → create_issue | 3/3 done, 20.5 s |
| now add a dev branch to it | create_branch (resolved "it" from session memory) | done, 5.5 s |
| delete the dev branch | delete_branch, shown as *Delete branch 'dev' of …/gae-test-3*, asked `YES` | done, 8.8 s |
| add a branch called x | create_branch on gae-test-3 (from memory) | done |
| In gae-test-1 apply the standard labels, create a milestone v2.0 and open an issue 'Write docs' labelled docs in that milestone | bulk_apply_labels (preview: unchanged) → create_milestone → create_issue with `milestone={{step2.number}}` | 3/3 done, 19.7 s |
| add a branch called y (new session) | asked "Which repository should I add the branch "y" to?" instead of guessing | done after the answer |

### GUI

The GUI was started with the real login. Every tab was opened and one read command was run per tab against
`gae-test-*` repositories: get_repo, generate_readmes (dry run), list_branches, list_files, list_collaborators,
list_issues, list_prs, list_releases, list_workflow_runs, repo_report, weekly_summary. The Assistant tab planned
and ran a 2-step read-only request. The Groq key field is
masked, and only test-repository data is visible.

## Bugs found and fixed

| # | Bug | Cause | Fix (commit) | Regression test |
| --- | --- | --- | --- | --- |
| 1 | Any command crashed with `UnicodeEncodeError` when its output was redirected (pipe, log file, scheduled task) | On Windows a redirected stream uses cp1252, which cannot encode the ✅/❌/❓ the app prints | Every entry point writes UTF-8 (`src/console.py`) – `4635bc8` | `test_redirected_output_does_not_crash_on_emoji` |
| 2 | `python-ci` (and `node-ci`) workflows failed before running any test in repositories without `requirements.txt`/`pyproject.toml`/`package-lock.json`; Python 3.9 jobs failed too | `cache: pip`/`cache: npm` require those files; Python 3.9 is no longer on `ubuntu-latest` | Caching dropped, matrix 3.10–3.13, "no tests collected" counts as success, `npm install` without a lock file – `580970c` | `test_templates_work_in_repos_without_lock_files`, `test_python_ci_treats_no_tests_as_success` |
| 3 | Every plain-English request failed with HTTP 413 from Groq, as a raw traceback | The system prompt (all 108 commands with full field docs) was ~11,000 tokens, above the free tier's 8,000 tokens per minute | Compact tool list (~3,300 tokens), planning `max_tokens` 2000, LLM errors reported as a message – `b0cb864` | `test_agent_prompt_fits_groq_free_tier`, `test_agent_reports_llm_errors_instead_of_crashing` |
| 4 | In the GUI, a dry run of `create_repo` or `generate_readmes` failed silently | Their result dialogs expected the real result object and raised `AttributeError` inside the event loop | Dry-run results skip result dialogs and follow-ups – `cd8a1dc` | `test_dry_run_result_has_no_result_dialog` |
| 5 | GUI blurry on scaled Windows displays (and screenshots cropped) | The process was not DPI-aware | `enable_dpi_awareness()` at GUI start – `cd8a1dc` | `test_dpi_awareness_is_safe_everywhere` |
| 6 | GUI tables cut off titles, logins and URLs | Columns were sized by header length only | Columns measured with the real font over header and values – `797c287` | `test_table_columns_fit_their_values` |
| 7 | Log tails and AI prompts contained a byte-order mark and terminal colour codes | GitHub job logs start with a BOM and contain ANSI codes | Both stripped before the tail is built – `b12b9ed` | `test_log_tails_drop_bom_and_colour_codes` |

Improvement made during testing: the `python-ci`, `node-ci` and `lint` templates now also have an
`on: workflow_dispatch` trigger, so `trigger_workflow` can start them without editing (`4f016f2`).

## Not tested on real GitHub, and why

| Command or flow | Why |
| --- | --- |
| `add_collaborator`, `remove_collaborator`, `cancel_invitation`, `request_reviewers` | They invite or notify real people. Covered by the fake-GitHub tests. `list_collaborators` and `list_invitations` were run. |
| `transfer_repo` | Never allowed in testing (would give a repository away). Covered by the fake-GitHub tests. |
| `fork_repo` | Forking needs another owner's repository and creates a copy that is not named `gae-test-*`. Covered by the fake-GitHub tests. |
| `logout` + device-flow login | Needs a person to enter the code in the browser; logging out would stop the unattended run. `logout` is covered by the fake-GitHub tests. |
| `close_stale_issues` applying changes | Needs issues inactive for at least a day. Fresh test issues are never stale, so only the preview ("no stale issues") ran. The label → close logic is covered by the fake-GitHub tests. |
| Rate-limit waiting | 5,000 requests per hour were never exhausted. Covered by the client tests. |
