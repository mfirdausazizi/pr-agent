"""Read bounded, pinned GitHub evidence; reject incomplete inputs rather than chasing a moving head."""

import json
import re
import time
from datetime import datetime
from http.client import HTTPSConnection
from pathlib import PurePosixPath

import jwt
from cryptography.hazmat.primitives.serialization import load_pem_private_key

QUERY = """
query($owner:String!, $name:String!, $number:Int!) {
  repository(owner:$owner, name:$name) {
    databaseId
    pullRequest(number:$number) {
      baseRefOid headRefOid isDraft state updatedAt changedFiles
      files(first:50) { nodes { path additions deletions } pageInfo { hasNextPage } }
      commits(first:50) { nodes { commit { oid authoredDate committedDate message } } pageInfo { hasNextPage } }
      comments(first:50) { nodes { author { login } createdAt updatedAt body } pageInfo { hasNextPage } }
    }
  }
}
"""


def require(condition):
    if not condition:
        raise ValueError("unavailable or changed snapshot")


def request(path, bearer, data=None):
    conn = HTTPSConnection("api.github.com", timeout=8)
    try:
        headers = {"Authorization": f"Bearer {bearer}", "User-Agent": "isolated-pr-capture",
                   "Accept": "application/vnd.github+json", "Content-Type": "application/json"}
        conn.request("GET" if data is None else "POST", path, None if data is None else json.dumps(data), headers)
        response = conn.getresponse()
        require(response.status in (200, 201))
        raw = response.read(4_000_001)
        require(len(raw) <= 4_000_000)
        return json.loads(raw)
    finally:
        conn.close()


def allowed(path):
    name = PurePosixPath(path)
    if name.is_absolute() or any(part.startswith(".") for part in name.parts):
        return False
    return (name.suffix.lower() in {".py", ".js", ".ts", ".tsx", ".jsx", ".md", ".css", ".sql", ".vue"}
            and not re.search(r"secret|credential|private[_-]?key|auth[_-]?store|token[_-]?store", path, re.IGNORECASE))


def related(event, repos, get):
    refs = {}
    text = event["description"]
    for name in repos:
        if name == event["repository"]:
            continue
        pattern = rf"(?<![\w./-])(?:https://github\.com/)?{re.escape(name)}(?:#|/pull/)([1-9][0-9]{{0,9}})\b"
        for number in re.findall(pattern, text, re.IGNORECASE):
            identifier = f"{name}#{number}"
            if identifier in refs:
                continue
            require(len(refs) < 2)
            item = get(f"/repos/{name}/pulls/{number}")
            head = item["head"]
            require(head["repo"]["id"] == repos[name] and item["base"]["repo"]["id"] == repos[name])
            require(datetime.fromisoformat(item["updated_at"]).timestamp() <= event["received"])
            require(re.fullmatch("[0-9a-f]{40}", head["sha"]))
            refs[identifier] = head["sha"]
    return refs


def snapshot(event, repos, api):
    repo = event["repository"]
    owner, name = repo.split("/")
    variables = {"owner": owner, "name": name, "number": event["number"]}
    graph = api("/graphql", {"query": QUERY, "variables": variables})
    require(not graph.get("errors"))
    repository = graph["data"]["repository"]
    require(repository["databaseId"] == repos[repo])
    pr = repository["pullRequest"]
    require(pr["baseRefOid"] == event["base"] and pr["headRefOid"] == event["head"])
    require(pr["state"] == "OPEN" and not pr["isDraft"] and pr["updatedAt"] == event["updated"])
    for key in ("files", "commits", "comments"):
        require(pr[key]["pageInfo"]["hasNextPage"] is False)
    files = pr["files"]["nodes"]
    require(0 < len(files) == pr["changedFiles"] and all(allowed(f["path"]) for f in files))
    commits = [n["commit"] for n in pr["commits"]["nodes"]]
    comments = pr["comments"]["nodes"]
    require(commits[-1]["oid"] == event["head"])
    require(all(datetime.fromisoformat(c["updatedAt"]).timestamp() <= event["received"] for c in comments))
    comparison = api(f"/repos/{repo}/compare/{event['base']}...{event['head']}")
    require(comparison["base_commit"]["sha"] == event["base"] and comparison["commits"][-1]["sha"] == event["head"])
    require(comparison["total_commits"] == len(commits))
    require({c["sha"] for c in comparison["commits"]} == {c["oid"] for c in commits})
    changes = comparison["files"]
    paths = {f["path"]: (f["additions"], f["deletions"]) for f in files}
    require(len(paths) == len(changes) and set(paths) == {f["filename"] for f in changes})
    patches = {}
    for change in changes:
        require(change["status"] in ("added", "removed", "modified"))
        patch = change["patch"]
        lines = patch.split("\n")
        counts = (sum(line.startswith("+") for line in lines), sum(line.startswith("-") for line in lines))
        require(patch and counts == paths[change["filename"]])
        patches[change["filename"]] = patch
    return {**event, "merge_base": comparison["merge_base_commit"]["sha"], "commits": commits,
            "comments": comments, "patches": patches, "related": related(event, repos, api)}


def collect(repos, installation, app_id, pem):
    private_key = load_pem_private_key(pem, password=None)

    def fetch(event):
        now = int(time.time())
        signed = jwt.encode({"iat": now - 60, "exp": now + 480, "iss": str(app_id)}, private_key, algorithm="RS256")
        permissions = {"contents": "read", "pull_requests": "read"}
        grant = request(f"/app/installations/{installation}/access_tokens", signed,
                        {"repository_ids": list(repos.values()), "permissions": permissions})
        require(permissions.items() <= grant["permissions"].items())
        require(all(scope in (*permissions, "metadata") and mode == "read"
                    for scope, mode in grant["permissions"].items()))
        require({r["id"] for r in grant["repositories"]} == set(repos.values()))
        return snapshot(event, repos, lambda path, data=None: request(path, grant["token"], data))

    return fetch
