import asyncio
import base64
import fnmatch
import posixpath
import time
from typing import List, Dict, Any, Optional, Sequence, Tuple
from pydantic import BaseModel, Field

from .github_client import GitHubAPIError, GitHubClient
from .repo_scanner import RepoScanner, FolderInfo, CODE_EXTENSIONS

# A repo created a moment ago can answer 404/409 until GitHub has set it up.
PUT_RETRIES = 5
PUT_RETRY_DELAY = 1.0  # seconds, multiplied by the attempt number


# Simple template helpers
def render_root_readme(owner: str, repo: str, description: Optional[str] = None, folders: Sequence[str] = ()) -> str:
    """Template root README: title, description, code folders and clone steps."""
    lines = [f"# {repo}", ""]
    if description and description.strip():
        lines += [description.strip(), ""]
    if folders:
        lines += ["## Project structure", ""]
        lines += [f"- `{folder}/`" for folder in folders]
        lines.append("")
    lines += [
        "## Getting started",
        "",
        "```bash",
        f"git clone https://github.com/{owner}/{repo}.git",
        f"cd {repo}",
        "```",
        "",
    ]
    return "\n".join(lines)

def render_folder_readme(folder: FolderInfo) -> str:
    title = f"# {posixpath.basename(folder.path)} Module" if folder.path != "/" else "# Repository Root"
    description = "\nThis folder contains the following source files:\n" + "\n".join(f"- `{f}`" for f in folder.code_files)
    return f"{title}\n\n{description}\n"

def is_placeholder_readme(content: str, title: str) -> bool:
    """True for GitHub's auto_init README: just "# <title>" plus at most the description line."""
    lines = [line.strip() for line in content.strip().splitlines() if line.strip()]
    if not lines:
        return True
    return lines[0].lower() == f"# {title}".lower() and len(lines) <= 2

# ---------------------------------------------------------------------------
# AI mode – which repo files the model gets to read
# ---------------------------------------------------------------------------
# Files that explain how a project is installed, configured and run.
KEY_FILES = {
    "readme.md", "package.json", "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "pipfile",
    "dockerfile", "docker-compose.yml", "docker-compose.yaml", "makefile", "procfile", "manage.py",
    "main.py", "app.py", "index.js", "server.js", "main.go", "go.mod", "cargo.toml", "pom.xml",
    "build.gradle", "composer.json", "pubspec.yaml", ".env.example", ".env.sample",
    "next.config.js", "next.config.mjs", "vite.config.js", "vite.config.ts", "tsconfig.json",
}
TEXT_EXTENSIONS = CODE_EXTENSIONS | {".md", ".json", ".yml", ".yaml", ".toml", ".txt", ".cfg", ".ini", ".xml", ".gradle"}
# Never send these to the LLM – they usually hold credentials.
SECRET_PATTERNS = [".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*secret*", "*credential*", "*adminsdk*", "id_rsa*"]
SAFE_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}

MAX_FILE_CHARS = 4000
MAX_BLOB_BYTES = 200_000
# Kept small so a prompt-enhance + README call fit Groq's free-tier tokens/minute.
ROOT_CONTEXT_CHARS = 14_000
FOLDER_CONTEXT_CHARS = 12_000
MAX_TREE_LINES = 300

ENHANCE_SYSTEM = (
    "You turn a user's short request for a README into a clear, detailed brief for a technical writer. "
    "You are given the request and an overview of the repository (file tree and key files). "
    "Keep everything the user asked for, then add what a good README for THIS project needs: "
    "the specific tech stack, prerequisites, install steps, environment variables, how to run/build/test "
    "(use the real commands you can see, e.g. package.json scripts), project structure and usage. "
    "Write the brief as a short intro sentence followed by bullet points, in English unless the user asks "
    "for the README in another language. Output only the brief – no preamble, no README itself."
)
ROOT_SYSTEM = (
    "You are an expert technical writer. Write the root README.md for a GitHub repository in "
    "GitHub-flavored Markdown, following the brief. Use only facts supported by the provided files: never "
    "invent features, URLs, badges or secret values. If the files show how to install or run the project "
    "(package.json scripts, requirements, Dockerfile, Makefile, manage.py, ...), include exact commands in "
    "code blocks. List required environment variables by name only. Output only the Markdown."
)
FOLDER_SYSTEM = (
    "You are an expert technical writer. Write a concise README.md for ONE folder of a repository in "
    "GitHub-flavored Markdown: what the folder is for, what each important file does, and how it fits into "
    "the rest of the project. Follow the brief where it applies to this folder. Use only facts supported by "
    "the provided files. Output only the Markdown."
)
NEW_REPO_SYSTEM = (
    "You are an expert technical writer. Write the README.md for a brand-new GitHub repository that has no "
    "code yet, in GitHub-flavored Markdown, following the user's request. Use the repository name and "
    "description you are given. Never invent URLs, badges or secret values, and do not claim features exist "
    "unless the request describes them. Include a 'git clone' step with the given clone URL. "
    "Output only the Markdown."
)


def _is_secret(path: str) -> bool:
    name = posixpath.basename(path).lower()
    if name in SAFE_ENV_TEMPLATES:
        return False
    return any(fnmatch.fnmatch(name, pattern) for pattern in SECRET_PATTERNS)


def _is_readable(item: Dict[str, Any]) -> bool:
    name = posixpath.basename(item["path"]).lower()
    ext = posixpath.splitext(name)[1]
    return (
        item.get("type") == "blob"
        and item.get("size", 0) <= MAX_BLOB_BYTES
        and not _is_secret(item["path"])
        and (name in KEY_FILES or ext in TEXT_EXTENSIONS)
    )


def _format_files(files: Dict[str, str], budget: int) -> str:
    parts, used = [], 0
    for path, content in files.items():
        snippet = content[:MAX_FILE_CHARS]
        if len(content) > MAX_FILE_CHARS:
            snippet += "\n... (truncated)"
        block = f"--- {path} ---\n{snippet}\n"
        if used + len(block) > budget:
            break
        parts.append(block)
        used += len(block)
    return "\n".join(parts)


class GenerateReadmeInput(BaseModel):
    owner: str = Field(title="Owner", description="Owner username or organisation")
    repo: str = Field(title="Repo", description="Repository name")
    branch: Optional[str] = Field(None, title="Branch (optional)", description="Target branch (default: the repo's default branch)")
    # When set, README content is written by the LLM following this prompt.
    user_prompt: Optional[str] = Field(
        None, title="README prompt (empty = templates)",
        description="Instructions for AI-written READMEs (needs GROQ_API_KEY); empty = simple templates",
        json_schema_extra={"multiline": True},
    )
    # AI mode only: also write a README in every code folder (one LLM call each).
    folder_readmes: bool = Field(
        True, title="AI: also write a README in every code folder (slow on Groq free tier)",
        description="AI mode only: also write a README in every code folder (one LLM call each)",
        json_schema_extra={"gui_default": False},
    )
    overwrite_existing: bool = Field(False, title="Overwrite existing", description="Replace READMEs that already exist")
    create_pr: bool = Field(False, title="Create PR", description="Open a pull request instead of committing to the branch")

class GenerateReadmeOutput(BaseModel):
    created_files: List[str]
    skipped_files: List[str] = []
    pr_url: Optional[str] = None
    note: Optional[str] = None

class ReadmeGenerator:
    def __init__(self, token: Optional[str] = None, client: Optional[GitHubClient] = None):
        # One HTTP client for everything; a passed-in client is closed by its owner
        self.github = client or GitHubClient(token)
        self._owns_client = client is None
        self.scanner = RepoScanner(client=self.github)
        self._raw_tree_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._tree_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._file_cache: Dict[str, str] = {}

    # -----------------------------------------------------------------------
    # Repo reading helpers (AI mode)
    # -----------------------------------------------------------------------
    async def _resolve_branch(self, payload: GenerateReadmeInput) -> str:
        return payload.branch or (await self.github.get_repo(payload.owner, payload.repo)).default_branch

    async def _raw_tree(self, owner: str, repo: str, branch: str) -> List[Dict[str, Any]]:
        """Full git tree of the branch ([] for an empty repo)."""
        key = f"{owner}/{repo}@{branch}"
        if key not in self._raw_tree_cache:
            self._raw_tree_cache[key] = await self.scanner._fetch_tree(owner, repo, branch)
        return self._raw_tree_cache[key]

    async def _tree(self, owner: str, repo: str, branch: str) -> List[Dict[str, Any]]:
        key = f"{owner}/{repo}@{branch}"
        if key not in self._tree_cache:
            tree = await self._raw_tree(owner, repo, branch)
            self._tree_cache[key] = [i for i in tree if not self.scanner._is_noise_path(i["path"])]
        return self._tree_cache[key]

    async def _read_blob(self, owner: str, repo: str, item: Dict[str, Any]) -> str:
        sha = item["sha"]
        if sha not in self._file_cache:
            data = await self.github.request("GET", f"/repos/{owner}/{repo}/git/blobs/{sha}")
            raw = base64.b64decode(data.get("content", ""))
            self._file_cache[sha] = raw.decode("utf-8", errors="replace")
        return self._file_cache[sha]

    async def _read_files(self, owner: str, repo: str, items: List[Dict[str, Any]], budget: int) -> Dict[str, str]:
        files, used = {}, 0
        for item in items:
            if used >= budget:
                break
            try:
                content = await self._read_blob(owner, repo, item)
            except Exception:
                continue
            files[item["path"]] = content
            used += min(len(content), MAX_FILE_CHARS)
        return files

    async def _repo_overview(self, owner: str, repo: str, branch: str) -> str:
        """File tree plus the contents of the files that explain setup/run."""
        tree = await self._tree(owner, repo, branch)
        paths = [i["path"] for i in tree if i.get("type") == "blob"]
        tree_text = "\n".join(paths[:MAX_TREE_LINES])
        if len(paths) > MAX_TREE_LINES:
            tree_text += f"\n... ({len(paths) - MAX_TREE_LINES} more files)"
        key_items = [
            i for i in tree
            if _is_readable(i) and posixpath.basename(i["path"]).lower() in KEY_FILES and i["path"].count("/") <= 2
        ]
        key_items.sort(key=lambda i: (i["path"].count("/"), i["path"]))
        files = await self._read_files(owner, repo, key_items, ROOT_CONTEXT_CHARS)
        return (
            f"Repository: {owner}/{repo} (branch {branch})\n\n"
            f"File tree:\n{tree_text}\n\n"
            f"Key files:\n{_format_files(files, ROOT_CONTEXT_CHARS)}"
        )

    async def _folder_context(self, owner: str, repo: str, branch: str, folder: FolderInfo) -> str:
        tree = await self._tree(owner, repo, branch)
        items = [i for i in tree if posixpath.dirname(i["path"]) == folder.path and _is_readable(i)]
        files = await self._read_files(owner, repo, items, FOLDER_CONTEXT_CHARS)
        subfolders = sorted({
            i["path"][len(folder.path) + 1:].split("/")[0]
            for i in tree if i["path"].startswith(folder.path + "/") and i["path"].count("/") > folder.path.count("/") + 1
        })
        return (
            f"Repository: {owner}/{repo}\nFolder: {folder.path}\n"
            f"Files: {', '.join(folder.files)}\n"
            f"Subfolders: {', '.join(subfolders) or 'none'}\n\n"
            f"{_format_files(files, FOLDER_CONTEXT_CHARS)}"
        )

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------
    async def enhance_prompt(self, payload: GenerateReadmeInput) -> str:
        """Rewrite the user's README request into a detailed brief using the repo contents."""
        from src import llm

        branch = await self._resolve_branch(payload)
        overview = await self._repo_overview(payload.owner, payload.repo, branch)
        user = f"User request:\n{payload.user_prompt}\n\nRepository overview:\n{overview}"
        return await asyncio.to_thread(llm.chat, ENHANCE_SYSTEM, user, 1024)

    async def _ai_readme(self, payload: GenerateReadmeInput, branch: str, folder: FolderInfo) -> str:
        from src import llm

        if folder.path == "/":
            context = await self._repo_overview(payload.owner, payload.repo, branch)
            system, max_tokens = ROOT_SYSTEM, 3000
        else:
            context = await self._folder_context(payload.owner, payload.repo, branch, folder)
            system, max_tokens = FOLDER_SYSTEM, 1200
        user = f"Brief:\n{payload.user_prompt}\n\n{context}"
        return await asyncio.to_thread(llm.chat, system, user, max_tokens) + "\n"

    # -----------------------------------------------------------------------
    # Writing files
    # -----------------------------------------------------------------------
    async def _existing_readme(self, owner: str, repo: str, path: str, branch: str) -> Optional[str]:
        """Content of *path* on *branch*, or None if the file does not exist."""
        try:
            data = await self.github.request("GET", f"/repos/{owner}/{repo}/contents/{path}", params={"ref": branch})
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(data, dict):
            return "(directory)"  # not a file, but something real is there
        return base64.b64decode(data.get("content", "")).decode("utf-8", errors="replace")

    async def _put_file(self, owner: str, repo: str, path: str, content: str, message: str,
                        branch: Optional[str] = None, sha: Optional[str] = None) -> Dict[str, Any]:
        """Create (or, with *sha*, update) one file with the Contents API.

        Unlike the Git Data API this also works on an empty repo – it makes the first commit.
        """
        body: Dict[str, Any] = {"message": message, "content": base64.b64encode(content.encode("utf-8")).decode("ascii")}
        if branch:
            body["branch"] = branch
        if sha:
            body["sha"] = sha
        for attempt in range(1, PUT_RETRIES + 1):
            try:
                return await self.github.request("PUT", f"/repos/{owner}/{repo}/contents/{path}", json=body)
            except GitHubAPIError as exc:
                # A freshly created repo can answer 404/409 for a moment – wait and retry
                if exc.status_code not in (404, 409) or attempt == PUT_RETRIES:
                    raise
                await asyncio.sleep(PUT_RETRY_DELAY * attempt)
        raise AssertionError("unreachable")

    async def add_file(self, owner: str, repo: str, path: str, content: str, message: str) -> None:
        """Commit one more file to a just-created repo (retries while GitHub sets it up)."""
        await self._put_file(owner, repo, path, content, message)

    async def write_new_repo_readme(self, owner: str, repo: str, description: Optional[str] = None,
                                    prompt: Optional[str] = None) -> Tuple[str, Optional[str]]:
        """Write README.md into a just-created, empty repo. Returns (path, note).

        With a *prompt* the LLM writes it; if that fails the template is used and
        the note says why.
        """
        from src import llm

        content, note = render_root_readme(owner, repo, description), None
        if prompt and prompt.strip():
            user = (
                f"Repository: {owner}/{repo}\nDescription: {description or '(none)'}\n"
                f"Clone URL: https://github.com/{owner}/{repo}.git\n\nRequest:\n{prompt.strip()}"
            )
            try:
                content = (await asyncio.to_thread(llm.chat, NEW_REPO_SYSTEM, user, 2000)).strip() + "\n"
            except Exception as exc:
                note = f"AI README failed ({exc}); the template README was used instead."
        await self._put_file(owner, repo, "README.md", content, "docs: add README")
        return "README.md", note

    async def generate_and_push_readmes(self, payload: GenerateReadmeInput) -> GenerateReadmeOutput:
        owner, repo = payload.owner, payload.repo
        use_ai = bool(payload.user_prompt and payload.user_prompt.strip())
        repo_info = await self.github.get_repo(owner, repo)
        branch = payload.branch or repo_info.default_branch
        raw_tree = await self._raw_tree(owner, repo, branch)
        empty = not raw_tree
        # Scan repo tree; root first so it is listed first
        folders = sorted(self.scanner.build_folders(raw_tree), key=lambda f: (f.path != "/", f.path))
        code_folders = [f.path for f in folders if f.is_meaningful and f.path != "/"]
        # Determine which folders need README
        to_create: List[Dict[str, str]] = []
        skipped: List[str] = []
        for f in folders:
            is_root = f.path == "/"
            # The root README is always considered – a repo with code only in
            # subfolders (or no code yet) still needs one.
            if not is_root and (not f.is_meaningful or (use_ai and not payload.folder_readmes)):
                continue
            # GitHub paths always use "/" – os.path.join would give "utils\README.md" on Windows
            readme_path = "README.md" if is_root else posixpath.join(f.path, "README.md")
            existing = None if empty else await self._existing_readme(owner, repo, readme_path, branch)
            # GitHub's one-line "# repo" README from auto_init counts as missing
            title = repo if is_root else posixpath.basename(f.path)
            real = existing is not None and not is_placeholder_readme(existing, title)
            # With a prompt the user wants a project README, so the root is
            # rewritten even if one exists – that is what the prompt is for.
            if real and not payload.overwrite_existing and not (use_ai and is_root):
                skipped.append(readme_path)
                continue
            if use_ai:
                content = await self._ai_readme(payload, branch, f)
            elif is_root:
                content = render_root_readme(owner, repo, repo_info.description, code_folders)
            else:
                content = render_folder_readme(f)
            to_create.append({"path": readme_path, "content": content})

        if not to_create:
            return GenerateReadmeOutput(created_files=[], skipped_files=skipped)

        created = [i["path"] for i in to_create]
        commit_message = "docs: AI-generated README files" if use_ai else "chore: auto-generate README files"

        if empty:
            # The Git Data API answers 409 on a repo without commits; the
            # Contents API can make the first commit.
            for item in to_create:
                await self._put_file(owner, repo, item["path"], item["content"], commit_message, branch=payload.branch)
            note = None
            if payload.create_pr:
                note = (f"The repository was empty, so the README was committed directly to '{branch}' "
                        "(a pull request needs an existing base branch).")
            return GenerateReadmeOutput(created_files=created, skipped_files=skipped, note=note)

        # Build a single commit tree
        # 1. Get the latest commit SHA of the target branch
        try:
            ref_data = await self.github.request("GET", f"/repos/{owner}/{repo}/git/ref/heads/{branch}")
        except GitHubAPIError as exc:
            raise RuntimeError(f"Branch '{branch}' not found in {owner}/{repo}.") from exc
        base_sha = ref_data["object"]["sha"]
        # 2. Get the tree SHA
        commit_data = await self.github.request("GET", f"/repos/{owner}/{repo}/git/commits/{base_sha}")
        base_tree_sha = commit_data["tree"]["sha"]
        # 3. Create blobs for each README
        blobs = []
        for item in to_create:
            blob = await self.github.request("POST", f"/repos/{owner}/{repo}/git/blobs", json={"content": item["content"], "encoding": "utf-8"})
            blobs.append({"path": item["path"], "mode": "100644", "type": "blob", "sha": blob["sha"]})
        # 4. Create a new tree
        tree = await self.github.request("POST", f"/repos/{owner}/{repo}/git/trees", json={"base_tree": base_tree_sha, "tree": blobs})
        # 5. Create a new commit
        new_commit = await self.github.request("POST", f"/repos/{owner}/{repo}/git/commits", json={"message": commit_message, "tree": tree["sha"], "parents": [base_sha]})
        # 6. Update the branch reference (or create PR)
        if payload.create_pr:
            # os.times().elapsed is always 0 on Windows, so use wall-clock time
            new_branch = f"auto-readme-{int(time.time())}"
            await self.github.request("POST", f"/repos/{owner}/{repo}/git/refs", json={"ref": f"refs/heads/{new_branch}", "sha": new_commit["sha"]})
            pr = await self.github.request("POST", f"/repos/{owner}/{repo}/pulls", json={"title": "Auto-generated README files", "head": new_branch, "base": branch, "body": "Generated README files for meaningful directories."})
            return GenerateReadmeOutput(created_files=created, skipped_files=skipped, pr_url=pr["html_url"])
        # Never force: if someone pushed meanwhile GitHub rejects this instead of dropping their commit
        await self.github.request("PATCH", f"/repos/{owner}/{repo}/git/refs/heads/{branch}", json={"sha": new_commit["sha"], "force": False})
        return GenerateReadmeOutput(created_files=created, skipped_files=skipped)

    async def close(self):
        if self._owns_client:
            await self.github.close()
