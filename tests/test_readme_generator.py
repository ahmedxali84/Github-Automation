from unittest.mock import patch


from src.mcp_server import CreateRepoInput, MCPServer
from src.readme_generator import (
    GenerateReadmeInput,
    ReadmeGenerator,
    is_placeholder_readme,
    render_root_readme,
)


async def create(payload: CreateRepoInput):
    mcp = MCPServer(token="dummy")
    try:
        return await mcp.create_repo(payload)
    finally:
        await mcp.close()


async def generate(payload: GenerateReadmeInput):
    generator = ReadmeGenerator(token="dummy")
    try:
        return await generator.generate_and_push_readmes(payload)
    finally:
        await generator.close()


# ---------------------------------------------------------------------------
# create_repo writes our README (never GitHub's one-liner)
# ---------------------------------------------------------------------------
async def test_new_repo_gets_template_readme(github):
    result = await create(CreateRepoInput(name="demo", description="A demo project"))

    create_call = github.calls_to("POST", "/user/repos")[0]
    assert create_call[2]["auto_init"] is False
    readme = github.repos["demo"].files["README.md"]
    assert readme == render_root_readme("me", "demo", "A demo project")
    assert "A demo project" in readme and "git clone https://github.com/me/demo.git" in readme
    assert result.readme == "README.md" and result.readme_note is None and result.readme_error is None
    assert result.html_url == "https://github.com/me/demo"


async def test_new_repo_ai_readme(github):
    seen = []

    def fake_chat(system, user, max_tokens=2048, temperature=0.3):
        seen.append(user)
        return "# Demo\n\nAI written"

    with patch("src.llm.chat", fake_chat):
        result = await create(CreateRepoInput(name="demo", description="d", readme_prompt="Mention Docker"))

    assert github.repos["demo"].files["README.md"] == "# Demo\n\nAI written\n"
    assert "Mention Docker" in seen[0] and "https://github.com/me/demo.git" in seen[0]
    assert result.readme_note is None


async def test_new_repo_ai_failure_falls_back_to_template(github):
    def broken_chat(*args, **kwargs):
        raise RuntimeError("GROQ_API_KEY not set")

    with patch("src.llm.chat", broken_chat):
        result = await create(CreateRepoInput(name="demo", readme_prompt="anything"))

    assert github.repos["demo"].files["README.md"] == render_root_readme("me", "demo", "")
    assert "GROQ_API_KEY not set" in result.readme_note and "template" in result.readme_note
    assert result.readme_error is None


async def test_new_repo_readme_retries_while_repo_not_ready(github):
    github.put_failures = [404, 409, 404]
    result = await create(CreateRepoInput(name="demo"))

    assert len(github.calls_to("PUT", "/contents/README.md")) == 4
    assert "README.md" in github.repos["demo"].files
    assert result.readme_error is None


async def test_new_repo_readme_failure_is_reported_not_raised(github):
    github.put_failures = [404] * 5
    result = await create(CreateRepoInput(name="demo"))

    assert "demo" in github.repos  # the repo itself was created
    assert result.readme is None and "404" in result.readme_error


async def test_new_repo_without_readme(github):
    result = await create(CreateRepoInput(name="bare", auto_init=False))
    assert github.repos["bare"].files == {}
    assert not github.calls_to("PUT") and result.readme is None


# ---------------------------------------------------------------------------
# generate_readmes
# ---------------------------------------------------------------------------
async def test_empty_repo_gets_readme_via_contents_api(github):
    github.add_repo("empty", description="Nothing yet")
    result = await generate(GenerateReadmeInput(owner="me", repo="empty", create_pr=True))

    assert result.created_files == ["README.md"]
    assert github.repos["empty"].files["README.md"] == render_root_readme("me", "empty", "Nothing yet")
    assert not github.calls_to("POST", "/git/")  # no Git Data API on an empty repo
    assert result.pr_url is None and "empty" in result.note


async def test_placeholder_readme_is_replaced(github):
    github.add_repo("proj", {"README.md": "# proj\nShort description\n", "src/app.py": "print(1)"})
    result = await generate(GenerateReadmeInput(owner="me", repo="proj"))

    assert result.created_files == ["README.md", "src/README.md"]
    readme = github.repos["proj"].files["README.md"]
    assert "- `src/`" in readme and "git clone" in readme
    # The branch is fast-forwarded, never force-pushed
    assert github.calls_to("PATCH", "/git/refs/heads/main")[0][2]["force"] is False


async def test_real_readme_is_kept(github):
    real = "# proj\n\nReal docs.\n\n## Usage\n\nRun it.\n"
    github.add_repo("proj", {"README.md": real, "main.py": "print(1)"})
    result = await generate(GenerateReadmeInput(owner="me", repo="proj"))

    assert result.created_files == [] and result.skipped_files == ["README.md"]
    assert github.repos["proj"].files["README.md"] == real


async def test_root_readme_written_when_code_only_in_subfolders(github):
    github.add_repo("proj", {"pkg/a.py": "x = 1", "LICENSE": "MIT"})
    result = await generate(GenerateReadmeInput(owner="me", repo="proj"))
    assert set(result.created_files) == {"README.md", "pkg/README.md"}


async def test_readme_paths_use_forward_slashes(github):
    github.add_repo("proj", {"README.md": "# proj\n\nReal\n\nDocs", "src/utils/a.py": "x = 1"})
    result = await generate(GenerateReadmeInput(owner="me", repo="proj", branch="main"))
    assert result.created_files == ["src/utils/README.md"]


async def test_create_pr(github):
    github.add_repo("proj", {"main.py": "print(1)"})
    result = await generate(GenerateReadmeInput(owner="me", repo="proj", create_pr=True))

    assert result.pr_url == "https://github.com/me/proj/pull/1"
    assert github.repos["proj"].branches[0].startswith("refs/heads/auto-readme-")
    assert "README.md" not in github.repos["proj"].files  # only on the PR branch


async def test_ai_mode_enhances_prompt_and_writes_readmes(github):
    github.add_repo("proj", {
        "package.json": '{"scripts": {"dev": "next dev"}}',
        ".env": "API_KEY=supersecret",
        "app/page.js": "export default function Page() {}",
        "node_modules/x/index.js": "noise",
    })
    calls = []

    def fake_chat(system, user, max_tokens=2048, temperature=0.3):
        calls.append(user)
        return "# Generated" if len(calls) > 1 else "ENHANCED BRIEF"

    generator = ReadmeGenerator(token="dummy")
    try:
        with patch("src.llm.chat", fake_chat):
            payload = GenerateReadmeInput(owner="me", repo="proj", branch="main", user_prompt="add setup steps")
            payload.user_prompt = await generator.enhance_prompt(payload)
            result = await generator.generate_and_push_readmes(payload)
    finally:
        await generator.close()

    assert payload.user_prompt == "ENHANCED BRIEF"
    # Root README is written even though root has no code; app/ gets its own README
    assert set(result.created_files) == {"README.md", "app/README.md"}
    # The model saw the run scripts, the brief and the folder code ...
    assert "next dev" in calls[0] and "add setup steps" in calls[0]
    assert all("ENHANCED BRIEF" in c for c in calls[1:])
    assert any("export default function Page" in c for c in calls[1:])
    # ... but never the .env secret
    assert not any("supersecret" in c for c in calls)
    assert github.repos["proj"].files["README.md"] == "# Generated\n"


def test_is_placeholder_readme():
    assert is_placeholder_readme("# demo\n", "demo")
    assert is_placeholder_readme("# Demo\n\nA description\n", "demo")
    assert is_placeholder_readme("", "demo")
    assert not is_placeholder_readme("# demo\n\nIntro\n\n## Usage\n", "demo")
    assert not is_placeholder_readme("# Something else\n", "demo")


def test_strip_code_fence():
    from src.llm import strip_code_fence
    assert strip_code_fence("```markdown\n# Title\nBody\n```") == "# Title\nBody"
    assert strip_code_fence("# Plain") == "# Plain"
