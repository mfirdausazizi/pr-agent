"""Read bounded, pinned GitHub evidence; reject incomplete inputs rather than chasing a moving head."""

import json
import re
import time
from datetime import datetime
from http.client import HTTPSConnection, IncompleteRead
from pathlib import PurePosixPath
from ssl import SSLCertVerificationError

import jwt
from cryptography.hazmat.primitives.serialization import load_pem_private_key

QUERY = """
query($owner:String!, $name:String!, $number:Int!) {
  repository(owner:$owner, name:$name) {
    databaseId
    pullRequest(number:$number) {
      baseRefOid headRefOid isDraft state updatedAt changedFiles
      files(first:50) { nodes { path changeType additions deletions } pageInfo { hasNextPage } }
      commits(first:50) { nodes { commit { oid authoredDate committedDate message } } pageInfo { hasNextPage } }
      comments(first:50) { nodes { author { login } createdAt updatedAt body } pageInfo { hasNextPage } }
    }
  }
}
"""


class Rejected(ValueError):
    """Only static reason codes may cross the storage boundary."""

    codes = frozenset(
        "invalid_snapshot timeout connection tls_certificate upstream_5xx access_denied backoff http_error "
        "response_limit restricted_path related_limit related_scope related_drift timestamp_drift "
        "unknown_history comment_drift "
        "graphql_error repository_scope revision_drift state_drift page_limit file_inventory unsupported_only "
        "commit_inventory change_type missing_patch patch_counts grant_scope".split()
    )

    def __init__(self, code):
        self.code = code if code in self.codes else "internal"
        super().__init__(self.code)


def require(condition, code="invalid_snapshot"):
    if not condition:
        raise Rejected(code)


def request(path, bearer, data=None):
    # Only GET and our GraphQL query are repeatable; never replay token creation.
    repeatable = data is None or path == "/graphql"
    for attempt in range(2):
        try:
            return _request_once(path, bearer, data)
        except TimeoutError:
            code = "timeout"
        except SSLCertVerificationError:
            raise Rejected("tls_certificate") from None
        except (OSError, IncompleteRead):
            code = "connection"
        except Rejected as exc:
            if exc.code != "upstream_5xx":
                raise
            code = "upstream_5xx"
        if attempt or not repeatable:
            raise Rejected(code)
        time.sleep(0.25)


def _request_once(path, bearer, data):
    conn = HTTPSConnection("api.github.com", timeout=8)
    try:
        headers = {"Authorization": f"Bearer {bearer}", "User-Agent": "isolated-pr-capture",
                   "Accept": "application/vnd.github+json", "Content-Type": "application/json"}
        conn.request("GET" if data is None else "POST", path, None if data is None else json.dumps(data), headers)
        response = conn.getresponse()
        if response.status not in (200, 201):
            require(response.status != 429 and response.getheader("Retry-After") is None, "backoff")
            require(response.status not in (401, 403), "access_denied")
            require(response.status not in (500, 502, 503, 504), "upstream_5xx")
            raise Rejected("http_error")
        raw = response.read(4_000_001)
        require(len(raw) <= 4_000_000, "response_limit")
        # Bounded HTTPResponse.read can return early without raising on a short Content-Length body.
        if response.length:
            raise IncompleteRead(b"", response.length)
        return json.loads(raw)
    finally:
        conn.close()


def supported(path):
    name = PurePosixPath(path)
    require(
        not name.is_absolute() and not any(part.startswith(".") for part in name.parts)
        and not re.search(r"secret|credential|private[_-]?key|auth[_-]?store|token[_-]?store|"
                          r"(?:^|/)id_(?:rsa|dsa|ed25519|ecdsa)|"
                          r"\.(?:env|pem|key|ppk|p12|pfx|jks|keystore)(?:\.|$)", path, re.IGNORECASE),
        "restricted_path",
    )
    return name.suffix.lower() in {".py", ".js", ".ts", ".tsx", ".jsx", ".md", ".css", ".sql", ".vue"}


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
            require(len(refs) < 2, "related_limit")
            item = get(f"/repos/{name}/pulls/{number}")
            head = item["head"]
            require(head["repo"]["id"] == repos[name] and item["base"]["repo"]["id"] == repos[name], "related_scope")
            require(datetime.fromisoformat(item["updated_at"]).timestamp() <= event["received"], "related_drift")
            require(re.fullmatch("[0-9a-f]{40}", head["sha"]))
            refs[identifier] = head["sha"]
    return refs


def event_comments(event, pr):
    # The signed webhook owns the title/body and comment count; live updatedAt also moves on labels and bots.
    cutoff = datetime.fromisoformat(event["updated"])
    expected = event.get("comment_count")
    current = datetime.fromisoformat(pr["updatedAt"])
    require(current >= cutoff, "timestamp_drift")
    require(current == cutoff or expected is not None, "unknown_history")
    comments = []
    for comment in pr["comments"]["nodes"]:
        if datetime.fromisoformat(comment["createdAt"]) > cutoff:
            continue
        require(datetime.fromisoformat(comment["updatedAt"]) <= cutoff, "comment_drift")
        comments.append(comment)
    require(expected is None or len(comments) == expected, "comment_drift")
    return comments


def snapshot(event, repos, api):
    repo = event["repository"]
    owner, name = repo.split("/")
    variables = {"owner": owner, "name": name, "number": event["number"]}
    graph = api("/graphql", {"query": QUERY, "variables": variables})
    require(not graph.get("errors"), "graphql_error")
    repository = graph["data"]["repository"]
    require(repository["databaseId"] == repos[repo], "repository_scope")
    pr = repository["pullRequest"]
    require(pr["baseRefOid"] == event["base"] and pr["headRefOid"] == event["head"], "revision_drift")
    require(pr["state"] == "OPEN" and pr["isDraft"] is False, "state_drift")
    for key in ("files", "commits", "comments"):
        require(pr[key]["pageInfo"]["hasNextPage"] is False, "page_limit")
    files = pr["files"]["nodes"]
    require(0 < len(files) == pr["changedFiles"], "file_inventory")
    # A renamed or copied file may hide a restricted source path from the GraphQL listing.
    require(all(f["changeType"] in ("ADDED", "DELETED", "MODIFIED") for f in files), "change_type")
    included = {f["path"] for f in files if supported(f["path"])}
    require(included, "unsupported_only")
    commits = [n["commit"] for n in pr["commits"]["nodes"]]
    require(commits and commits[-1]["oid"] == event["head"], "revision_drift")
    comments = event_comments(event, pr)
    comparison = api(f"/repos/{repo}/compare/{event['base']}...{event['head']}")
    require(comparison["base_commit"]["sha"] == event["base"] and comparison["commits"][-1]["sha"] == event["head"],
            "revision_drift")
    require(comparison["total_commits"] == len(commits)
            and {c["sha"] for c in comparison["commits"]} == {c["oid"] for c in commits}, "commit_inventory")
    changes = comparison["files"]
    paths = {f["path"]: (f["additions"], f["deletions"]) for f in files}
    require(len(files) == len(paths) == len(changes) and set(paths) == {f["filename"] for f in changes},
            "file_inventory")
    patches = {}
    for change in changes:
        require(change["status"] in ("added", "removed", "modified"), "change_type")
        if change["filename"] not in included:
            continue
        patch = change.get("patch")
        require(isinstance(patch, str) and patch, "missing_patch")
        lines = patch.split("\n")
        counts = (sum(line.startswith("+") for line in lines), sum(line.startswith("-") for line in lines))
        require(counts == paths[change["filename"]], "patch_counts")
        patches[change["filename"]] = patch
    return {**event, "merge_base": comparison["merge_base_commit"]["sha"], "commits": commits,
            "comments": comments, "patches": patches, "related": related(event, repos, api),
            "coverage": {"total": len(files), "omitted": len(files) - len(patches)}}


def collect(repos, installation, app_id, pem):
    private_key = load_pem_private_key(pem, password=None)

    def fetch(event):
        now = int(time.time())
        signed = jwt.encode({"iat": now - 60, "exp": now + 480, "iss": str(app_id)}, private_key, algorithm="RS256")
        permissions = {"contents": "read", "pull_requests": "read"}
        grant = request(f"/app/installations/{installation}/access_tokens", signed,
                        {"repository_ids": list(repos.values()), "permissions": permissions})
        require(permissions.items() <= grant["permissions"].items(), "grant_scope")
        require(all(scope in (*permissions, "metadata") and mode == "read"
                    for scope, mode in grant["permissions"].items()), "grant_scope")
        require({r["id"] for r in grant["repositories"]} == set(repos.values()), "grant_scope")
        return snapshot(event, repos, lambda path, data=None: request(path, grant["token"], data))

    return fetch
