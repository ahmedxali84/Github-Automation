from typing import Optional
from unittest.mock import patch
import pytest
import pytest_asyncio
from src.repo_scanner import RepoScanner

# Sample tree data mimicking GitHub API response for a repo
SAMPLE_TREE = [
    {"path": "main.py", "type": "blob"},
    {"path": "utils/helpers.py", "type": "blob"},
    {"path": "node_modules/somepkg/index.js", "type": "blob"},
    {"path": "docs/README.md", "type": "blob"},
    {"path": "tests/test_main.py", "type": "blob"},
    {"path": "static/logo.png", "type": "blob"},
]

@pytest_asyncio.fixture
async def mock_scanner():
    async def mock_fetch_tree(self, owner: str, repo: str, branch: Optional[str] = None):
        return SAMPLE_TREE
    with patch.object(RepoScanner, "_fetch_tree", mock_fetch_tree):
        scanner = RepoScanner(token="dummy")
        yield scanner
        await scanner.close()

@pytest.mark.asyncio
async def test_inspect_repo_tree_filters_noise_and_identifies_meaningful(mock_scanner):
    folders = await mock_scanner.inspect_repo_tree(owner="test", repo="proj")
    # Convert list to dict for easier assertions
    folder_map = {f.path: f for f in folders}
    # Root folder contains main.py, so it is meaningful
    assert "/" in folder_map
    assert folder_map["/"].is_meaningful
    # "utils" folder should be meaningful (contains .py)
    assert "utils" in folder_map
    assert folder_map["utils"].is_meaningful
    assert "helpers.py" in folder_map["utils"].code_files
    # Noise directories like node_modules and static should be excluded entirely
    assert "node_modules" not in folder_map
    assert "static" not in folder_map
    # Docs folder has only a markdown file, should not be marked meaningful
    assert "docs" in folder_map
    assert not folder_map["docs"].is_meaningful
