"""Offline PRA-12 controls. All findings and judgments are synthetic."""

import json
import os
import re
from stat import S_IMODE

import pytest

from tests.replay.shadow_scorecard import record_pair, scorecard


def finding(claim, channel="review"):
    return dict(channel=channel, file="rows.js", start=1, end=1, claim=claim, fix="")


def pair(case="a", action="opened"):
    common = dict(snapshot_sha256=case * 64, action=action, status="ok", coverage_complete=True,
                  tokens=None, cost_usd=None, elapsed_ms=12)
    review = finding("Empty rows throw on access to id. Restore optional chaining.")
    baseline = dict(common, arm="baseline", revision="1" * 40, profile_sha256="2" * 64,
                    calls=3 if action == "synchronize" else 6, findings=[review.copy()])
    candidate = dict(common, arm="candidate", revision="3" * 40, profile_sha256="4" * 64, calls=3, findings=[review])
    return baseline, candidate


def blind_case(directory):
    path, = (directory / "blind").iterdir()
    return path.stem, json.loads(path.read_bytes())


def test_private_pair_and_blind_rows_preserve_multiplicity_not_provenance(tmp_path):
    directory = tmp_path / "run"
    baseline, candidate = pair()
    suggestion = dict(candidate["findings"][0], channel="improve", fix="return rows[0]?.id;")
    baseline["findings"].append(suggestion)
    record_pair(directory, baseline, candidate)
    for path in [directory, *directory.rglob("*")]:
        assert S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)
    case, rows = blind_case(directory)
    assert re.fullmatch("[0-9a-f]{32}", case)
    assert len(rows) == len({row["id"] for row in rows}) == 3
    assert all(re.fullmatch("[0-9a-f]{32}", row.pop("id")) for row in rows)
    assert rows == [dict(file="rows.js", start=1, end=1, claim=baseline["findings"][0]["claim"], fix="")] * 3
    private = json.loads((directory / ("a" * 64 + ".json")).read_bytes())
    assert (private["baseline"], private["candidate"]) == (baseline, candidate)
    assert private["baseline"]["findings"][1]["fix"] == "return rows[0]?.id;"
    assert private["case_id"] == case
    assert set(private["mapping"]["baseline"] + private["mapping"]["candidate"]) == {
        row["id"] for row in blind_case(directory)[1]
    }
    card = scorecard(directory)
    assert card["quality"] is None and card["promote"] is False
    assert card["completed"] == 1 and card["baseline"]["calls"] == 6 and card["candidate"]["calls"] == 3
    assert card["baseline"]["tokens"] is None and card["candidate"]["cost_usd"] is None
    for value in [case, "rows.js", "Empty rows", "a" * 64, "1" * 40, "4" * 64]:
        assert value not in json.dumps(card, allow_nan=False)


@pytest.mark.parametrize("status", ["failed", "invalid", "degraded"])
def test_unsuccessful_pairs_stay_visible_but_not_scored(tmp_path, status):
    baseline, candidate = pair()
    candidate.update(status=status, calls=1, coverage_complete=False)
    record_pair(tmp_path, baseline, candidate)
    skip = pair("b", "synchronize")
    for arm in skip:
        arm.update(status="skip", calls=0, findings=[], coverage_complete=False)
    record_pair(tmp_path, *skip)
    record_pair(tmp_path, *pair("c", "synchronize"))
    card = scorecard(tmp_path)
    assert (card["pairs"], card["completed"], card["skipped"], card["unsuccessful"]) == (3, 1, 1, 1)
    assert card["candidate"]["statuses"] == {status: 1, "skip": 1, "ok": 1}
    assert card["candidate"]["calls"] == 4 and card["baseline"]["elapsed_ms"] == 36
    assert card["quality"] is None and not card["promote"]
    case, rows = blind_case(tmp_path)
    judged = {case: {"roots": {"empty": "P1"}, "rows": {row["id"]: "empty" for row in rows}}}
    assert scorecard(tmp_path, adjudications=judged)["quality"]["confirmed"] == 1


@pytest.mark.parametrize("changes", [
    {"extra": "unexpected"}, {"arm": "baseline"}, {"revision": "1" * 40}, {"profile_sha256": "2" * 64},
    {"action": "reopened"}, {"revision": "G" * 40}, {"snapshot_sha256": "b" * 64}, {"status": "clean"},
    {"calls": 6}, {"calls": 3.0}, {"coverage_complete": 1}, {"coverage_complete": False},
    {"elapsed_ms": True}, {"cost_usd": float("nan")}, {"cost_usd": -1}, {"tokens": -1},
    {"findings": [finding("unsupported", "improve")]}, {"findings": [dict(finding("x"), label="P0")]},
    {"findings": [dict(finding("x"), start=True)]}, {"findings": [dict(finding("x"), end=0)]},
    {"findings": [finding(" ")]}, {"findings": [dict(finding("x"), file="../rows.js")]},
    {"findings": [finding("[candidate] Empty rows")]}, {"findings": [dict(finding("x"), fix="a" * 64)]},
])
def test_reject_bad_pair_before_persistence(tmp_path, changes):
    baseline, candidate = pair()
    with pytest.raises(ValueError):
        record_pair(tmp_path, baseline, candidate | changes)
    assert not list(tmp_path.iterdir())


def test_skip_must_be_a_matched_zero_work_push(tmp_path):
    baseline, candidate = pair("b", "synchronize")
    baseline.update(status="skip", calls=0, findings=[], coverage_complete=False)
    with pytest.raises(ValueError):
        record_pair(tmp_path, baseline, candidate)
    candidate.update(status="skip", calls=0, coverage_complete=False)
    with pytest.raises(ValueError):
        record_pair(tmp_path, baseline, candidate)


def test_no_overwrites_or_mixed_runs(tmp_path):
    record_pair(tmp_path, *pair())
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    with pytest.raises(ValueError):
        record_pair(tmp_path, *pair())
    baseline, candidate = pair("b")
    with pytest.raises(ValueError):
        record_pair(tmp_path, baseline, candidate | {"revision": "5" * 40})
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    next((tmp_path / "blind").iterdir()).write_text("[]")
    with pytest.raises(ValueError):
        scorecard(tmp_path)


def test_incomplete_write_cannot_be_scored_or_extended(tmp_path, monkeypatch):
    original = os.open

    def fail_blind_write(path, flags, mode):
        if path.parent.name == "blind":
            raise OSError("disk full")
        return original(path, flags, mode)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", fail_blind_write)
        with pytest.raises(OSError, match="disk full"):
            record_pair(tmp_path, *pair())
    with pytest.raises(ValueError):
        scorecard(tmp_path)
    with pytest.raises(ValueError):
        record_pair(tmp_path, *pair("b"))


def test_reject_public_linked_or_unrelated_output(tmp_path):
    link = tmp_path / "link"
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    link.symlink_to(target)
    with pytest.raises(ValueError):
        record_pair(link, *pair())
    target.chmod(0o755)
    with pytest.raises(ValueError):
        record_pair(target, *pair())
    target.chmod(0o700)
    (target / "unrelated").touch()
    with pytest.raises(ValueError):
        record_pair(target, *pair())
    assert [p.name for p in target.iterdir()] == ["unrelated"]


def test_adjudication_counts_across_channels_and_does_not_net_out_a_regression(tmp_path):
    baseline, candidate = pair()
    baseline["findings"].extend([finding("Same issue", "improve"), finding("Only suggestion", "improve"),
                                 finding("Both channels"), finding("Both channels", "improve")])
    candidate["findings"].extend(finding(text) for text in ("New issue", "Unsupported", "Inaccurate", "Style"))
    record_pair(tmp_path, baseline, candidate)
    case, rows = blind_case(tmp_path)
    labels = {"Same issue": "empty", "Only suggestion": "lost", "New issue": "won",
              "Both channels": "both", "Unsupported": "wrong", "Inaccurate": "false", "Style": None}
    judgments = {row["id"]: labels.get(row["claim"], "empty") for row in rows}
    roots = {"empty": "P1", "lost": "P0", "won": "P1", "missed": "P1", "both": "P1",
             "wrong": "false_positive", "false": "false_positive"}
    card = scorecard(tmp_path, adjudications={case: {"roots": roots, "rows": judgments}})
    quality = card["quality"]
    assert quality["critical_fork_only"] == 2 and quality["critical_suggestion_only_lost"] == 1
    assert quality["shared_misses"] == quality["candidate_only"] == 1
    assert quality["baseline"]["hits"] == 3 and quality["baseline"]["repeats"] == 2
    assert quality["baseline"]["false_positive_cases"] == 0
    assert quality["candidate"]["false_positives"] == 2 and quality["candidate"]["false_positive_cases"] == 1
    assert quality["candidate"]["noise"] == 1 and quality["candidate"]["recall"] == 0.4
    assert "empty" not in json.dumps(card) and card["promote"] is False
    for invalid in ({}, {"extra": "empty"} | judgments, dict.fromkeys(judgments, "missing"), dict.fromkeys(judgments)):
        with pytest.raises(ValueError):
            scorecard(tmp_path, adjudications={case: {"roots": roots, "rows": invalid}})
    with pytest.raises(ValueError):
        scorecard(tmp_path, adjudications={})


def test_judged_clean_case_has_unknown_recall(tmp_path):
    baseline, candidate = pair(action="ready_for_review")
    for arm in (baseline, candidate):
        arm.update(findings=[], tokens=10, cost_usd=0.02)
    record_pair(tmp_path, baseline, candidate)
    case, rows = blind_case(tmp_path)
    assert rows == []
    card = scorecard(tmp_path, adjudications={case: {"roots": {}, "rows": {}}})
    assert card["quality"]["baseline"]["recall"] is None
    assert card["candidate"]["tokens"] == 10 and card["candidate"]["cost_usd"] == 0.02
    assert card["promote"] is False
