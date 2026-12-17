"""Offline Phase 1 controls, run separately against each pinned product tree."""

import json
from unittest.mock import AsyncMock, Mock

import pytest

from tests.replay import shadow_runner
from tests.replay.pra8 import snapshot
from tests.unittest.test_pra8_replay import isolated as isolated

SNAPSHOT = "d" * 64
REVISION = "e" * 40


@pytest.fixture
def arm(isolated):
    settings, reject, digest = isolated
    return settings, reject, "f" * 64 if digest == "unit-only" else digest


@pytest.mark.parametrize(("action", "count", "minutes", "status"), [
    ("opened", 0, 0, "ok"), ("reopened", 0, 0, "ok"), ("ready_for_review", 0, 0, "ok"),
    ("synchronize", 2, 29, "skip"), ("synchronize", 3, 29, "ok"),
    ("synchronize", 1, 30, "ok"), ("synchronize", 3, 30, "ok"),
])
async def test_arm_record(monkeypatch, arm, action, count, minutes, status):
    event = json.loads(json.dumps(dict(snapshot(count, minutes), action=action)))
    result = await shadow_runner.run_arm(monkeypatch, arm, event, SNAPSHOT, REVISION)
    findings = []
    if status == "ok":
        findings.append(dict(channel="review", file="rows.js", start=1, end=1,
                             claim="Empty rows throw on access to id. Restore optional chaining.", fix=""))
        if shadow_runner.BASELINE and action != "synchronize":
            findings.append(dict(findings[0], channel="improve",
                                 fix="function updateRows(table, rows) { return rows[0]?.id; }"))
    elapsed = result.pop("elapsed_ms")
    assert type(elapsed) is int and elapsed >= 0
    assert type(result["calls"]) is int and result["coverage_complete"] is (status == "ok")
    assert result == {
        "arm": "baseline" if shadow_runner.BASELINE else "candidate", "snapshot_sha256": SNAPSHOT,
        "revision": REVISION, "profile_sha256": arm[2], "action": action, "status": status,
        "calls": 3 * len(findings), "coverage_complete": status == "ok", "tokens": None, "cost_usd": None,
        "findings": findings,
    }


@pytest.mark.parametrize("field", ["action", "description"])
async def test_rejects_non_fixture(monkeypatch, arm, field):
    event = snapshot(0, 0)
    event[field] = "edited"
    with pytest.raises(ValueError, match="synthetic"):
        await shadow_runner.run_arm(monkeypatch, arm, event, SNAPSHOT, REVISION)


@pytest.mark.parametrize(("digest", "revision", "profile"), [
    (SNAPSHOT.upper(), REVISION, SNAPSHOT), (SNAPSHOT, REVISION[:-1], SNAPSHOT), (SNAPSHOT, REVISION, "unit-only"),
])
async def test_rejects_invalid_pins(monkeypatch, arm, digest, revision, profile):
    with pytest.raises(ValueError, match="pin"):
        await shadow_runner.run_arm(monkeypatch, (*arm[:2], profile), snapshot(0, 0), digest, revision)


async def test_no_gate_is_not_a_skip(monkeypatch, arm):
    async def stopped(self):
        return None

    monkeypatch.setattr(shadow_runner.pr_reviewer.PRReviewer, "run", stopped)
    with pytest.raises(ValueError, match="gate"):
        await shadow_runner.run_arm(monkeypatch, arm, snapshot(2, 29), SNAPSHOT, REVISION)


async def test_swallowed_provider_write_still_stops_the_arm(monkeypatch, arm):
    def read_with_write(provider):
        with pytest.raises(AssertionError, match="blocked"):
            provider.publish_comment("unexpected")
        return provider.diff_files

    monkeypatch.setattr(shadow_runner.Provider, "get_diff_files", read_with_write)
    reject = Mock(side_effect=AssertionError("blocked"))
    with pytest.raises(AssertionError, match="publish_comment"):
        await shadow_runner.run_arm(monkeypatch, (arm[0], reject, arm[2]), snapshot(0, 0), SNAPSHOT, REVISION)


async def test_failed_consolidation_is_not_a_success(monkeypatch, arm):
    def timeout(*, side_effect):
        return AsyncMock(side_effect=[*side_effect[:2], TimeoutError()])

    monkeypatch.setattr(shadow_runner, "AsyncMock", timeout)
    with pytest.raises(ValueError, match="degraded review"):
        await shadow_runner.run_arm(monkeypatch, arm, snapshot(0, 0), SNAPSHOT, REVISION)


async def test_unrendered_claim_is_not_a_visible_finding(monkeypatch, arm):
    monkeypatch.setattr(shadow_runner.pr_reviewer, "convert_to_markdown_v2", lambda *a, **kw: "Empty rows")
    with pytest.raises(ValueError, match="visible"):
        await shadow_runner.run_arm(monkeypatch, arm, snapshot(0, 0), SNAPSHOT, REVISION)


if shadow_runner.BASELINE:
    async def test_unrendered_suggestion_is_not_a_visible_finding(monkeypatch, arm):
        tool = shadow_runner.pr_code_suggestions.PRCodeSuggestions
        monkeypatch.setattr(tool, "generate_summarized_suggestions", lambda *a: "Empty rows")
        with pytest.raises(ValueError, match="visible suggestion"):
            await shadow_runner.run_arm(monkeypatch, arm, snapshot(0, 0), SNAPSHOT, REVISION)
