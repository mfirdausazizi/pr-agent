"""The coordinator checks independent pins before admitting either engine's result."""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from tests.replay import shadow
from tests.replay.shadow_capture import unpack


def test_both_arms_must_match_the_original_deliveries():
    cases = shadow.capture_cases()
    assert len({digest for digest, _ in cases}) == 7
    profile = sha256(Path("tests/replay/profiles/candidate.toml").read_bytes()).hexdigest()
    records = []
    for digest, blob in cases:
        event = unpack(blob.encode(), digest)
        records.append({
            "arm": "candidate", "revision": shadow.REVISIONS["candidate"], "profile_sha256": profile,
            "snapshot_sha256": digest, "action": event["action"], "status": "ok",
        })
    records[3]["status"] = "skip"
    shadow.verify_batch("candidate", cases, records)
    for key, value in (("revision", "a" * 40), ("profile_sha256", "b" * 64), ("status", "ok")):
        changed = records.copy()
        changed[3] = {**records[3], key: value}
        with pytest.raises(ValueError):
            shadow.verify_batch("candidate", cases, changed)
    with pytest.raises(ValueError):
        shadow.verify_batch("candidate", cases, records[:-1])
    with pytest.raises(ValueError, match="mismatched"):
        shadow.verify_batch("candidate", cases, [*records[:-1], records[-2]])


def test_later_storage_failure_cannot_leave_a_scorable_subset(monkeypatch, tmp_path):
    def run(arm, cases):
        profile = sha256(Path(f"tests/replay/profiles/{arm}.toml").read_bytes()).hexdigest()
        rows = []
        for (digest, _), (action, _, _, status) in zip(cases, shadow.CASES, strict=True):
            calls = 6 if arm == "baseline" and action != "synchronize" else 3
            rows.append(dict(arm=arm, revision=shadow.REVISIONS[arm], profile_sha256=profile,
                             snapshot_sha256=digest, action=action, status=status,
                             calls=0 if status == "skip" else calls,
                             coverage_complete=status == "ok", elapsed_ms=1, tokens=None, cost_usd=None, findings=[]))
        rows[1]["coverage_complete"] = False
        return rows

    monkeypatch.setattr(shadow.tempfile, "mkdtemp", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(shadow, "run_container", run)
    with pytest.raises(ValueError, match="incomplete review"):
        shadow.main()
    assert len(list((tmp_path / "blind").iterdir())) == 1
    with pytest.raises(ValueError, match="incomplete run"):
        shadow.scorecard(tmp_path)


def test_incomplete_batch_aborts_without_a_scorecard(monkeypatch, tmp_path):
    monkeypatch.setattr(shadow.tempfile, "mkdtemp", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(shadow, "run_container", lambda arm, cases: [])
    with pytest.raises(ValueError):
        shadow.main()
    assert [path.name for path in tmp_path.iterdir()] == ["aborted.json"]
    assert json.loads((tmp_path / "aborted.json").read_text())["arm"] == "baseline"
