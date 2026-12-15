"""Read regular tracked blobs without checking out, following links or running worktree filters."""

import base64
import fnmatch
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass

from pr_agent.algo.file_filter import filter_ignored_with_status

_REPO = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}"
_LINK = re.compile(
    rf"(?<![\w./@:-])(?:(?:https://)?github\.com/({_REPO})/pull/|({_REPO})#)([1-9][0-9]{{0,9}})(?![\w-])",
    re.IGNORECASE | re.ASCII,
)
_MAX_ENTRIES = 12_000
_MAX_BYTES = 32 * 1024 * 1024
_SKIP_DIRS = {".git", ".hg", ".svn", ".aws", ".ssh", "node_modules", ".venv", "venv", "__pycache__",
              "dist", "build", "target"}
_SECRET = (".env", ".env.*", ".secrets*", "*.pem", "*.key", "*.p12", "id_rsa*", "id_ed25519*", "credentials.json",
           "service-account*.json", ".npmrc", ".pypirc", ".git-credentials", ".netrc")


def related_heads(description, allowed, current, limit, partial):
    if limit <= 0:
        return
    if len(description) > 65536:
        partial.add("description limit")
    seen = set()
    for link in _LINK.finditer(description[:65536]):
        repo = (link[1] or link[2]).lower()
        number = int(link[3])
        if repo not in allowed or (repo, number) == current or (repo, number) in seen:
            continue
        if len(seen) >= min(limit, 2):
            partial.add("related PR limit")
            break
        seen.add((repo, number))
        yield repo, number


def allowed_path(path, excluded):
    parts = path.lower().split("/")
    return (
        len(path) <= 512 and path.isprintable() and "\\" not in path
        and not any(part in _SKIP_DIRS or part in {"", ".", ".."} for part in parts)
        and not any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in _SECRET)
        and not any(fnmatch.fnmatchcase(path, pattern) for pattern in excluded)
    )


@dataclass(frozen=True)
class Blob:
    filename: str
    oid: bytes
    size: int


def _git(root, deadline, *args, data=None, output=subprocess.PIPE, header=None):
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https"}
    if header:
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader", GIT_CONFIG_VALUE_0=header)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return subprocess.run(
        ["git", *args], cwd=root, input=data, stdout=output, stderr=subprocess.DEVNULL,
        env=env, check=True, timeout=remaining,
    ).stdout


def _fetch(root, deadline, provider, repo, ref):
    # Never put the provider's authorization in argv, a remote URL or on disk.
    encoded = base64.b64encode(f"x-access-token:{provider.auth.token}".encode()).decode()
    _git(root, deadline, "-c", "http.followRedirects=false", "fetch", "--depth=1", "--no-tags",
         "--no-recurse-submodules", f"https://github.com/{repo}.git", ref, header=f"Authorization: Basic {encoded}")


def _blobs(root, deadline, excluded, max_file_bytes, partial):
    with tempfile.TemporaryFile() as listing:
        _git(root, deadline, "ls-tree", "-rlz", "FETCH_HEAD", output=listing)
        listing.seek(0)
        records = listing.read(8 * 1024 * 1024).split(b"\0")
        if records.pop() or listing.read(1) or len(records) > _MAX_ENTRIES:
            partial.add("tree limit")
    files = []
    for record in records[:_MAX_ENTRIES]:
        meta, raw_path = record.split(b"\t", 1)
        mode, _, oid, size = meta.split()
        path = os.fsdecode(raw_path)
        if mode not in (b"100644", b"100755") or not allowed_path(path, excluded):
            continue
        if int(size) > max_file_bytes:
            partial.add("oversized file")
            continue
        files.append(Blob(path, oid, int(size)))
    files, complete = filter_ignored_with_status(files)
    if not complete:
        raise ValueError("Incomplete ignore rules")
    return files


def scan_head(provider, repo, ref, excluded, max_file_bytes, audit):
    deadline = time.monotonic() + 30
    with tempfile.TemporaryDirectory(prefix="pr-agent-evidence-") as root:
        _git(root, deadline, "init", "--bare", "--template=")
        _fetch(root, deadline, provider, repo, ref)
        files = _blobs(root, deadline, excluded, max_file_bytes, audit.partial)
        remaining = _MAX_BYTES
        for offset in range(0, len(files), 64):
            batch = files[offset:offset + 64]
            if sum(file.size for file in batch) > remaining:
                audit.partial.add("byte limit")
                break
            data = _git(root, deadline, "cat-file", "--batch", data=b"".join(file.oid + b"\n" for file in batch))
            pos = 0
            for file in batch:
                start = data.index(b"\n", pos) + 1
                pos = start + file.size + 1
                remaining -= file.size
                content = data[start:pos - 1]
                if b"\0" in content:
                    audit.partial.add("binary file")
                    continue
                try:
                    text = content.decode("utf-8")
                except UnicodeDecodeError:
                    audit.partial.add("non-UTF8 file")
                    continue
                if not audit.scan(file.filename, text, deadline):
                    return


def approved_repos(values):
    if not isinstance(values, list):
        return set()
    return {name.lower() for name in values if isinstance(name, str) and re.fullmatch(_REPO, name, re.ASCII)
            and not name.endswith(("/.", "/.."))}
