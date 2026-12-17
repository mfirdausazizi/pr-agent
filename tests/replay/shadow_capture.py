"""In-memory admission for synthetic Phase 1 pull requests only."""

import json
import re
from datetime import datetime
from hashlib import sha256

from tests.replay.pra8 import ANCHOR, BASE, BOT, HEAD, PATH, PRIMARY, SIBLING

_FIELDS = {"event", "action", "title", "description", "base", "head", "commits", "comments", "agent", "before",
           "instructions", "primary", "related"}
_PRIMARY = {
    PATH: HEAD,
    "caller.js": "updateRows('PRIMARY_CALL', []);",
}
_RELATED = [SIBLING, "refs/pull/11/head", "c" * 40, {"client.js": "updateRows('SIBLING_CALL', []);"}]


def _copy(value, depth=0):
    """Detach plain fixture values and normalize tuples without JSON key/type coercion."""
    if depth > 4:
        raise ValueError("Excessive fixture nesting")
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise ValueError("Expected string keys")
        return {key: _copy(item, depth + 1) for key, item in value.items()}
    if type(value) in (tuple, list):
        return [_copy(item, depth + 1) for item in value]
    if type(value) not in (str, int, bool):
        raise ValueError("Unexpected fixture type")
    return value


def _utc(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value
    ):
        raise ValueError("Expected a UTC timestamp")
    return datetime.fromisoformat(value)


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and bool(value.strip())


def _validate_history(event, push):
    received = _utc(event["event"])
    commits = event["commits"]
    if not isinstance(commits, list) or not commits:
        raise ValueError("Missing commit history")
    seen = {event["base"], "0" * 40}
    times = []
    for row in commits:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("Invalid commit row")
        sha, timestamp, message = row
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or sha in seen or not _text(message):
            raise ValueError("Invalid commit")
        at = _utc(timestamp)
        if at > received or (times and at <= times[-1]):
            raise ValueError("Commit outside the event timeline")
        seen.add(sha)
        times.append(at)
    if event["head"] != commits[-1][0]:
        raise ValueError("Head mismatch")

    comments = event["comments"]
    if not push:
        if comments != [] or len(commits) != 1:
            raise ValueError("Unexpected incremental history")
        return
    if len(commits) < 2 or commits[0][0] != "a" * 40 or not isinstance(comments, list) or len(comments) != 1:
        raise ValueError("Missing incremental anchor")
    # The markerless review must select the first commit and leave every subsequent commit unreviewed.
    review = comments[0]
    if (not isinstance(review, list) or len(review) != 3 or review[0] != BOT or review[2] != "## PR Reviewer Guide 🔍"
            or not times[0] <= _utc(review[1]) < times[1]):
        raise ValueError("Invalid incremental anchor")


def _record(delivery_id, event):
    if (type(delivery_id) is not str or not 1 <= len(delivery_id) <= 128
            or not all("!" <= char <= "~" for char in delivery_id)):
        raise ValueError("Expected a printable ASCII delivery ID without spaces")
    event = _copy(event)
    if not isinstance(event, dict) or event.keys() != _FIELDS:
        raise ValueError("Invalid snapshot fields")
    push = event["action"] == "synchronize"
    if not push and event["action"] not in ("opened", "reopened", "ready_for_review"):
        raise ValueError("Unsupported action")
    if (not _text(event["title"]) or event["agent"] != BOT or event["instructions"] != "EVENT_GUIDANCE"
            or event["description"] != "EVENT_DESCRIPTION; see org/sibling#11"):
        raise ValueError("Invalid synthetic metadata")
    if (event["base"] != "b" * 40 or event["before"] != (ANCHOR if push else BASE)
            or event["primary"] != _PRIMARY or event["related"] != _RELATED):
        raise ValueError("Unexpected source, path or revision")
    _validate_history(event, push)
    return {"delivery_id": delivery_id, "repository": PRIMARY, "number": 7, "event": event}


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


class Collector:
    def __init__(self):
        self._deliveries = {}

    def capture(self, delivery_id: str, received_at: str, payload: dict, event: dict) -> bytes | None:
        record = _record(delivery_id, event)
        event = record["event"]
        if type(received_at) is not str or received_at != event["event"]:
            raise ValueError("Delivery time mismatch")
        expected = {
            "action": event["action"], "number": record["number"], "repository": {"full_name": record["repository"]},
            "pull_request": {
                "draft": False, "base": {"sha": event["base"]}, "head": {"sha": event["head"]},
                "title": event["title"], "body": event["description"],
            },
        }
        # JSON comparison distinguishes false from 0, unlike Python dict equality.
        if _encode(_copy(payload)) != _encode(expected):
            raise ValueError("Delivery payload mismatch")
        blob = _encode(record)
        if delivery_id in self._deliveries:
            if self._deliveries[delivery_id] != blob:
                raise ValueError("Conflicting delivery ID")
            return None
        self._deliveries[delivery_id] = blob
        return blob


def unpack(blob: bytes, digest: str) -> dict:
    """Verify the caller's external pin and require the exact canonical envelope."""
    if type(blob) is not bytes or type(digest) is not str or sha256(blob).hexdigest() != digest:
        raise ValueError("Snapshot SHA-256 mismatch")
    try:
        record = json.loads(blob)
    except RecursionError as exc:
        raise ValueError("Excessive snapshot nesting") from exc
    if type(record) is not dict or blob != _encode(_record(record.get("delivery_id"), record.get("event"))):
        raise ValueError("Noncanonical snapshot")
    return record["event"]
