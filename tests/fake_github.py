"""In-memory stand-in for the GitHub REST API, patched over GitHubClient.request."""
import base64
import difflib
import hashlib
import io
import itertools
import zipfile
from typing import Any, Dict, List, Optional, Union
from urllib.parse import parse_qs, unquote, urlsplit

from nacl.public import PrivateKey, SealedBox

from src.github_client import GitHubAPIError

OWNER = "me"
GITIGNORE_TEMPLATES = {"Node": "node_modules/\n", "Python": "__pycache__/\n*.pyc\n"}
LICENSES = {
    "mit": {"name": "MIT License", "spdx_id": "MIT", "body": "MIT License\n\nCopyright (c) [year] [fullname]\n"},
    "apache-2.0": {"name": "Apache License 2.0", "spdx_id": "Apache-2.0", "body": "Apache License\n"},
}

Content = Union[str, bytes]


def _bytes(content: Content) -> bytes:
    return content.encode("utf-8") if isinstance(content, str) else content


def _sha(content: Content) -> str:
    return hashlib.sha1(_bytes(content)).hexdigest()


class FakeRepo:
    def __init__(self, name: str, description: str = "", private: bool = False):
        self.name, self.description, self.private = name, description, private
        self.default_branch = "main"
        # branch -> {path: content}; ``files`` is the default branch
        self.heads: Dict[str, Dict[str, Content]] = {"main": {}}
        self.commits = 0
        self.branches: List[str] = []  # refs created with POST git/refs
        self.archived = False
        self.topics: List[str] = []
        self.protection: Dict[str, Dict[str, Any]] = {}  # branch -> rules as GitHub returns them
        self.collaborators: Dict[str, str] = {OWNER: "admin"}
        self.invitations: Dict[int, Dict[str, Any]] = {}
        # Issues and pull requests share one number sequence, like on GitHub.
        # A PR also has an entry in ``issues`` with a "pull_request" key.
        self.issues: Dict[int, Dict[str, Any]] = {}
        self.comments: Dict[int, List[Dict[str, Any]]] = {}
        self.labels: Dict[str, Dict[str, Any]] = {}  # lower-case name -> label
        self.milestones: Dict[int, Dict[str, Any]] = {}
        self.pulls: Dict[int, Dict[str, Any]] = {}
        self.reviews: Dict[int, List[Dict[str, Any]]] = {}
        self.check_runs: Dict[str, List[Dict[str, Any]]] = {}  # head sha -> check runs
        self.commit_log: List[Dict[str, Any]] = []  # oldest first: {"sha", "commit": {"message"}}
        self.next_number = 1
        self.tags: Dict[str, str] = {}  # tag -> sha
        self.releases: Dict[int, Dict[str, Any]] = {}
        self.workflows: Dict[int, Dict[str, Any]] = {}
        self.runs: Dict[int, Dict[str, Any]] = {}
        self.jobs: Dict[int, List[Dict[str, Any]]] = {}  # run id -> jobs
        self.logs: Dict[int, Dict[str, str]] = {}  # run id -> {zip member: text}
        self.dispatches: List[Dict[str, Any]] = []
        self.secrets: Dict[str, Dict[str, Any]] = {}
        self.language: Optional[str] = None
        self.fork = False
        self.stars = 0
        self.forks_count = 0
        self.pushed_at = "2024-03-01T00:00:00Z"
        self.features = {"has_issues": True, "has_wiki": True, "has_projects": True}

    @property
    def files(self) -> Dict[str, Content]:
        return self.heads[self.default_branch]

    def head(self, branch: Optional[str]) -> Dict[str, Content]:
        name = branch or self.default_branch
        if name not in self.heads:
            raise GitHubAPIError(404, f"No commit found for the ref {name}")
        return self.heads[name]

    def head_sha(self, branch: str) -> str:
        # "c<commits>@<branch>" lets POST git/refs find the branch it starts from
        return f"c{self.commits}@{branch}"

    def info(self) -> Dict[str, Any]:
        return {
            "name": self.name, "owner": {"login": OWNER}, "full_name": f"{OWNER}/{self.name}",
            "description": self.description, "private": self.private, "default_branch": self.default_branch,
            "archived": self.archived, "html_url": f"https://github.com/{OWNER}/{self.name}",
            "topics": list(self.topics), "language": self.language, "fork": self.fork,
            "stargazers_count": self.stars, "forks_count": self.forks_count, "pushed_at": self.pushed_at,
            # Like GitHub, open_issues_count includes open pull requests
            "open_issues_count": sum(1 for i in self.issues.values() if i["state"] == "open"),
            "size": sum(len(_bytes(c)) for c in self.files.values()), **self.features,
        }

    def branch_info(self, name: str) -> Dict[str, Any]:
        return {"name": name, "commit": {"sha": self.head_sha(name)}, "protected": name in self.protection}


class FakeGitHub:
    def __init__(self):
        self.repos: Dict[str, FakeRepo] = {}
        self.calls: List[tuple] = []  # (method, path, json)
        self.put_failures: List[int] = []  # statuses the next PUT /contents calls fail with
        self.blobs: Dict[str, str] = {}
        self.trees: Dict[str, Dict[str, str]] = {}
        self.max_content = 1024 * 1024  # bigger files come back without content, like GitHub
        self._ids = itertools.count(1)
        # What X-OAuth-Scopes reports for the token (None = header missing)
        self.scopes: Optional[set] = {"repo", "delete_repo", "workflow"}
        # Secrets are really encrypted; tests decrypt them with this key
        self.secret_key = PrivateKey.generate()
        self.uploads: List[tuple] = []  # (url, bytes, content type)

    # -- setup helpers ---------------------------------------------------
    def add_repo(self, name: str, files: Optional[Dict[str, Content]] = None, description: str = "") -> FakeRepo:
        repo = FakeRepo(name, description)
        repo.files.update(files or {})
        repo.commits = 1 if files else 0
        self.repos[name] = repo
        return repo

    def add_issue(self, repo: FakeRepo, title: str, **fields: Any) -> Dict[str, Any]:
        number = repo.next_number
        repo.next_number += 1
        labels = [self._label(repo, name) for name in fields.pop("labels", [])]
        issue = {
            "number": number, "title": title, "body": "", "state": "open", "labels": labels, "assignees": [],
            "milestone": None, "comments": 0, "locked": False, "user": {"login": OWNER},
            "html_url": f"https://github.com/{OWNER}/{repo.name}/issues/{number}",
            "created_at": "2024-01-01T00:00:00Z", "updated_at": "2024-01-01T00:00:00Z",
        }
        issue.update(fields)
        repo.issues[number] = issue
        return issue

    def add_pr(self, repo: FakeRepo, head: str, base: str = "main", title: str = "A change", **fields: Any) -> Dict[str, Any]:
        if head not in repo.heads:
            repo.heads[head] = dict(repo.files)
        issue = self.add_issue(repo, title, body=fields.pop("body", ""))
        number = issue["number"]
        issue["pull_request"] = {"url": f"/repos/{OWNER}/{repo.name}/pulls/{number}"}
        issue["html_url"] = f"https://github.com/{OWNER}/{repo.name}/pull/{number}"
        pr = {
            "number": number, "title": title, "body": issue["body"], "state": "open", "draft": False,
            "merged": False, "merged_at": None, "merge_commit_sha": None,
            "head": {"ref": head, "sha": repo.head_sha(head), "repo": {"full_name": f"{OWNER}/{repo.name}"}},
            "base": {"ref": base}, "mergeable": True, "mergeable_state": "clean", "requested_reviewers": [],
            "user": {"login": OWNER}, "html_url": issue["html_url"],
        }
        pr.update(fields)
        repo.pulls[number] = pr
        repo.reviews[number] = []
        return pr

    def add_release(self, repo: FakeRepo, tag: str, **fields: Any) -> Dict[str, Any]:
        release_id = next(self._ids)
        repo.tags.setdefault(tag, repo.commit_log[-1]["sha"] if repo.commit_log else repo.head_sha(repo.default_branch))
        release = {
            "id": release_id, "tag_name": tag, "name": tag, "body": "", "draft": False, "prerelease": False,
            "html_url": f"https://github.com/{OWNER}/{repo.name}/releases/tag/{tag}",
            "upload_url": f"https://uploads.github.com/repos/{OWNER}/{repo.name}/releases/{release_id}/assets{{?name,label}}",
            "published_at": f"2024-02-{release_id:02d}T00:00:00Z", "assets": [],
        }
        release.update(fields)
        repo.releases[release_id] = release
        return release

    def add_run(self, repo: FakeRepo, workflow: str = "ci.yml", conclusion: str = "success",
                jobs: Optional[List[Dict[str, Any]]] = None, logs: Optional[Dict[str, str]] = None, **fields: Any) -> Dict[str, Any]:
        """A finished workflow run; *jobs* are GitHub job dicts, *logs* the members of its log zip."""
        wf = next((w for w in repo.workflows.values() if w["path"].endswith("/" + workflow)), None)
        if wf is None:
            wf_id = next(self._ids)
            wf = {"id": wf_id, "name": workflow.rsplit(".", 1)[0].upper(), "path": f".github/workflows/{workflow}",
                  "state": "active", "dispatch": True}
            repo.workflows[wf_id] = wf
        run_id = next(self._ids)
        run = {"id": run_id, "name": wf["name"], "workflow_id": wf["id"], "head_branch": "main", "event": "push",
               "status": "completed", "conclusion": conclusion, "run_attempt": 1,
               "html_url": f"https://github.com/{OWNER}/{repo.name}/actions/runs/{run_id}",
               "created_at": "2024-03-01T00:00:00Z"}
        run.update(fields)
        repo.runs[run_id] = run
        repo.jobs[run_id] = jobs or []
        repo.logs[run_id] = logs or {}
        return run

    async def download(self, url: str) -> bytes:
        self.calls.append(("GET", url, None))
        segs = urlsplit(url).path.strip("/").split("/")
        repo = self.repos.get(segs[2]) if len(segs) > 2 else None
        if repo is None or segs[3:5] != ["actions", "runs"] or segs[-1] != "logs":
            raise GitHubAPIError(404, "Not Found")
        run_id = int(segs[5])
        if run_id not in repo.runs:
            raise GitHubAPIError(404, "Not Found")
        if repo.logs.get(run_id) is None:
            raise GitHubAPIError(410, "Gone")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            for name, text in repo.logs[run_id].items():
                zf.writestr(name, text)
        return buffer.getvalue()

    async def upload(self, url: str, data: bytes, content_type: str) -> Dict[str, Any]:
        self.calls.append(("POST", url, None))
        self.uploads.append((url, data, content_type))
        parts = urlsplit(url)
        segs = parts.path.strip("/").split("/")
        name = parse_qs(parts.query)["name"][0]
        release = self.repos[segs[2]].releases[int(segs[4])]
        asset = {"id": next(self._ids), "name": name, "size": len(data), "download_count": 0,
                 "browser_download_url": f"https://github.com/{OWNER}/{segs[2]}/releases/download/{release['tag_name']}/{name}"}
        release["assets"].append(asset)
        return asset

    def decrypt_secret(self, repo: FakeRepo, name: str) -> str:
        sealed = base64.b64decode(repo.secrets[name]["encrypted_value"])
        return SealedBox(self.secret_key).decrypt(sealed).decode("utf-8")

    def _label(self, repo: FakeRepo, name: str) -> Dict[str, Any]:
        # Like GitHub, an unknown label name used on an issue is created
        return repo.labels.setdefault(name.lower(), {"name": name, "color": "ededed", "description": None})

    def calls_to(self, method: str, fragment: str = "") -> List[tuple]:
        return [c for c in self.calls if c[0] == method and fragment in c[1]]

    def writes(self) -> List[tuple]:
        return [c for c in self.calls if c[0] != "GET"]

    # -- request handler -------------------------------------------------
    async def request(self, method: str, url: str, **kwargs) -> Any:
        parts = urlsplit(url)
        path = unquote(parts.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        query.update(kwargs.get("params") or {})
        body = kwargs.get("json")
        self.calls.append((method, path, body))
        segs = path.strip("/").split("/")

        if method == "POST" and path == "/user/repos":
            if body["name"] in self.repos:
                raise GitHubAPIError(422, "name already exists on this account")
            repo = self.add_repo(body["name"], description=body.get("description") or "")
            repo.private = body.get("private", False)
            if body.get("auto_init"):
                # What GitHub really writes: a one-line title (+ description)
                repo.files["README.md"] = f"# {repo.name}\n" + (f"{repo.description}\n" if repo.description else "")
                repo.commits = 1
            return repo.info()

        if method == "GET" and path == "/user":
            return {"login": OWNER}
        if method == "GET" and path == "/user/repos":
            return [r.info() for r in sorted(self.repos.values(), key=lambda r: r.name)]
        if method == "GET" and path == "/codes_of_conduct/contributor_covenant":
            return {"key": "contributor_covenant", "name": "Contributor Covenant",
                    "body": "# Code of Conduct\n\nReport problems to [INSERT CONTACT METHOD].\n"}
        if method == "GET" and segs[0] == "gitignore":
            if len(segs) == 2:
                return sorted(GITIGNORE_TEMPLATES)
            if segs[2] not in GITIGNORE_TEMPLATES:
                raise GitHubAPIError(404, "Not Found")
            return {"name": segs[2], "source": GITIGNORE_TEMPLATES[segs[2]]}
        if method == "GET" and segs[0] == "licenses":
            if len(segs) == 1:
                return [{"key": k, "name": v["name"], "spdx_id": v["spdx_id"]} for k, v in LICENSES.items()]
            if segs[1] not in LICENSES:
                raise GitHubAPIError(404, "Not Found")
            return {"key": segs[1], **LICENSES[segs[1]]}

        if segs[0] != "repos" or len(segs) < 3:
            raise GitHubAPIError(404, f"Not Found: {method} {url}")
        repo = self.repos.get(segs[2])
        if repo is None or segs[1] != OWNER:
            raise GitHubAPIError(404, "Not Found")
        rest = segs[3:]
        if repo.archived and method != "GET" and not (not rest and method == "PATCH"):
            raise GitHubAPIError(403, "Repository was archived so is read-only.")

        if not rest:
            if method == "GET":
                return repo.info()
            if method == "PATCH":
                if "name" in body:
                    self.repos[body["name"]] = self.repos.pop(repo.name)
                    repo.name = body["name"]
                if "default_branch" in body:
                    if body["default_branch"] not in repo.heads:
                        raise GitHubAPIError(422, "Branch not found")
                    repo.default_branch = body["default_branch"]
                repo.description = body.get("description", repo.description)
                for feature in repo.features:
                    repo.features[feature] = body.get(feature, repo.features[feature])
                repo.private = body.get("private", repo.private)
                repo.archived = body.get("archived", repo.archived)
                return repo.info()
            if method == "DELETE":
                del self.repos[repo.name]
                return {}

        if rest == ["forks"] and method == "POST":
            name = (body or {}).get("name") or repo.name
            fork = self.add_repo(name, dict(repo.files), repo.description)
            return fork.info()
        if rest == ["transfer"] and method == "POST":
            del self.repos[repo.name]
            return {**repo.info(), "owner": {"login": body["new_owner"]}}
        if rest == ["topics"]:
            if method == "PUT":
                repo.topics = list(body["names"])
            return {"names": repo.topics}

        if rest[0] == "contents":
            return self._contents(repo, method, "/".join(rest[1:]), query, body)
        if rest[0] == "branches":
            return self._branches(repo, method, rest[1:], body)
        if rest[0] == "collaborators":
            return self._collaborators(repo, method, rest[1:], body)
        if rest[0] == "invitations":
            if method == "GET":
                return list(repo.invitations.values())
            if method == "DELETE":
                if int(rest[1]) not in repo.invitations:
                    raise GitHubAPIError(404, "Not Found")
                del repo.invitations[int(rest[1])]
                return {}

        if rest[:2] == ["git", "trees"] and method == "GET":
            if not repo.commits:
                raise GitHubAPIError(409, "Git Repository is empty.")
            tree = [{"path": p, "type": "blob", "sha": _sha(c), "size": len(c)} for p, c in repo.files.items()]
            for p, c in repo.files.items():
                self.blobs[_sha(c)] = c
            return {"tree": tree}
        if rest[:2] == ["git", "blobs"] and method == "GET":
            return {"content": base64.b64encode(_bytes(self.blobs[rest[2]])).decode()}
        if rest[:3] == ["git", "ref", "heads"] and method == "GET":
            if not repo.commits:
                raise GitHubAPIError(409, "Git Repository is empty.")
            branch = "/".join(rest[3:])
            repo.head(branch)
            return {"object": {"sha": repo.head_sha(branch)}}
        if rest[:2] == ["git", "commits"] and method == "GET":
            return {"tree": {"sha": "base-tree"}}
        if rest[:2] == ["git", "blobs"] and method == "POST":
            sha = f"blob{next(self._ids)}"
            self.blobs[sha] = body["content"]
            return {"sha": sha}
        if rest[:2] == ["git", "trees"] and method == "POST":
            sha = f"tree{next(self._ids)}"
            self.trees[sha] = {item["path"]: self.blobs[item["sha"]] for item in body["tree"]}
            return {"sha": sha}
        if rest[:2] == ["git", "commits"] and method == "POST":
            self._pending = self.trees[body["tree"]]
            return {"sha": f"commit{next(self._ids)}"}
        if rest[:2] == ["git", "refs"] and method == "PATCH":
            repo.files.update(self._pending)
            repo.commits += 1
            return {}
        if rest[:2] == ["git", "refs"] and method == "POST" and body["ref"].startswith("refs/tags/"):
            tag = body["ref"].removeprefix("refs/tags/")
            if tag in repo.tags:
                raise GitHubAPIError(422, "Reference already exists")
            repo.tags[tag] = body["sha"]
            return {"ref": body["ref"], "object": {"sha": body["sha"]}}
        if rest[:3] == ["git", "refs", "tags"] and method == "DELETE":
            tag = "/".join(rest[3:])
            if tag not in repo.tags:
                raise GitHubAPIError(422, "Reference does not exist")
            del repo.tags[tag]
            return {}
        if rest[:2] == ["git", "refs"] and method == "POST":
            name = body["ref"].removeprefix("refs/heads/")
            if name in repo.heads:
                raise GitHubAPIError(422, "Reference already exists")
            if "@" in body["sha"]:
                repo.heads[name] = dict(repo.head(body["sha"].split("@", 1)[1]))
            else:  # a commit just made with the Git Data API (README pull requests)
                repo.heads[name] = {**repo.files, **self._pending}
            repo.branches.append(body["ref"])
            return {"ref": body["ref"], "object": {"sha": body["sha"]}}
        if rest[:3] == ["git", "refs", "heads"] and method == "DELETE":
            branch = "/".join(rest[3:])
            if branch == repo.default_branch:
                raise GitHubAPIError(422, "Cannot delete the default branch")
            repo.head(branch)
            del repo.heads[branch]
            return {}
        if rest[0] == "issues":
            return self._issues(repo, method, rest[1:], query, body)
        if rest == ["tags"] and method == "GET":
            return [{"name": t, "commit": {"sha": sha}} for t, sha in reversed(list(repo.tags.items()))]
        if rest == ["commits"] and method == "GET":
            return list(reversed(repo.commit_log))
        if rest[0] == "releases":
            return self._releases(repo, method, rest[1:], body)
        if rest[0] == "actions":
            return self._actions(repo, method, rest[1:], query, body)
        if rest[0] == "labels":
            return self._labels(repo, method, rest[1:], body)
        if rest[0] == "milestones":
            return self._milestones(repo, method, rest[1:], query, body)
        if rest[0] == "pulls":
            return self._pulls(repo, method, rest[1:], query, body)
        if rest[0] == "compare" and method == "GET":
            base, _, head = "/".join(rest[1:]).partition("...")
            if base in repo.tags or head in repo.tags:
                base_sha, head_sha = repo.tags.get(base, base), repo.tags.get(head, head)
                return {"files": [], "commits": self._commits_between(repo, base_sha, head_sha)}
            return {"files": self._diff(repo.head(base), repo.head(head)), "commits": self._commits_between(repo, base, head)}
        if rest[0] == "commits" and len(rest) == 3 and method == "GET":
            if rest[2] == "check-runs":
                runs = repo.check_runs.get(rest[1], [])
                return {"total_count": len(runs), "check_runs": runs}
            if rest[2] == "status":
                return {"state": "success", "statuses": []}
        raise GitHubAPIError(404, f"Not Found: {method} {url}")

    # -- Contents API ----------------------------------------------------
    def _contents(self, repo: FakeRepo, method: str, file_path: str, query: Dict[str, Any], body: Any) -> Any:
        if method == "GET":
            files = repo.head(query.get("ref"))
            if file_path in files:
                content = files[file_path]
                entry = {"type": "file", "path": file_path, "sha": _sha(content), "size": len(_bytes(content))}
                if len(_bytes(content)) > self.max_content:
                    return {**entry, "content": "", "encoding": "none"}
                return {**entry, "content": base64.b64encode(_bytes(content)).decode(), "encoding": "base64"}
            prefix = f"{file_path}/" if file_path else ""
            children: Dict[str, Dict[str, Any]] = {}
            for p, c in files.items():
                if p.startswith(prefix):
                    name, _, deeper = p[len(prefix):].partition("/")
                    child = prefix + name
                    children[child] = {"type": "dir", "path": child, "size": 0} if deeper else \
                        {"type": "file", "path": child, "size": len(_bytes(c))}
            if not children:
                raise GitHubAPIError(404, "Not Found")
            return [children[k] for k in sorted(children)]
        files = repo.head(body.get("branch"))
        current = files.get(file_path)
        if method == "PUT":
            if self.put_failures:
                raise GitHubAPIError(self.put_failures.pop(0), "repository not ready")
            if current is not None and body.get("sha") != _sha(current):
                raise GitHubAPIError(409 if body.get("sha") else 422, "sha does not match / sha wasn't supplied")
            raw = base64.b64decode(body["content"])
            try:
                files[file_path] = raw.decode("utf-8")
            except UnicodeDecodeError:
                files[file_path] = raw
            repo.commits += 1
            return {"content": {"path": file_path}, "commit": {"sha": f"c{repo.commits}"}}
        if method == "DELETE":
            if current is None:
                raise GitHubAPIError(404, "Not Found")
            if body.get("sha") != _sha(current):
                raise GitHubAPIError(409, "sha does not match")
            del files[file_path]
            repo.commits += 1
            return {"content": None, "commit": {"sha": f"c{repo.commits}"}}
        raise GitHubAPIError(404, f"Not Found: {method} contents/{file_path}")

    # -- Branches --------------------------------------------------------
    def _branches(self, repo: FakeRepo, method: str, tail: List[str], body: Any) -> Any:
        if not tail:
            return [repo.branch_info(b) for b in sorted(repo.heads)] if repo.commits else []
        action = tail[-1] if len(tail) > 1 and tail[-1] in ("rename", "protection") else None
        branch = "/".join(tail[:-1] if action else tail)
        repo.head(branch)
        if action is None and method == "GET":
            return repo.branch_info(branch)
        if action == "rename" and method == "POST":
            new = body["new_name"]
            repo.heads[new] = repo.heads.pop(branch)
            if branch in repo.protection:
                repo.protection[new] = repo.protection.pop(branch)
            if repo.default_branch == branch:
                repo.default_branch = new
            return repo.branch_info(new)
        if action == "protection":
            if method == "PUT":
                rules: Dict[str, Any] = {
                    "enforce_admins": {"enabled": body["enforce_admins"]},
                    "allow_force_pushes": {"enabled": body["allow_force_pushes"]},
                }
                if body["required_pull_request_reviews"] is not None:
                    rules["required_pull_request_reviews"] = body["required_pull_request_reviews"]
                if body["required_status_checks"] is not None:
                    rules["required_status_checks"] = body["required_status_checks"]
                repo.protection[branch] = rules
                return rules
            if branch not in repo.protection:
                raise GitHubAPIError(404, '{"message":"Branch not protected"}')
            if method == "GET":
                return repo.protection[branch]
            if method == "DELETE":
                del repo.protection[branch]
                return {}
        raise GitHubAPIError(404, f"Not Found: {method} branches/{'/'.join(tail)}")

    # -- Collaborators ---------------------------------------------------
    def _collaborators(self, repo: FakeRepo, method: str, tail: List[str], body: Any) -> Any:
        if not tail and method == "GET":
            return [{"login": u, "role_name": p} for u, p in repo.collaborators.items()]
        user = tail[0]
        if method == "PUT":
            if user in repo.collaborators:
                repo.collaborators[user] = body["permission"]
                return {}  # 204: already a collaborator
            invitation = next((i for i in repo.invitations.values() if i["invitee"]["login"] == user), None)
            if invitation is None:
                invitation_id = next(self._ids)
                invitation = {"id": invitation_id, "invitee": {"login": user},
                              "html_url": f"https://github.com/{OWNER}/{repo.name}/invitations"}
                repo.invitations[invitation_id] = invitation
            invitation["permissions"] = body["permission"]
            return invitation
        if method == "DELETE":
            repo.collaborators.pop(user, None)
            return {}
        raise GitHubAPIError(404, f"Not Found: {method} collaborators/{user}")

    # -- Issues ----------------------------------------------------------
    def _issues(self, repo: FakeRepo, method: str, tail: List[str], query: Dict[str, Any], body: Any) -> Any:
        if not tail:
            if method == "GET":
                items = sorted(repo.issues.values(), key=lambda i: -i["number"])
                state = query.get("state", "open")
                if state != "all":
                    items = [i for i in items if i["state"] == state]
                if query.get("labels"):
                    wanted = {lab.lower() for lab in query["labels"].split(",")}
                    items = [i for i in items if wanted <= {lab["name"].lower() for lab in i["labels"]}]
                if query.get("assignee"):
                    items = [i for i in items if query["assignee"] in [a["login"] for a in i["assignees"]]]
                return items
            if method == "POST":
                issue = self.add_issue(repo, body["title"], body=body.get("body", ""),
                                       labels=body.get("labels", []),
                                       assignees=[{"login": a} for a in body.get("assignees", [])])
                if body.get("milestone"):
                    if body["milestone"] not in repo.milestones:
                        raise GitHubAPIError(422, "milestone invalid")
                    issue["milestone"] = repo.milestones[body["milestone"]]
                return issue
        issue = repo.issues.get(int(tail[0]))
        if issue is None:
            raise GitHubAPIError(404, "Not Found")
        number = issue["number"]
        if len(tail) == 1:
            if method == "GET":
                return issue
            if method == "PATCH":
                for key in ("title", "body", "state"):
                    if key in body:
                        issue[key] = body[key]
                        if number in repo.pulls:
                            repo.pulls[number][key] = body[key]
                if "labels" in body:
                    issue["labels"] = [self._label(repo, name) for name in body["labels"]]
                if "assignees" in body:
                    issue["assignees"] = [{"login": a} for a in body["assignees"]]
                return issue
        if tail[1] == "labels" and method == "POST":
            names = {lab["name"].lower() for lab in issue["labels"]}
            issue["labels"] += [self._label(repo, n) for n in body["labels"] if n.lower() not in names]
            return issue["labels"]
        if tail[1] == "comments":
            comments = repo.comments.setdefault(number, [])
            if method == "GET":
                return comments
            if method == "POST":
                comment = {"id": next(self._ids), "user": {"login": OWNER}, "body": body["body"],
                           "html_url": f"{issue['html_url']}#comment", "created_at": "2024-01-02T00:00:00Z"}
                comments.append(comment)
                issue["comments"] = len(comments)
                return comment
        if tail[1] == "lock":
            issue["locked"] = method == "PUT"
            issue["active_lock_reason"] = (body or {}).get("lock_reason") if method == "PUT" else None
            return {}
        raise GitHubAPIError(404, f"Not Found: {method} issues/{'/'.join(tail)}")

    def _labels(self, repo: FakeRepo, method: str, tail: List[str], body: Any) -> Any:
        if not tail:
            if method == "GET":
                return list(repo.labels.values())
            if method == "POST":
                if body["name"].lower() in repo.labels:
                    raise GitHubAPIError(422, "already_exists")
                label = {"name": body["name"], "color": body["color"], "description": body.get("description")}
                repo.labels[body["name"].lower()] = label
                return label
        key = tail[0].lower()
        if key not in repo.labels:
            raise GitHubAPIError(404, "Not Found")
        if method == "PATCH":
            label = repo.labels.pop(key)
            label["name"] = body.get("new_name", label["name"])
            label["color"] = body.get("color", label["color"])
            label["description"] = body.get("description", label["description"])
            repo.labels[label["name"].lower()] = label
            return label
        if method == "DELETE":
            del repo.labels[key]
            for issue in repo.issues.values():
                issue["labels"] = [lab for lab in issue["labels"] if lab["name"].lower() != key]
            return {}
        raise GitHubAPIError(404, f"Not Found: {method} labels/{tail[0]}")

    def _milestones(self, repo: FakeRepo, method: str, tail: List[str], query: Dict[str, Any], body: Any) -> Any:
        if not tail:
            if method == "GET":
                state = query.get("state", "open")
                return [m for m in repo.milestones.values() if state == "all" or m["state"] == state]
            if method == "POST":
                number = len(repo.milestones) + 1
                milestone = {"number": number, "title": body["title"], "state": "open",
                             "description": body.get("description"), "due_on": body.get("due_on"),
                             "open_issues": 0, "closed_issues": 0}
                repo.milestones[number] = milestone
                return milestone
        milestone = repo.milestones.get(int(tail[0]))
        if milestone is None:
            raise GitHubAPIError(404, "Not Found")
        if method == "PATCH":
            milestone.update(body)
            return milestone
        raise GitHubAPIError(404, f"Not Found: {method} milestones/{tail[0]}")

    # -- Pull requests ---------------------------------------------------
    def _pulls(self, repo: FakeRepo, method: str, tail: List[str], query: Dict[str, Any], body: Any) -> Any:
        if not tail:
            if method == "GET":
                items = sorted(repo.pulls.values(), key=lambda p: -p["number"])
                state = query.get("state", "open")
                if state != "all":
                    items = [p for p in items if p["state"] == state]
                if query.get("base"):
                    items = [p for p in items if p["base"]["ref"] == query["base"]]
                if query.get("head"):
                    items = [p for p in items if f"{OWNER}:{p['head']['ref']}" == query["head"]]
                return items
            if method == "POST":
                for key in ("head", "base"):
                    if body[key] not in repo.heads:
                        raise GitHubAPIError(422, f"Validation Failed: {key} branch {body[key]} not found")
                if any(p["state"] == "open" and p["head"]["ref"] == body["head"] and p["base"]["ref"] == body["base"]
                       for p in repo.pulls.values()):
                    raise GitHubAPIError(422, "A pull request already exists")
                return self.add_pr(repo, body["head"], body["base"], body["title"], body=body.get("body", ""),
                                   draft=body.get("draft", False))
        pr = repo.pulls.get(int(tail[0]))
        if pr is None:
            raise GitHubAPIError(404, "Not Found")
        number = pr["number"]
        if len(tail) == 1:
            if method == "GET":
                return pr
            if method == "PATCH":
                for key in ("title", "body", "state"):
                    if key in body:
                        pr[key] = repo.issues[number][key] = body[key]
                if "base" in body:
                    pr["base"] = {"ref": body["base"]}
                return pr
        action = tail[1]
        if action == "files" and method == "GET":
            return self._diff(repo.head(pr["base"]["ref"]), repo.head(pr["head"]["ref"]))
        if action == "reviews":
            if method == "GET":
                return repo.reviews[number]
            if method == "POST":
                for c in body.get("comments", []):
                    if c.get("line") and c["path"] not in repo.head(pr["head"]["ref"]):
                        raise GitHubAPIError(422, "Unprocessable Entity: path not in diff")
                states = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}
                review = {"id": next(self._ids), "user": {"login": OWNER}, "state": states[body["event"]],
                          "body": body.get("body", ""), "comments": body.get("comments", []),
                          "submitted_at": "2024-01-03T00:00:00Z"}
                repo.reviews[number].append(review)
                return review
        if action == "requested_reviewers" and method == "POST":
            pr["requested_reviewers"] += [{"login": u} for u in body.get("reviewers", [])]
            return pr
        if action == "merge" and method == "PUT":
            if pr["merged"]:
                raise GitHubAPIError(405, "Pull Request is not mergeable")
            if pr["mergeable"] is False:
                raise GitHubAPIError(405, "Pull Request is not mergeable")
            repo.head(pr["base"]["ref"]).update(repo.head(pr["head"]["ref"]))
            repo.commits += 1
            sha = f"merge{number}"
            repo.commit_log.append({"sha": sha, "commit": {"message": body.get("commit_title") or f"Merge pull request #{number}"}})
            pr.update(merged=True, state="closed", merged_at="2024-01-04T00:00:00Z", merge_commit_sha=sha)
            repo.issues[number]["state"] = "closed"
            return {"merged": True, "sha": sha}
        raise GitHubAPIError(404, f"Not Found: {method} pulls/{'/'.join(tail)}")

    @staticmethod
    def _diff(old: Dict[str, Content], new: Dict[str, Content]) -> List[Dict[str, Any]]:
        """Changed files between two branch snapshots, shaped like GitHub's compare/files API."""
        files = []
        for path in sorted(set(old) | set(new)):
            before, after = old.get(path), new.get(path)
            if before == after:
                continue
            status = "added" if before is None else "removed" if after is None else "modified"
            entry: Dict[str, Any] = {"filename": path, "status": status, "additions": 0, "deletions": 0}
            if not isinstance(before, bytes) and not isinstance(after, bytes):
                lines = list(difflib.unified_diff((before or "").splitlines(), (after or "").splitlines(), lineterm="", n=3))[2:]
                entry["patch"] = "\n".join(lines)
                entry["additions"] = sum(1 for line in lines if line.startswith("+"))
                entry["deletions"] = sum(1 for line in lines if line.startswith("-"))
            files.append(entry)
        return files

    @staticmethod
    def _commits_between(repo: FakeRepo, base: str, head: str) -> List[Dict[str, Any]]:
        shas = [c["sha"] for c in repo.commit_log]
        start = shas.index(base) + 1 if base in shas else 0
        end = shas.index(head) + 1 if head in shas else len(shas)
        # Two branch names: every logged commit counts as being on the head branch
        return repo.commit_log[start:end]

    # -- Releases --------------------------------------------------------
    def _releases(self, repo: FakeRepo, method: str, tail: List[str], body: Any) -> Any:
        if not tail:
            if method == "GET":
                return sorted(repo.releases.values(), key=lambda r: -r["id"])
            if method == "POST":
                if any(r["tag_name"] == body["tag_name"] for r in repo.releases.values()):
                    raise GitHubAPIError(422, '{"errors":[{"code":"already_exists","field":"tag_name"}]}')
                if body["tag_name"] not in repo.tags:
                    target = body.get("target_commitish") or repo.default_branch
                    repo.tags[body["tag_name"]] = repo.head_sha(target) if target in repo.heads else target
                fields = {k: body[k] for k in ("name", "body", "draft", "prerelease") if k in body}
                if body.get("generate_release_notes"):
                    fields["body"] = (fields.get("body") or "") + "\n**Full Changelog**: generated"
                return self.add_release(repo, body["tag_name"], **fields)
        if tail == ["latest"] and method == "GET":
            published = [r for r in repo.releases.values() if not r["draft"] and not r["prerelease"]]
            if not published:
                raise GitHubAPIError(404, "Not Found")
            return max(published, key=lambda r: r["id"])
        if tail[0] == "tags" and method == "GET":
            tag = "/".join(tail[1:])
            for release in repo.releases.values():
                if release["tag_name"] == tag and not release["draft"]:
                    return release
            raise GitHubAPIError(404, "Not Found")
        release = repo.releases.get(int(tail[0]))
        if release is None:
            raise GitHubAPIError(404, "Not Found")
        if method == "GET" and len(tail) == 1:
            return release
        if method == "PATCH":
            release.update(body)
            return release
        if method == "DELETE":
            del repo.releases[release["id"]]
            return {}
        raise GitHubAPIError(404, f"Not Found: {method} releases/{'/'.join(tail)}")

    # -- Actions ---------------------------------------------------------
    def _workflow(self, repo: FakeRepo, key: str) -> Dict[str, Any]:
        for wf in repo.workflows.values():
            if str(wf["id"]) == key or wf["path"].endswith("/" + key):
                return wf
        raise GitHubAPIError(404, "Not Found")

    def _actions(self, repo: FakeRepo, method: str, tail: List[str], query: Dict[str, Any], body: Any) -> Any:
        if tail == ["workflows"] and method == "GET":
            workflows = [{k: v for k, v in w.items() if k != "dispatch"} for w in repo.workflows.values()]
            return {"total_count": len(workflows), "workflows": workflows}
        if tail[0] == "workflows" and len(tail) == 3:
            wf = self._workflow(repo, tail[1])
            if tail[2] == "runs" and method == "GET":
                return self._filter_runs([r for r in repo.runs.values() if r["workflow_id"] == wf["id"]], query)
            if tail[2] == "dispatches" and method == "POST":
                if not wf.get("dispatch"):
                    raise GitHubAPIError(422, "Workflow does not have 'workflow_dispatch' trigger")
                repo.head(body["ref"])
                repo.dispatches.append({"workflow": wf["path"], **body})
                return {}
        if tail == ["runs"] and method == "GET":
            return self._filter_runs(list(repo.runs.values()), query)
        if tail[0] == "runs" and len(tail) >= 2:
            run = repo.runs.get(int(tail[1]))
            if run is None:
                raise GitHubAPIError(404, "Not Found")
            action = tail[2] if len(tail) > 2 else None
            if action is None and method == "GET":
                return run
            if action == "jobs" and method == "GET":
                return {"total_count": len(repo.jobs[run["id"]]), "jobs": repo.jobs[run["id"]]}
            if action in ("rerun", "rerun-failed-jobs") and method == "POST":
                if run["status"] != "completed":
                    raise GitHubAPIError(403, "This workflow is already running")
                run.update(status="queued", conclusion=None, run_attempt=run["run_attempt"] + 1,
                           rerun=action)
                return {}
            if action == "cancel" and method == "POST":
                if run["status"] == "completed":
                    raise GitHubAPIError(409, "Cannot cancel a workflow run that is completed.")
                run.update(status="completed", conclusion="cancelled")
                return {}
        if tail[0] == "secrets":
            if tail == ["secrets"] and method == "GET":
                secrets = [{"name": n, "created_at": v["created_at"], "updated_at": v["updated_at"]}
                           for n, v in sorted(repo.secrets.items())]
                return {"total_count": len(secrets), "secrets": secrets}
            if tail == ["secrets", "public-key"] and method == "GET":
                return {"key_id": "key-1", "key": base64.b64encode(self.secret_key.public_key.encode()).decode()}
            name = tail[1]
            if method == "PUT":
                if body.get("key_id") != "key-1":
                    raise GitHubAPIError(422, "bad key id")
                repo.secrets[name] = {"encrypted_value": body["encrypted_value"], "created_at": "2024-01-01T00:00:00Z",
                                      "updated_at": "2024-01-02T00:00:00Z"}
                return {}
            if method == "DELETE":
                if name not in repo.secrets:
                    raise GitHubAPIError(404, "Not Found")
                del repo.secrets[name]
                return {}
        raise GitHubAPIError(404, f"Not Found: {method} actions/{'/'.join(tail)}")

    @staticmethod
    def _filter_runs(runs: List[Dict[str, Any]], query: Dict[str, Any]) -> Dict[str, Any]:
        runs = sorted(runs, key=lambda r: -r["id"])
        if query.get("branch"):
            runs = [r for r in runs if r["head_branch"] == query["branch"]]
        status = query.get("status")
        if status:
            runs = [r for r in runs if status in (r["status"], r["conclusion"])]
        return {"total_count": len(runs), "workflow_runs": runs}
