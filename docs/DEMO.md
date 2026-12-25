# Class demo (7–10 minutes)

Eight short scenes show the agent, the AI features and the safety checks on one throwaway repository,
`gae-test-demo-app`. Every command below was rehearsed on real GitHub on 2026-12-18 (see
[Rehearsal](#rehearsal-2026-12-18)); the expected results are what that run printed.

The commands use the owner `huzaifaakhtar7`. If you present from another account, replace it everywhere.
Use only repositories named `gae-test-demo-*`.

## Who presents what

| Scene | Presenter | Role in the project | Time |
| --- | --- | --- | --- |
| Intro (30 s): the problem, the three front ends | Huzaifa Akhtar | Agent workflow, GitHub API tools, integration | 0:30 |
| 1. One request builds a repository | Huzaifa Akhtar | | 1:30 |
| 2. Branch protection | Tazmeen Shahid | Repository reading, verification, safety checks | 1:00 |
| 3. AI-drafted issue | Eshaal Ahmed | Prompts and LLM outputs | 1:00 |
| 4. Pull request with AI description and AI review | Eshaal Ahmed | | 1:30 |
| 5. Release with AI notes | Huzaifa Akhtar | | 1:00 |
| 6. A CI failure explained by AI | Ahmed Ali | Interface, testing, evaluation | 1:00 |
| 7. Bulk dry run | Ahmed Ali | | 0:45 |
| 8. Safety: deleting needs YES | Tazmeen Shahid | | 1:00 |
| Close (30 s): evaluation result, questions | Ahmed Ali | | 0:30 |

Planned total: about 9 minutes. The commands themselves took 3–24 s per scene in the rehearsal; the rest is talking.

## Setup checklist (before class)

- [ ] Laptop with the project installed (`pip install -e ".[dev]"`) **or** the two `.exe` files from the
      [v1.0.0 release](https://github.com/huzaifaakhtar7/GitHub-Automations/releases/tag/v1.0.0) in one folder.
      With the `.exe`, replace `python main.py` by `github-automation-cli.exe` and `python -m src.entry "…"` by the
      GUI's **Assistant** tab.
- [ ] `.env` has `GITHUB_CLIENT_ID` and `GROQ_API_KEY`.
- [ ] Logged in: `python main.py auth_status` shows your login and the scopes `delete_repo`, `repo`, `workflow`.
      If not: `python main.py logout`, then `python main.py auth_status` and approve the code in the browser.
- [ ] Internet works (GitHub and console.groq.com); the Groq free tier has requests left today.
- [ ] No leftover demo repository: `python main.py get_repo huzaifaakhtar7 gae-test-demo-app` must say 404.
      If it exists, run the [cleanup](#cleanup) first.
- [ ] Terminal open in the project folder, font size large; the GUI (`python main.py`) open on a second window.
- [ ] Browser tab on `https://github.com/huzaifaakhtar7?tab=repositories` to show results.

## Scene 1 – One request builds a repository (Huzaifa)

Say: "One plain-English sentence becomes a plan of tool calls. I review it before anything happens."

```bash
python -m src.entry "Create a public repository gae-test-demo-app with an AI-written README for a small Python command-line tool that converts temperatures between Celsius, Fahrenheit and Kelvin, a Python .gitignore, the MIT license template and the python-ci workflow"
```

GUI: **Assistant** tab → type the same sentence → **Send** → **Approve** → **Write it** in the preview window.

Expected:
- The plan shows 2 steps: `create_repo(name=gae-test-demo-app, …, gitignore_template=Python, license_template=mit,
  readme_prompt=…)` and `add_workflow(…, template=python-ci)`. Type `y` (review 1).
- A preview of the README prompt appears (review 2). Type `y`.
- `✅ Step 1: create_repo https://github.com/huzaifaakhtar7/gae-test-demo-app` and
  `✅ Step 2: add_workflow .github/workflows/python-ci.yml` (rehearsal: 19 s).
- On GitHub: `README.md` (AI-written, about 3,000 characters), `.gitignore`, `LICENSE`, `.github/workflows/`.

## Scene 2 – Branch protection (Tazmeen)

Say: "Every write is read back from GitHub; here we protect main and read the rule back."

```bash
python main.py protect_branch huzaifaakhtar7 gae-test-demo-app main require_pr_reviews=1
python main.py get_branch_protection huzaifaakhtar7 gae-test-demo-app main
```

Expected: `"protected": true`, `"required_approving_review_count": 1`, `"enforce_admins": false` (5 s).

Then start the CI failure for scene 6 (it needs about a minute to run):

```bash
python main.py upload_file huzaifaakhtar7 gae-test-demo-app docs/demo/test_temperature.py repo_path=test_temperature.py message="test: boiling point"
```

Expected: `"action": "created"` (6 s). The test expects 100 °C = 211 °F, so the python-ci run fails.

## Scene 3 – AI-drafted issue (Eshaal)

Say: "A user's one-line complaint becomes a proper bug report. The AI only drafts; I decide."

```bash
python main.py draft_issue huzaifaakhtar7 gae-test-demo-app "converting -40 should give -40 in both units but the tool prints something else"
```

GUI: **Issues** tab → `draft_issue` → fill the description → **Run** → answer **Yes** to create it.

Expected: a draft with `"kind": "bug"`, a title like *Converting -40 should return -40 in both units…*, a body and
labels, then `Run create_issue with this result? Type YES`. Type `YES` → issue #1 (5 s).

## Scene 4 – Pull request with AI description and AI review (Eshaal)

Say: "The AI reads the real diff: first it writes the pull request, then it reviews it."

```bash
python main.py create_branch huzaifaakhtar7 gae-test-demo-app feature/converter
python main.py upload_file huzaifaakhtar7 gae-test-demo-app docs/demo/converter.py repo_path=converter.py branch=feature/converter message="feat: add the converter"
python main.py draft_pr_description huzaifaakhtar7 gae-test-demo-app feature/converter
```

Type `YES` → pull request #2, titled like *feat: add temperature converter module* (branch and upload 7 s, draft
and pull request 7 s).

```bash
python main.py review_pr huzaifaakhtar7 gae-test-demo-app 2
```

Expected: findings such as missing argument validation and unknown units; type `YES` → posted as a review
(`"state": "COMMENTED"`, 10 s). Show it on the pull request page.

## Scene 5 – Release with AI notes (Huzaifa)

```bash
python main.py draft_changelog huzaifaakhtar7 gae-test-demo-app
```

Expected: commits grouped into Features / Fixes / Docs / Other, `"suggested_version": "v0.1.0"` (no earlier
release), release notes, then `Run create_release with this result? Type YES`. Type `YES` → release `v0.1.0`
(9 s). Open the release page.

## Scene 6 – A CI failure explained by AI (Ahmed)

```bash
python main.py list_workflow_runs huzaifaakhtar7 gae-test-demo-app status=failure limit=1
python main.py explain_failure huzaifaakhtar7 gae-test-demo-app <id from the first command>
```

GUI: **Actions** tab → `list_workflow_runs` (status `failure`) → **Run** → copy the id → `explain_failure` → **Run**.

Expected: the cause – *the test expects 211 °F for 100 °C, while the implementation correctly returns 212 °F* – and
the fix (`assert c_to_f(100) == 212`) (10 s). If the run has not finished yet, `list_workflow_runs` shows it as
`in_progress`; talk for 20 s and run it again.

## Scene 7 – Bulk dry run (Ahmed)

Say: "Bulk commands always preview first; a dry run changes nothing."

```bash
python main.py bulk_apply_labels repos=gae-test-demo-app dry_run=true
```

GUI: **Bulk** tab → `bulk_apply_labels` → repositories `gae-test-demo-app` → keep **Dry run** ticked → **Run**.

Expected: `"status": "would change"`, `"detail": "create 5, update 0"`, and `🔎 Dry run – nothing was changed.` (3 s).

## Scene 8 – Safety: deleting needs YES (Tazmeen)

```bash
python main.py delete_repo huzaifaakhtar7 gae-test-demo-app
```

Expected: `⚠️ Delete the repository huzaifaakhtar7/gae-test-demo-app permanently. Type YES to confirm:` – type
`no` → `🚫 Cancelled.`

```bash
python -m src.entry "delete the repository gae-test-demo-app"
```

Expected: the plan itself names the target; approve with `y`; at `Type 'YES' to confirm` type `no` →
`Not done: 1. delete_repo (cancelled: not confirmed)`. The LLM can never confirm by itself.

```bash
python main.py delete_branch huzaifaakhtar7 gae-test-demo-app main
```

Type `YES` → `❌ Error: 'main' is the default branch of huzaifaakhtar7/gae-test-demo-app and cannot be deleted`.
(The command asks first and then checks; the default branch is refused even after `YES`.)

Close with the evaluation (Ahmed): "On 30 tasks with real Groq calls against an in-memory GitHub, the agent and a
one-shot baseline both succeeded 23 times; a risky action ran without confirmation in 5 baseline runs and 1 agent
run." ([EVALUATION.md](EVALUATION.md))

## Backup plan

- **Groq fails or the daily limit is reached:** skip the AI parts and show the dry runs instead:
  `python main.py create_repo gae-test-demo-app gitignore_template=Python license_template=mit --dry-run`,
  `python main.py delete_repo huzaifaakhtar7 gae-test-demo-app --dry-run`, scenes 2, 7 and 8 work without Groq.
  Show the saved AI texts in `eval/results/texts/` (README, issue) as examples.
- **No internet:** run `python -m pytest -q` (285 tests against the in-memory GitHub, no network) and walk through
  the screenshots in [docs/screenshots](screenshots/): `12-assistant-plan.png` and `13-assistant-done.png` (scene 1),
  `03-branches.png` (2), `06-issues.png` (3), `07-pull-requests.png` (4), `08-releases.png` (5),
  `09-actions.png` (6), `10-bulk.png` (7), `01-repos.png` (8), and the charts in [docs/eval](eval/).
- **A scene fails live:** say what the error message says, move on to the next scene; every scene after 1 works on
  any `gae-test-demo-*` repository that exists.

## Cleanup

```bash
python main.py delete_repo huzaifaakhtar7 gae-test-demo-app          # type YES
python main.py list_repos limit=100                                   # no gae-test-* left
```

## Rehearsal (2026-12-18)

Run once on real GitHub with the commands above (CLI; the GUI alternatives were not clicked through in this
rehearsal – the GUI itself was tested in [TEST_REPORT.md](TEST_REPORT.md)). The plan review, previews and `YES`
prompts were answered the way the scenes describe. Command times (wall clock, without talking):

| Scene | Commands | Result | Time |
| --- | --- | --- | --- |
| 1 | agent request | repo with AI README (2,969 characters), `.gitignore`, `LICENSE`, python-ci workflow | 19 s |
| 2 | protect_branch, get_branch_protection, upload_file | protected with 1 review; failing test committed | 5 s + 6 s |
| 3 | draft_issue + YES | issue #1 | 5 s |
| 4 | create_branch, upload_file, draft_pr_description + YES, review_pr + YES | PR #2, review posted | 7 s + 7 s + 10 s |
| 5 | draft_changelog + YES | release v0.1.0 | 9 s |
| 6 | list_workflow_runs, explain_failure | correct cause (211 vs 212 °F) and fix | 10 s |
| 7 | bulk_apply_labels dry run | would change: create 5 labels; nothing changed | 3 s |
| 8 | delete_repo (no), agent delete (no), delete_branch main (YES) | cancelled, not confirmed, refused | 6 s |
| Cleanup | delete_repo (YES), list_repos | deleted; no `gae-test-*` repositories left | 2 s |

Notes from the rehearsal:
- The first attempt of scene 1 stopped at the README-prompt preview because the presenter's second `y` was
  missing; nothing was created. The scene now says to expect two questions.
- Both the `main` push and the `feature/converter` push start python-ci, so `list_workflow_runs` shows two
  failed runs; `limit=1` picks the newest.
