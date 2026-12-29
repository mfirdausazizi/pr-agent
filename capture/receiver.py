"""Single-process, capture-only webhook service. No PR-Agent or model imports."""

import asyncio
import base64
import hmac
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from capture.snapshot import Rejected, collect

RETENTION = 7 * 86400
BODY_LIMIT = 1024 * 1024


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def event_time(value):
    return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())


def project(payload, repos, installation, delivery, now):
    action = payload["action"]
    if action not in ("opened", "reopened", "ready_for_review"):
        return None
    repo, pr = payload["repository"], payload["pull_request"]
    name, number = repo["full_name"], payload["number"]
    if (name not in repos or repos[name] != repo["id"] or payload["installation"]["id"] != installation
            or pr["draft"] is not False or pr["state"] != "open" or pr["user"]["type"] != "User"
            or type(number) is not int or number <= 0 or pr["number"] != number):
        return None
    for side in ("base", "head"):
        if (pr[side]["repo"]["id"] != repo["id"] or pr[side]["repo"]["full_name"] != name
                or not re.fullmatch("[0-9a-f]{40}", pr[side]["sha"])):
            return None
    if abs(now - event_time(pr["updated_at"])) > 600:
        return None
    count = pr.get("comments")
    if count is not None and (type(count) is not int or count < 0):
        raise ValueError("invalid comment count")
    return {"delivery": delivery, "received": now, "updated": pr["updated_at"], "action": action,
            "comment_count": count,
            "repository": name, "number": number, "base": pr["base"]["sha"], "head": pr["head"]["sha"],
            "title": pr["title"], "description": pr["body"] or ""}


class Store:
    """Serialize admission, including pending/failed cases. Expiry never refills a slot."""

    def __init__(self, path, key):
        limit = os.getenv("CAPTURE_LIMIT", "5")
        if limit not in ("5", "10"):
            raise ValueError("invalid capture limit")
        self.limit = int(limit)
        self.path = path
        self.cipher = AESGCM(key)
        self.index_key = hmac.digest(key, b"capture index", "sha256")
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS samples (pr BLOB PRIMARY KEY, delivery BLOB UNIQUE, "
                       "expires INTEGER, state TEXT, sealed BLOB)")
            db.execute("CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY, tag BLOB)")
            tag = hmac.digest(self.index_key, b"key check", "sha256")
            with db:
                db.execute("INSERT OR IGNORE INTO identity VALUES (1,?)", (tag,))
                if db.execute("SELECT tag FROM identity WHERE id=1").fetchone()[0] != tag:
                    raise ValueError("storage key mismatch")

    def connect(self):
        db = sqlite3.connect(self.path)
        # Pending ciphertext is freed during completion or failure, not just at expiry.
        db.execute("PRAGMA secure_delete=ON")
        return closing(db)

    def seal(self, event, pr, expires, state):
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, encode(event), pr + f"{expires}:{state}".encode())

    def admit(self, event):
        pr = hmac.digest(self.index_key, encode([event["repository"], event["number"]]), "sha256")
        delivery = hmac.digest(self.index_key, event["delivery"].encode(), "sha256")
        expires = event["received"] + RETENTION
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT pr FROM samples WHERE delivery=?", (delivery,)).fetchone()
            if previous and previous[0] != pr:
                raise ValueError("conflicting delivery")
            if db.execute("SELECT count(*) FROM samples").fetchone()[0] >= self.limit:
                return False
            sealed = self.seal(event, pr, expires, "pending")
            return db.execute("INSERT OR IGNORE INTO samples VALUES (?,?,?,?,?)",
                              (pr, delivery, expires, "pending", sealed)).rowcount == 1

    def purge(self, now):
        with self.connect() as db, db:
            # Keep only a slot count, including across restarts.
            db.execute("UPDATE samples SET pr=randomblob(32),delivery=NULL,expires=NULL,sealed=NULL,state='expired' "
                       "WHERE expires<=?", (now,))

    def process_one(self, fetch, now):
        with self.connect() as db:
            row = db.execute("SELECT pr,expires,sealed FROM samples WHERE state='pending' AND expires>? "
                             "ORDER BY expires LIMIT 1", (now,)).fetchone()
        if not row:
            return False
        pr, expires, sealed = row
        try:
            event = json.loads(self.cipher.decrypt(sealed[:12], sealed[12:], pr + f"{expires}:pending".encode()))
            snapshot = fetch(event)
            state = "partial" if snapshot.get("coverage", {}).get("omitted") else "complete"
            result = self.seal(snapshot, pr, expires, state)
        except Rejected as exc:
            result, state = None, f"failed:{exc.code}"
        except Exception:
            # Provider exceptions may include private inputs. Never log or persist them.
            result, state = None, "failed:internal"
        with self.connect() as db, db:
            db.execute("UPDATE samples SET state=?,sealed=? WHERE pr=? AND state='pending'", (state, result, pr))
        return True


class Receiver:
    def __init__(self, store, secret, repos, installation, fetch, until):
        self.store, self.secret, self.repos = store, secret, repos
        self.installation, self.fetch, self.until = installation, fetch, until

    def accept(self, headers, body, now):
        if not self.secret or now >= self.until:
            return 503
        signature = b"sha256=" + hmac.digest(self.secret, body, "sha256").hex().encode()
        if not hmac.compare_digest(signature, headers.get(b"x-hub-signature-256", b"")):
            return 401
        if headers.get(b"x-github-event") != b"pull_request":
            return 204
        try:
            delivery = headers[b"x-github-delivery"].decode("ascii")
            if not re.fullmatch(r"[a-f0-9-]{36}", delivery):
                return 400
            event = project(json.loads(body), self.repos, self.installation, delivery, now)
            if event and self.store.admit(event):
                return 202
        except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
            return 400
        return 204

    async def expire(self):
        while True:
            await asyncio.to_thread(self.store.purge, int(time.time()))
            await asyncio.sleep(30)

    async def worker(self):
        while True:
            now = int(time.time())
            if not await asyncio.to_thread(self.store.process_one, self.fetch, now):
                await asyncio.sleep(2)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            self.task = asyncio.create_task(self.worker()) if self.store else None
            self.expiry = asyncio.create_task(self.expire()) if self.store else None
            await send({"type": "lifespan.startup.complete"})
            await receive()
            if self.task:
                self.task.cancel()
                self.expiry.cancel()
            await send({"type": "lifespan.shutdown.complete"})
            return
        status = 404
        if scope["path"] == "/health" and scope["method"] == "GET":
            status = 503 if self.store and (self.task.done() or self.expiry.done()) else 200
        elif scope["path"] == "/capture" and scope["method"] == "POST":
            status = 413
            body = bytearray()
            while len(body) <= BODY_LIMIT:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message["body"])
                if not message.get("more_body"):
                    if len(body) <= BODY_LIMIT:
                        status = await asyncio.to_thread(self.accept, dict(scope["headers"]), body, int(time.time()))
                    break
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})


def configured():
    if os.getenv("CAPTURE_ENABLED") != "1":
        return Receiver(None, None, {}, None, None, 0)
    repos = json.loads(os.environ["CAPTURE_REPOS"])
    if (not isinstance(repos, dict) or len(repos) != 3 or len(set(repos.values())) != 3
            or any(not re.fullmatch(r"[a-z0-9-]+/[a-z0-9_.-]+", name) or type(rid) is not int or rid <= 0
                   for name, rid in repos.items())):
        raise ValueError("invalid repository configuration")
    key = base64.b64decode(os.environ["CAPTURE_KEY"], validate=True)
    secret = os.environ["CAPTURE_WEBHOOK_SECRET"].encode()
    until = event_time(os.environ["CAPTURE_UNTIL"])
    installation = int(os.environ["CAPTURE_INSTALLATION_ID"])
    if len(key) != 32 or len(secret) < 32 or until > time.time() + RETENTION or installation <= 0:
        raise ValueError("invalid capture configuration")
    fetch = collect(repos, installation, int(os.environ["CAPTURE_APP_ID"]),
                    base64.b64decode(os.environ["CAPTURE_APP_KEY_B64"], validate=True))
    path = Path("/data/capture.sqlite3")
    store = Store(path, key)
    store.purge(int(time.time()))
    return Receiver(store, secret, repos, installation, fetch, until)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        app = configured()
    except Exception:
        raise SystemExit("Capture configuration unavailable") from None
    uvicorn.run(app, host="0.0.0.0", port=3000, workers=1, ws="none", access_log=False, log_level="critical",
                limit_concurrency=8, timeout_keep_alive=3, proxy_headers=False)
