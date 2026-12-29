"""Synthetic GitHub deliveries only. No actual GitHub, model, credential or network access."""

import asyncio
import hmac
import json
import os
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPResponse
from io import BytesIO
from socket import EAI_AGAIN, gaierror
from ssl import SSLCertVerificationError
from unittest.mock import Mock

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from capture import receiver, snapshot

NOW = 1735689600
TIME = "2025-01-01T00:00:00Z"
REPOS = {"org/one": 1, "org/two": 2, "org/three": 3}
BASE, HEAD = "a" * 40, "b" * 40


def delivery(number=1):
    repo = {"full_name": "org/one", "id": 1}
    pr = {"number": number, "head": {"sha": HEAD, "repo": repo}, "base": {"sha": BASE, "repo": repo},
          "title": "synthetic private title", "body": "also org/two#8", "user": {"type": "User"},
          "state": "open", "updated_at": TIME, "draft": False}
    return {"installation": {"id": 7}, "action": "opened", "repository": repo, "number": number, "pull_request": pr}


def signed(secret, payload):
    data = receiver.encode(payload)
    return {b"x-github-event": b"pull_request", b"x-github-delivery": str(uuid.uuid4()).encode(),
            b"x-hub-signature-256": b"sha256=" + hmac.digest(secret, data, "sha256").hex().encode()}, data


@pytest.fixture
def app(tmp_path):
    return receiver.Receiver(receiver.Store(tmp_path / "test.db", os.urandom(32)), os.urandom(32), REPOS, 7,
                             Mock(side_effect=RuntimeError("synthetic failure")), NOW + 600)


def rows(store):
    with closing(sqlite3.connect(store.path)) as db:
        return db.execute("SELECT pr,delivery,expires,state,sealed FROM samples").fetchall()


async def test_signed_admission_and_size_limit(app, monkeypatch):
    monkeypatch.setattr(receiver.time, "time", lambda: NOW)
    headers, body = signed(app.secret, delivery())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        assert (await client.post("/capture", content=body)).status_code == 401
        assert (await client.post("/capture", headers=headers, content=body + b" ")).status_code == 401
        assert (await client.post("/capture", content=b"x" * (receiver.BODY_LIMIT + 1))).status_code == 413
        assert (await client.get("/capture")).status_code == 404
        assert not rows(app.store)
        assert (await client.post("/capture", headers=headers, content=body)).status_code == 202
        assert (await client.post("/capture", headers=headers, content=body)).status_code == 204
    assert len(rows(app.store)) == 1
    app.fetch.assert_not_called()


@pytest.mark.parametrize("change", ["draft", "action", "bot", "fork", "old", "installation", "repo", "closed"])
def test_skip_unapproved_delivery(app, change):
    body = delivery()
    pr = body["pull_request"]
    if change == "draft":
        pr["draft"] = True
    elif change == "action":
        body["action"] = "synchronize"
    elif change == "bot":
        pr["user"]["type"] = "Bot"
    elif change == "fork":
        pr["head"]["repo"] = {"id": 55}
    elif change == "old":
        pr["updated_at"] = "2024-01-01T00:00:00Z"
    elif change == "installation":
        body["installation"]["id"] = 9
    elif change == "repo":
        body["repository"]["id"] = 123
    else:
        pr["state"] = "closed"
    assert app.accept(*signed(app.secret, body), NOW) == 204
    assert not rows(app.store)


def test_expanded_cohort_preserves_previous_slots_and_expiry(tmp_path, monkeypatch):
    path = tmp_path / "existing.db"
    key = os.urandom(32)
    monkeypatch.delenv("CAPTURE_LIMIT", raising=False)
    store = receiver.Store(path, key)

    def admit(n):
        return store.admit(receiver.project(delivery(n), REPOS, 7, str(uuid.uuid4()), NOW))

    for n in range(1, 6):
        assert admit(n)
        fetch = Mock(return_value={}) if n <= 2 else Mock(side_effect=RuntimeError())
        assert store.process_one(fetch, NOW)
    assert not admit(6)
    original = rows(store)
    monkeypatch.setenv("CAPTURE_LIMIT", "10")
    store = receiver.Store(path, key)
    assert not admit(1)
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(admit, range(6, 14))) == 5
    assert set(original) <= set(rows(store))
    store = receiver.Store(path, key)
    assert len(rows(store)) == 10 and not admit(14)
    store.purge(NOW + receiver.RETENTION)
    assert not admit(15)


@pytest.mark.parametrize("limit", ["0", "11", "invalid"])
def test_invalid_capture_limit_fails_closed(tmp_path, monkeypatch, limit):
    monkeypatch.setenv("CAPTURE_LIMIT", limit)
    with pytest.raises(ValueError, match="capture limit"):
        receiver.Store(tmp_path / "invalid.db", os.urandom(32))


def test_concurrent_cap_restart_and_expiry(tmp_path):
    path = tmp_path / "cap.db"
    key = os.urandom(32)
    store = receiver.Store(path, key)

    def accept(n):
        return store.admit(receiver.project(delivery(n), REPOS, 7, str(uuid.uuid4()), NOW))

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(accept, [1, 1, 2, 3, 4, 5, 6, 7])) == 5
    with pytest.raises(ValueError, match="key mismatch"):
        receiver.Store(path, os.urandom(32))
    store = receiver.Store(path, key)
    assert not accept(8)
    assert store.process_one(lambda event: {**event, "patch": "synthetic private source"}, NOW)
    assert b"synthetic private" not in path.read_bytes()
    store.purge(NOW + receiver.RETENTION - 1)
    row, = [r for r in rows(store) if r[3] == "complete"]
    pr, _, expires, _, blob = row
    clear = AESGCM(key).decrypt(blob[:12], blob[12:], pr + f"{expires}:complete".encode())
    assert json.loads(clear)["patch"] == "synthetic private source"
    store.purge(NOW + receiver.RETENTION)
    assert all(r[1:] == (None, None, "expired", None) for r in rows(store))
    assert not accept(9) and not store.process_one(Mock(), NOW + receiver.RETENTION)


def test_provider_failure_is_terminal_not_a_clean_capture(app, capsys):
    message = signed(app.secret, delivery())
    assert app.accept(*message, NOW + 600) == 503
    assert app.accept(*message, NOW) == 202
    assert app.store.process_one(app.fetch, NOW)
    assert rows(app.store)[0][3:] == ("failed:internal", None)
    assert not app.store.process_one(app.fetch, NOW)
    assert app.accept(*message, NOW) == 204
    assert "synthetic" not in str(capsys.readouterr())


async def test_disabled_boot(monkeypatch):
    monkeypatch.delenv("CAPTURE_ENABLED", raising=False)
    disabled = receiver.configured()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=disabled), base_url="http://fixture") as client:
        assert (await client.get("/health")).status_code == 200
        assert (await client.post("/capture")).status_code == 503
    assert disabled.store is None


def test_failed_record_does_not_leave_old_ciphertext(tmp_path, monkeypatch):
    connect = sqlite3.connect

    def insecure_default(path):
        db = connect(path)
        db.execute("PRAGMA secure_delete=OFF")
        return db

    monkeypatch.setattr(sqlite3, "connect", insecure_default)
    store = receiver.Store(tmp_path / "erase.db", os.urandom(32))
    item = receiver.project(delivery(), REPOS, 7, "test", NOW)
    item["description"] = "x" * 16_384
    store.admit(item)
    pending = rows(store)[0][-1][8192:8256]
    assert pending in store.path.read_bytes()
    assert store.process_one(Mock(side_effect=ValueError()), NOW)
    store.purge(NOW + receiver.RETENTION)
    assert pending not in store.path.read_bytes()


async def test_before_cutoff_reservation_is_processed_after_close(app, monkeypatch):
    assert app.accept(*signed(app.secret, delivery()), NOW + 599) == 202
    monkeypatch.setattr(receiver.time, "time", lambda: NOW + 601)
    task = asyncio.create_task(app.worker())
    try:
        for _ in range(20):
            if rows(app.store)[0][3] != "pending":
                break
            await asyncio.sleep(0.01)
        assert rows(app.store)[0][3] == "failed:internal"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("mismatch", ["repo", "permission", "write", "missing"])
def test_grant_must_match_read_only_scope(monkeypatch, mismatch):
    permissions = {"pull_requests": "read", "contents": "read", "metadata": "read"}
    ids = [1, 2, 3]
    if mismatch == "repo":
        ids.append(4)
    elif mismatch == "permission":
        permissions["issues"] = "read"
    elif mismatch == "write":
        permissions["contents"] = "write"
    else:
        del permissions["contents"]
    request = Mock(return_value={"repositories": [{"id": rid} for rid in ids], "permissions": permissions})
    monkeypatch.setattr(snapshot, "request", request)
    monkeypatch.setattr(snapshot, "load_pem_private_key", Mock())
    monkeypatch.setattr(snapshot.jwt, "encode", Mock())
    with pytest.raises(ValueError):
        snapshot.collect(REPOS, 7, 8, b"")({})
    request.assert_called_once()
    assert request.call_args.args[2] == {"repository_ids": [1, 2, 3],
                                         "permissions": {"contents": "read", "pull_requests": "read"}}


def fixture():
    def page(*items):
        return {"pageInfo": {"hasNextPage": False}, "nodes": list(items)}

    pr = {"baseRefOid": BASE, "headRefOid": HEAD, "state": "OPEN", "isDraft": False, "updatedAt": TIME,
          "changedFiles": 1, "files": page({"path": "item.js", "changeType": "MODIFIED",
                                            "additions": 1, "deletions": 1}),
          "comments": page(), "commits": page({"commit": {"oid": HEAD}})}
    comparison = {"base_commit": {"sha": BASE}, "merge_base_commit": {"sha": BASE}, "total_commits": 1,
                  "commits": [{"sha": HEAD}], "files": [{"filename": "item.js", "status": "modified",
                                                         "patch": "@@ -1 +1 @@\n-old\n+new"}]}
    sibling = {"head": {"repo": {"id": 2}, "sha": "c" * 40}, "base": {"repo": {"id": 2}}, "updated_at": TIME}
    graph = {"data": {"repository": {"databaseId": 1, "pullRequest": pr}}}
    return pr, comparison, sibling, Mock(side_effect=[graph, comparison, sibling])


def test_mixed_files_are_partial_and_expire_without_refilling(app):
    pr, comparison, _, api = fixture()
    pr["changedFiles"] = 2
    pr["files"]["nodes"].append({"path": "settings.json", "changeType": "ADDED", "additions": 1, "deletions": 0})
    comparison["files"].append({"filename": "settings.json", "status": "added", "patch": "+excluded-value"})
    assert app.accept(*signed(app.secret, delivery()), NOW) == 202
    assert app.store.process_one(lambda event: snapshot.snapshot(event, REPOS, api), NOW)
    (pr_id, _, expiry, state, blob), = rows(app.store)
    assert state == "partial"
    clear = app.store.cipher.decrypt(blob[:12], blob[12:], pr_id + f"{expiry}:partial".encode())
    assert b"excluded-value" not in clear and b"settings.json" not in clear
    assert json.loads(clear)["coverage"] == {"total": 2, "omitted": 1}
    assert set(json.loads(clear)["patches"]) == {"item.js"}
    app.store.purge(expiry)
    assert rows(app.store)[0][1:] == (None, None, "expired", None)


@pytest.mark.parametrize(("path", "code"), [("tests/test_secret.py", "restricted_path"),
                                            (".hidden/item.json", "restricted_path"),
                                            ("settings.json", "unsupported_only")])
def test_path_rejection_is_coded_before_compare(app, path, code):
    pr, _, _, api = fixture()
    pr["files"]["nodes"][0]["path"] = path
    assert app.accept(*signed(app.secret, delivery()), NOW) == 202
    assert app.store.process_one(lambda event: snapshot.snapshot(event, REPOS, api), NOW)
    assert rows(app.store)[0][3:] == ("failed:" + code, None)
    assert api.call_count == 1
    app.store.purge(NOW + receiver.RETENTION)
    assert rows(app.store)[0][3] == "expired"


@pytest.mark.parametrize(("path", "kind"), [("private.pem", "ADDED"), ("tests/test_secret.py", "MODIFIED"),
                                            ("public.json", "RENAMED"), (".env", "ADDED"),
                                            ("keys/id_rsa", "MODIFIED"), ("id_ed25519", "ADDED"),
                                            ("client.ppk", "ADDED")])
def test_mixed_restricted_files_stop_before_compare(path, kind):
    pr, _, _, api = fixture()
    pr["changedFiles"] = 2
    pr["files"]["nodes"].append({"path": path, "changeType": kind, "additions": 1, "deletions": 0})
    with pytest.raises(ValueError, match="restricted_path|change_type"):
        snapshot.snapshot(receiver.project(delivery(), REPOS, 7, "id", NOW), REPOS, api)
    assert api.call_count == 1


def test_signed_event_tolerates_small_clock_skew():
    event = receiver.project(delivery(), REPOS, 7, "id", NOW - 1)
    _, _, sibling, api = fixture()
    sibling["updated_at"] = "2024-12-31T23:59:58Z"
    assert snapshot.snapshot(event, REPOS, api)["updated"] == TIME


def test_later_bot_comment_does_not_change_event_inputs():
    payload = delivery()
    payload["pull_request"]["comments"] = 1
    event = receiver.project(payload, REPOS, 7, "id", NOW + 3)
    pr, _, _, api = fixture()
    pr["updatedAt"] = "2025-01-01T00:00:05Z"
    original = {"createdAt": TIME, "updatedAt": TIME, "body": "original"}
    later = {"createdAt": "2025-01-01T00:00:02Z", "updatedAt": pr["updatedAt"], "body": "late"}
    pr["comments"]["nodes"] = [original, later]
    result = snapshot.snapshot(event, REPOS, api)
    assert result["comments"] == [original] and result["updated"] == TIME
    assert result["description"] == payload["pull_request"]["body"]


@pytest.mark.parametrize("case", ["edited", "deleted", "base", "head", "closed", "draft", "stale", "missing_count"])
def test_metadata_tolerance_never_accepts_changed_inputs(case):
    payload = delivery()
    if case != "missing_count":
        payload["pull_request"]["comments"] = int(case in ("edited", "deleted"))
    event = receiver.project(payload, REPOS, 7, "id", NOW + 3)
    pr, _, _, api = fixture()
    pr["updatedAt"] = "2025-01-01T00:00:05Z"
    if case == "edited":
        pr["comments"]["nodes"] = [{"createdAt": TIME, "updatedAt": "2025-01-01T00:00:01Z"}]
    elif case in ("base", "head"):
        pr[case + "RefOid"] = "d" * 40
    elif case == "closed":
        pr["state"] = "CLOSED"
    elif case == "draft":
        pr["isDraft"] = True
    elif case == "stale":
        pr["updatedAt"] = "2024-12-31T23:59:59Z"
    with pytest.raises(ValueError):
        snapshot.snapshot(event, REPOS, api)
    assert api.call_count == 1


@pytest.mark.parametrize(("first", "retry"), [(502, True), (503, True), (504, True), (403, False), (429, False)])
def test_github_retry_is_bounded_and_closes_connections(monkeypatch, first, retry):
    connection = Mock()
    responses = [Mock(status=status, length=0, read=Mock(return_value=b'{}'), getheader=Mock(return_value=None))
                 for status in (first, 200)]
    connection.return_value.getresponse.side_effect = responses
    monkeypatch.setattr(snapshot, "HTTPSConnection", connection)
    monkeypatch.setattr(snapshot.time, "sleep", Mock())
    if retry:
        assert snapshot.request("/graphql", "synthetic", {"query": "query {}"}) == {}
    else:
        with pytest.raises(ValueError):
            snapshot.request("/graphql", "synthetic", {})
    assert connection.call_count == connection.return_value.close.call_count == (2 if retry else 1)


@pytest.mark.parametrize("first", ["dns", "short_read"])
def test_transient_transport_error_recovers_once(monkeypatch, first):
    def response(body):
        stream = BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n" + body)
        result = HTTPResponse(Mock(makefile=Mock(return_value=stream)))
        result.begin()
        return result

    connection = Mock()
    failure = gaierror(EAI_AGAIN, "temporary") if first == "dns" else response(b"{}")
    connection.return_value.getresponse.side_effect = [failure, response(b"[42]")]
    monkeypatch.setattr(snapshot, "HTTPSConnection", connection)
    monkeypatch.setattr(snapshot.time, "sleep", Mock())
    assert snapshot.request("/repos/test", "synthetic") == [42]
    assert connection.return_value.close.call_count == 2


@pytest.mark.parametrize(("path", "backoff"), [("/app/installations/7/access_tokens", None), ("/graphql", "30")])
def test_no_replay_of_token_or_retry_after(monkeypatch, path, backoff):
    connection = Mock()
    connection.return_value.getresponse.return_value = Mock(status=503, getheader=Mock(return_value=backoff))
    monkeypatch.setattr(snapshot, "HTTPSConnection", connection)
    with pytest.raises(ValueError):
        snapshot.request(path, "synthetic", {})
    assert connection.call_count == 1


def test_certificate_failure_is_terminal(monkeypatch):
    connection = Mock()
    connection.return_value.request.side_effect = SSLCertVerificationError("private provider details")
    monkeypatch.setattr(snapshot, "HTTPSConnection", connection)
    with pytest.raises(snapshot.Rejected, match="^tls_certificate$"):
        snapshot.request("/repos/test", "synthetic")
    assert connection.call_count == connection.return_value.close.call_count == 1


def test_exhausted_timeout_is_sanitized_and_does_not_repeat_delivery(app, monkeypatch):
    connection = Mock()
    connection.return_value.getresponse.side_effect = TimeoutError("private provider details")
    monkeypatch.setattr(snapshot, "HTTPSConnection", connection)
    monkeypatch.setattr(snapshot.time, "sleep", Mock())
    message = signed(app.secret, delivery())
    assert app.accept(*message, NOW) == 202
    assert app.store.process_one(lambda _: snapshot.request("/repos/test", "synthetic"), NOW)
    assert connection.call_count == 2
    assert rows(app.store)[0][3:] == ("failed:timeout", None)
    assert app.accept(*message, NOW) == 204
    assert not app.store.process_one(app.fetch, NOW)


def test_snapshot_uses_event_revisions_and_minimizes_data():
    event = receiver.project(delivery(), REPOS, 7, "id", NOW)
    _, _, _, api = fixture()
    result = snapshot.snapshot(event, REPOS, api)
    assert result["related"] == {"org/two#8": "c" * 40}
    assert set(result["patches"]) == {"item.js"} and "user" not in result
    assert result["coverage"] == {"total": 1, "omitted": 0}
    assert [c.args[0] for c in api.call_args_list] == [
        "/graphql", f"/repos/org/one/compare/{BASE}...{HEAD}", "/repos/org/two/pulls/8",
    ]


@pytest.mark.parametrize("case", ["drift", "truncated", "sensitive", "missing", "partial", "future", "moved"])
def test_refuse_unfaithful_snapshot(case):
    pr, comparison, sibling, api = fixture()
    if case == "drift":
        pr["headRefOid"] = BASE
    elif case == "truncated":
        pr["comments"]["pageInfo"]["hasNextPage"] = True
    elif case == "sensitive":
        pr["files"]["nodes"][0]["path"] = ".private/file.js"
    elif case == "missing":
        comparison["files"] = []
    elif case == "partial":
        comparison["files"][0]["patch"] = "@@ -1 +1 @@\n-old"
    elif case == "future":
        sibling["updated_at"] = "2025-01-01T00:01:00Z"
    else:
        sibling["head"]["repo"]["id"] = 88
    with pytest.raises(ValueError):
        snapshot.snapshot(receiver.project(delivery(), REPOS, 7, "id", NOW), REPOS, api)
    if case in ("drift", "truncated", "sensitive"):
        assert api.call_count == 1
