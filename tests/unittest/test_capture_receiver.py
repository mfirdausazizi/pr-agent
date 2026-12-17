"""Synthetic GitHub deliveries only. No actual GitHub, model, credential or network access."""

import asyncio
import hmac
import json
import os
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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
    assert rows(app.store)[0][3:] == ("failed", None)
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
        assert rows(app.store)[0][3] == "failed"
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
          "changedFiles": 1, "files": page({"path": "item.js", "additions": 1, "deletions": 1}),
          "comments": page(), "commits": page({"commit": {"oid": HEAD}})}
    comparison = {"base_commit": {"sha": BASE}, "merge_base_commit": {"sha": BASE}, "total_commits": 1,
                  "commits": [{"sha": HEAD}], "files": [{"filename": "item.js", "status": "modified",
                                                       "patch": "@@ -1 +1 @@\n-old\n+new"}]}
    sibling = {"head": {"repo": {"id": 2}, "sha": "c" * 40}, "base": {"repo": {"id": 2}}, "updated_at": TIME}
    graph = {"data": {"repository": {"databaseId": 1, "pullRequest": pr}}}
    return pr, comparison, sibling, Mock(side_effect=[graph, comparison, sibling])


def test_snapshot_uses_event_revisions_and_minimizes_data():
    event = receiver.project(delivery(), REPOS, 7, "id", NOW)
    _, _, _, api = fixture()
    result = snapshot.snapshot(event, REPOS, api)
    assert result["related"] == {"org/two#8": "c" * 40}
    assert set(result["patches"]) == {"item.js"} and "user" not in result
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
