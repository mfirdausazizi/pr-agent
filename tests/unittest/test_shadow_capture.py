"""Offline controls for the PRA-10 delivery boundary."""

import json
from datetime import datetime, timedelta
from hashlib import sha256

import pytest

from tests.replay.pra8 import PRIMARY, snapshot
from tests.replay.shadow_capture import Collector, unpack


def payload(event):
    return {
        "action": event["action"], "repository": {"full_name": PRIMARY}, "number": 7,
        "pull_request": {
            "base": {"sha": event["base"]}, "head": {"sha": event["head"]}, "draft": False,
            "title": event["title"], "body": event["description"],
        },
    }


def encode(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode()


@pytest.mark.parametrize(("action", "count", "minutes"), [
    ("opened", 0, 0), ("reopened", 0, 0), ("ready_for_review", 0, 0),
    ("synchronize", 2, 29), ("synchronize", 3, 29), ("synchronize", 1, 30), ("synchronize", 3, 30),
])
def test_canonical_round_trip(action, count, minutes):
    event = snapshot(count, minutes)
    event["action"] = action
    collector = Collector()
    blob = collector.capture("delivery-1", event["event"], payload(event), event)
    assert blob == encode({"repository": PRIMARY, "number": 7, "delivery_id": "delivery-1", "event": event})
    digest = sha256(blob).hexdigest()
    frozen = unpack(blob, digest)
    assert frozen == json.loads(encode(event))
    assert collector.capture("delivery-1", event["event"], payload(event), frozen) is None
    assert collector.capture("delivery-2", event["event"], payload(event), event) != blob
    frozen["primary"].clear()
    event["related"][3].clear()
    restored = unpack(blob, digest)
    assert restored["primary"] and restored["related"][3]


def test_new_delivery_can_change_clock_title_and_commit_range():
    event = json.loads(encode(snapshot(4, 42)))
    event["title"] = "Synthetic follow-up for the first row"
    event["head"] = event["commits"][-1][0] = "fe" * 20
    shift = timedelta(days=17)
    event["event"] = (datetime.fromisoformat(event["event"]) + shift).isoformat()
    for row in event["commits"] + event["comments"]:
        row[1] = (datetime.fromisoformat(row[1]) + shift).isoformat()
    collector = Collector()
    blob = collector.capture("new", event["event"], payload(event), event)
    assert unpack(blob, sha256(blob).hexdigest()) == event
    event["title"] = "Second synthetic title"
    with pytest.raises(ValueError, match="Conflicting"):
        collector.capture("new", event["event"], payload(event), event)


def test_invalid_attempts_do_not_reserve_or_replace_a_delivery():
    collector = Collector()
    opened, push = snapshot(0, 0), snapshot(2, 29)
    at = opened["event"]
    with pytest.raises(ValueError):
        collector.capture("one", at, payload(push), opened)
    assert collector.capture("one", at, payload(opened), opened)
    with pytest.raises(ValueError, match="Conflicting"):
        collector.capture("one", at, payload(push), push)
    with pytest.raises(ValueError):
        collector.capture("one", at, payload(push), opened)
    assert collector.capture("one", at, payload(opened), opened) is None


@pytest.mark.parametrize("delivery_id", [None, 1, "", " ", "x\n", "x" * 129])
def test_invalid_delivery_id(delivery_id):
    event = snapshot(0, 0)
    with pytest.raises(ValueError):
        Collector().capture(delivery_id, event["event"], payload(event), event)


@pytest.mark.parametrize("received_at", [None, "2025-03-02T00:05:00", "2025-03-02T00:06:00+00:00"])
def test_wrong_receipt_time(received_at):
    event = snapshot(0, 0)
    with pytest.raises(ValueError):
        Collector().capture("one", received_at, payload(event), event)


@pytest.mark.parametrize(("path", "value"), [
    (("action",), "reopened"), (("number",), 8), (("number",), 7.0), (("repository", "full_name"), "org/sibling"),
    (("pull_request", "draft"), True), (("pull_request", "draft"), 0), (("pull_request", "base", "sha"), "d" * 40),
    (("pull_request", "head"), {}), (("pull_request", "title"), "edited"), (("pull_request", "body"), "edited"),
    (("extra",), "unexpected"), (("extra",), object()),
])
def test_payload_must_match_exactly(path, value):
    event = snapshot(0, 0)
    data = payload(event)
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValueError):
        Collector().capture("one", event["event"], data, event)


@pytest.mark.parametrize(("path", "value"), [
    (("event",), "2025-03-02T00:05:00-01:00"), (("action",), "opened"), (("head",), "d" * 40),
    (("title",), " "), (("action",), "closed"), (("agent",), "other[bot]"), (("description",), "unrelated"),
    (("event",), "2025-03-02T00:05:00"), (("base",), "d" * 40), (("comments",), []),
    (("comments", 0, 0), "other[bot]"), (("comments", 0, 2), "not a review"),
    (("comments", 0, 1), "2025-03-01T23:34:59+00:00"), (("comments", 0, 1), "2025-03-02T00:02:00+00:00"),
    (("commits",), []), (("commits", 0, 0), "f" * 40), (("commits", 1, 0), "not-a-sha"),
    (("commits", 1, 0), "2" * 40), (("commits", 1, 2), False), (("commits", 2), ["short"]),
    (("commits", 2, 1), "2025-03-02T00:01:00+00:00"), (("commits", 3, 1), "2025-03-02T00:06:00+00:00"),
    (("comments", 0, 1), "2025-03-02T00:06:00+00:00"), (("commits", 1, 1), "2025-03-02T00:06:00+00:00"),
    (("before",), ""), (("instructions",), ""), (("primary",), {"rows.js": "partial"}),
    (("primary", "rows.js"), "foreign source"), (("primary", "../caller.js"), "extra"),
    (("related", 0), "org/other"), (("related", 1), "refs/pull/12/head"),
    (("related", 2), "e" * 40), (("related", 3), {}), (("extra",), "unexpected"),
])
def test_reject_invalid_event_even_with_matching_metadata_and_new_digest(path, value):
    event = json.loads(encode(snapshot(3, 30)))
    target = event
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValueError):
        Collector().capture("one", event["event"], payload(event), event)
    blob = encode({"repository": PRIMARY, "number": 7, "delivery_id": "one", "event": event})
    with pytest.raises(ValueError):
        unpack(blob, sha256(blob).hexdigest())


def test_unpack_requires_external_pin_and_canonical_envelope():
    event = snapshot(0, 0)
    blob = Collector().capture("one", event["event"], payload(event), event)
    other = Collector().capture("two", event["event"], payload(event), event)
    with pytest.raises(ValueError):
        unpack(other, sha256(blob).hexdigest())
    record = json.loads(blob)
    for invalid in (b"{", b"[]", blob + b"\n", b'{"number":7,' + blob[1:], encode(record | {"number": 7.0}),
                    encode(record | {"repository": "org/sibling"}), encode(record | {"delivery_id": ""}),
                    encode(record | {"extra": True}), encode(record | {"event": None})):
        with pytest.raises(ValueError):
            unpack(invalid, sha256(invalid).hexdigest())
