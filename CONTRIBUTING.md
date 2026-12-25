# Contributing

## Setup

```bash
git clone https://github.com/huzaifaakhtar7/GitHub-Automations.git
cd GitHub-Automations
python -m venv .venv
.venv\Scripts\activate          # Windows; macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
copy .env.example .env          # macOS/Linux: cp .env.example .env
```

You only need a real `.env` (with a Groq or Gemini key) and `gh auth login` to use the app, not to run the tests.

## Run the tests

```bash
python -m pytest
```

The tests use the in-memory fake GitHub in `tests/fake_github.py` and stub every LLM call. They never touch the
network, `.env`, or your local jobs, reports and logs. New GitHub endpoints need a matching handler in the fake.
CI runs the suite on Python 3.10 and 3.12, so avoid syntax newer than 3.10.

## Adding a command

1. Add a pydantic input model. Its field titles and descriptions become the prompt labels, CLI help and agent docs.
2. Add an `async` method on `MCPServer` or one of its mixins (`src/issues.py`, `src/pulls.py`, …). Every GitHub
   call goes through `self.client` (`GitHubClient`: retries, rate limits, pagination).
3. Register it in `COMMANDS` (`src/commands.py`) with its `group`. A destructive command sets `destructive=True`,
   has a `confirm` field that the method checks, and a `confirm=` message that names the exact target.
4. Add tests (including "refuses without confirm" for destructive commands).

## Commit style

[Conventional commits](https://www.conventionalcommits.org/): `feat: …`, `fix: …`, `docs: …`, `test: …`,
`refactor: …`, `chore: …`. Keep each commit focused, and make sure `python -m pytest` passes before pushing. Never
commit `.env`, tokens, logs, `jobs.json` or `reports/`; they are in `.gitignore`.
