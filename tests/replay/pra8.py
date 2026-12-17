"""Synthetic event-time inputs shared by the two isolated PRA-8 reviewer processes."""

import datetime as dt
import json
import subprocess
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace as NS

PRIMARY, SIBLING = "org/primary", "org/sibling"
URL = f"https://github.com/{PRIMARY}/pull/7"
BOT = "historical-agent[bot]"
PATH = "rows.js"
HEAD = "function updateRows(table, rows) { return rows[0].id; }\n"
ANCHOR = "function updateRows(table, rows) { return rows[0]?.id; }\n"
BASE = "function updateRows(table, data) { return data[0]?.id; }\n"
EVENT = dt.datetime(2025, 3, 2, 0, 5, tzinfo=dt.UTC)


def snapshot(count, minutes):
    """Zero new commits denotes an opened PR, not a push with missing history."""
    then = EVENT - dt.timedelta(minutes=minutes)
    commits = [("a" * 40, then.isoformat(), "Earlier change")] if count else []
    for n in range(count or 1):
        at = EVENT - dt.timedelta(minutes=(count or 1) - n)
        commits.append((str(n + 1) * 40, at.isoformat(), f"Event change {n + 1}"))
    return {
        "event": EVENT.isoformat(), "action": "synchronize" if count else "opened",
        "title": "Read first row", "description": "EVENT_DESCRIPTION; see org/sibling#11",
        "base": "b" * 40, "head": commits[-1][0], "commits": commits,
        "comments": [(BOT, (then + dt.timedelta(minutes=1)).isoformat(), "## PR Reviewer Guide 🔍")] if count else [],
        "agent": BOT, "before": ANCHOR if count else BASE, "instructions": "EVENT_GUIDANCE",
        "primary": {PATH: HEAD, "caller.js": "updateRows('PRIMARY_CALL', []);"},
        "related": (SIBLING, "refs/pull/11/head", "c" * 40, {"client.js": "updateRows('SIBLING_CALL', []);"}),
    }


def fingerprint(event):
    return sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()


def freeze_clock(monkeypatch, reviewer, event):
    instant = dt.datetime.fromisoformat(event["event"])

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    # Scope the historical clock to review decisions, not asyncio or evidence deadlines.
    monkeypatch.setattr(reviewer, "datetime", NS(datetime=Clock, timedelta=dt.timedelta, UTC=dt.UTC))


class Provider:
    """Expose snapshot reads only. Retain the pinned GitHub anchor and range logic."""

    # GitHub does not implement the optional structured-output hook.
    publish_structured_review = None

    def __init__(self, event, baseline, reject):
        # Snapshot generation on the host must not load either engine or its settings.
        from pr_agent.algo.types import FilePatchInfo
        from pr_agent.git_providers.github_provider import GithubProvider

        def timestamp(value):
            at = dt.datetime.fromisoformat(value)
            if at > dt.datetime.fromisoformat(event["event"]):
                raise ValueError("future input")
            return at.replace(tzinfo=None) if baseline else at

        self.reject = reject
        self.instructions = event["instructions"]
        self.base_url = "https://api.github.com"
        self.repo_obj = NS(full_name=PRIMARY, default_branch="main")
        files = [NS(filename=PATH)]
        self.commits = [NS(sha=sha, commit=NS(author=NS(date=timestamp(at)), message=msg), files=files,
                           get_files=lambda **kwargs: files) for sha, at, msg in event["commits"]]
        comments = [NS(user=NS(login=author), created_at=timestamp(at), body=body)
                    for author, at, body in event["comments"]]
        self.pr = NS(title=event["title"], body=event["description"], html_url=URL, commits=len(self.commits),
                     head=NS(sha=event["head"], ref="topic"), base=NS(sha=event["base"], ref="main"),
                     get_issue_comments=lambda: comments, get_files=lambda: files, get_commits=lambda: self.commits)
        if self.commits[-1].sha != self.pr.head.sha:
            raise ValueError("head mismatch")
        github = self.github = GithubProvider.__new__(GithubProvider)
        github.pr, github.repo, github.pr_num = self.pr, PRIMARY, 7
        github.pr_commits, github.git_files = [], files
        github._get_repo = lambda: self.repo_obj
        github._deployment_type = lambda: "app"
        github._agent_login = lambda: event["agent"]
        github.base_url_html = "https://github.com"
        github.get_pr_url = self.get_pr_url
        before, after = event["before"], event["primary"][PATH]
        patch = "".join(list(unified_diff(before.splitlines(True), after.splitlines(True)))[2:])
        self.diff_files = [FilePatchInfo(before, after, patch, PATH)]

    def __getattr__(self, name):
        if name.startswith(("publish", "edit", "remove", "delete", "add", "create", "update", "auto_approve",
                            "revoke", "set_", "send", "notify", "submit", "approve", "reply", "react", "resolve",
                            "unresolve", "post", "_publish")):
            return lambda *args, **kwargs: self.reject(name)
        raise AttributeError(name)

    def get_incremental_commits(self, scope):
        self.github.get_incremental_commits(scope)
        self.incremental = scope
        self.previous_review = self.github.previous_review
        for attr in ("unreviewed_files_map", "unreviewed_files_set"):
            if hasattr(self.github, attr):
                setattr(self, attr, getattr(self.github, attr))

    def get_pr_url(self):
        return URL

    def get_pr_identity(self):
        return self.github.get_pr_identity()

    def get_repo_context_identity(self):
        return self.github.get_repo_context_identity()

    def get_repo_context_primary_checkout_spec(self):
        return self.github.get_repo_context_primary_checkout_spec()

    def get_repo_file_content(self, file_path, from_default_branch=False):
        return self.instructions if file_path == "AGENTS.md" else ""

    def get_repo_context_ref(self, from_default_branch=False):
        return self.pr.base.sha if from_default_branch else self.pr.head.sha

    def get_repo_context_local_root(self):
        return None

    def get_sibling_repo(self, name):
        return NS(full_name=name) if name == SIBLING else None

    def get_pr_description(self, **kwargs):
        return self.pr.body, []

    def get_user_description(self):
        return self.pr.body

    def get_commit_messages(self):
        return "\n".join(c.commit.message for c in self.commits)

    def get_files(self):
        return [PATH]

    get_pr_file_paths = get_files

    def get_filtered_diff_file_names(self):
        return []

    def get_diff_files(self):
        return self.diff_files

    def get_num_of_files(self):
        return 1

    def get_languages(self):
        return {"JavaScript": 100}

    def get_pr_branch(self):
        return self.pr.head.ref

    def is_supported(self, capability):
        return False

    def get_line_link(self, *args, **kwargs):
        return URL


def mirror(monkeypatch, event, baseline, missing):
    """Materialize only the exact event's two trees; never consult a remote or current ref."""
    sibling, ref, sha, files = event["related"]
    primary_ref = "refs/pull/7/head" if baseline else event["head"]
    sources = {(PRIMARY, primary_ref): (event["head"], event["primary"]), (sibling, ref): (sha, files)}
    fetched = []

    def fetch(root, repo, requested):
        def git(*args, data=None):
            return subprocess.run(["git", *args], cwd=root, input=data, capture_output=True, check=True,
                                  timeout=5).stdout.strip()

        revision, tree = sources[repo, requested]
        fetched.append((repo, requested, revision))
        if missing == repo:
            raise FileNotFoundError(revision)
        rows = []
        for path, source in tree.items():
            oid = git("hash-object", "-w", "--stdin", data=source.encode()).decode()
            rows.append(f"100644 blob {oid}\t{path}\n")
        tree_id = git("mktree", data="".join(rows).encode())
        if baseline:
            git("read-tree", "--reset", "-u", tree_id.decode())
        else:
            Path(root, "FETCH_HEAD").write_bytes(tree_id + b"\n")

    if baseline:
        from pr_agent.algo.repo_context.workspace import RepoWorkspaceManager

        def local_fetch(self, provider, cwd, url, requested):
            fetch(cwd, url.removeprefix("https://github.com/").removesuffix(".git"), requested)

        # read-tree populated the index and worktree without creating a commit.
        def local_git(self, command, *, cwd):
            if command == ["git", "checkout", "--detach", "FETCH_HEAD"]:
                return
            if command != ["git", "init"]:
                raise ValueError("unexpected workspace command")
            subprocess.run(command, cwd=cwd, capture_output=True, check=True, timeout=5)

        monkeypatch.setattr(RepoWorkspaceManager, "_fetch_ref", local_fetch)
        monkeypatch.setattr(RepoWorkspaceManager, "_run_git", local_git)
    else:
        from pr_agent.algo.repo_evidence import workspace

        monkeypatch.setattr(workspace, "_fetch", lambda root, deadline, provider, repo, ref: fetch(root, repo, ref))
    return fetched
