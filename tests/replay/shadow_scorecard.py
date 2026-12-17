"""Private, single-writer PRA-12 rehearsal. Only blind/*.json goes to synthetic adjudicators."""

import json
import math
import os
import re
import secrets
import stat
from collections import Counter
from pathlib import Path

_ARMS = ("baseline", "candidate")
_FIELDS = {"arm", "snapshot_sha256", "revision", "profile_sha256", "action", "status", "calls",
           "coverage_complete", "elapsed_ms", "tokens", "cost_usd", "findings"}
_VISIBLE = ("file", "start", "end", "claim")
_PROVENANCE = re.compile(
    r"\b(?:baseline|candidate|claude|opus|gpt|astra|score|confidence)\b|/(?:review|improve)\b|[a-f0-9]{40}",
    re.IGNORECASE,
)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _hex(value, length):
    return isinstance(value, str) and len(value) == length and re.fullmatch("[0-9a-f]+", value)


def _count(value):
    return type(value) is int and value >= 0


def _validate(result, arm):
    _require(type(result) is dict and result.keys() == _FIELDS and result["arm"] == arm, "wrong arm or fields")
    for key in ("snapshot_sha256", "profile_sha256", "revision"):
        _require(_hex(result[key], 40 if key == "revision" else 64), "invalid identity")
    action, status = result["action"], result["status"]
    _require(action in ("opened", "reopened", "ready_for_review", "synchronize"), "invalid action")
    _require(status in ("ok", "skip", "failed", "degraded", "invalid"), "unknown status")
    calls, complete, findings = result["calls"], result["coverage_complete"], result["findings"]
    _require(_count(calls) and type(complete) is bool and type(findings) is list, "invalid run")
    tokens, cost = result["tokens"], result["cost_usd"]
    _require(_count(result["elapsed_ms"]) and (tokens is None or _count(tokens)), "invalid measurement")
    _require(cost is None or _count(cost) or (type(cost) is float and math.isfinite(cost) and cost >= 0),
             "invalid cost")
    suggestions = arm == "baseline" and action != "synchronize"
    if status == "ok":
        _require(complete and calls == (6 if suggestions else 3), "incomplete review")
    if status == "skip":
        _require(action == "synchronize" and not (calls or findings or complete or tokens or cost), "invalid skip")
    for row in findings:
        _require(type(row) is dict and row.keys() == {*_VISIBLE, "channel", "fix"}, "invalid finding fields")
        _require(row["channel"] == "review" or (suggestions and row["channel"] == "improve"), "invalid channel")
        _require(row["file"] == "rows.js" and _count(row["start"]) and _count(row["end"])
                 and 0 < row["start"] <= row["end"], "invalid finding location")
        _require(isinstance(row["claim"], str) and row["claim"].strip() and isinstance(row["fix"], str),
                 "invalid finding text")
        _require(not _PROVENANCE.search(row["claim"] + "\n" + row["fix"]), "identifying finding text")


def _validate_pair(baseline, candidate):
    _validate(baseline, "baseline")
    _validate(candidate, "candidate")
    for key in ("snapshot_sha256", "action"):
        _require(baseline[key] == candidate[key], "unmatched case")
    for key in ("revision", "profile_sha256"):
        _require(baseline[key] != candidate[key], "identical arm pins")
    _require((baseline["status"] == "skip") == (candidate["status"] == "skip"), "unmatched skip")


def _private(path, *, folder=False):
    info = path.lstat()
    expected = stat.S_IFDIR | 0o700 if folder else stat.S_IFREG | 0o600
    _require(info.st_mode == expected and info.st_uid == os.geteuid() and (folder or info.st_nlink == 1),
             "expected private local output")


def _encode(data):
    return (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _write(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(_encode(data))


def _blind(pair):
    mapping = pair["mapping"]
    _require(type(mapping) is dict and mapping.keys() == set(_ARMS), "invalid mapping")
    rows = {}
    for arm in _ARMS:
        _require(type(mapping[arm]) is list, "invalid mapping")
        for key, finding in zip(mapping[arm], pair[arm]["findings"], strict=True):
            _require(_hex(key, 32) and key not in rows, "invalid row id")
            rows[key] = {name: finding[name] for name in _VISIBLE}
    # Sorting independent random IDs shuffles the rows without encoding original position.
    # Only fork suggestions carry separate code; the scripted claim already includes the correction.
    return [dict(id=key, fix="", **rows[key]) for key in sorted(rows)]


def _completed(pair):
    return all(pair[arm]["status"] == "ok" for arm in _ARMS)


def _pins(pair):
    return tuple((pair[arm]["revision"], pair[arm]["profile_sha256"]) for arm in _ARMS)


def _load(directory, *, appending=None):
    _private(directory, folder=True)
    blind = directory / "blind"
    paths = set(directory.iterdir())
    _require(blind in paths and len(paths) > 1, "missing or incomplete run")
    _private(blind, folder=True)
    manifest = directory / "expected.json"
    if manifest in paths:
        _private(manifest)
        paths.remove(manifest)
        if appending is not None:
            _require(appending in json.loads(manifest.read_bytes()), "unexpected case")
        else:
            actual = sorted(path.stem for path in paths - {blind})
            _require(manifest.read_bytes() == _encode(actual), "incomplete run")
    remaining = set(blind.iterdir())
    pairs = []
    for path in paths - {blind}:
        _require(_hex(path.stem, 64) and path.suffix == ".json", "unexpected run file")
        _private(path)
        raw = path.read_bytes()
        pair = json.loads(raw)
        _require(type(pair) is dict and pair.keys() == {*_ARMS, "mapping", "case_id"} and raw == _encode(pair),
                 "invalid private record")
        _validate_pair(pair["baseline"], pair["candidate"])
        _require(path.stem == pair["baseline"]["snapshot_sha256"] and _hex(pair["case_id"], 32), "wrong case")
        _require(not pairs or _pins(pair) == _pins(pairs[0]), "arm drift")
        rows = _blind(pair)
        if _completed(pair):
            output = blind / (pair["case_id"] + ".json")
            _require(output in remaining, "missing or reused blind case")
            remaining.remove(output)
            _private(output)
            _require(output.read_bytes() == _encode(rows), "blind rows do not match")
        pairs.append(pair)
    _require(not remaining, "unexpected blind output")
    return pairs


def record_batch(directory: Path, baseline: list, candidate: list) -> None:
    """Pin the cohort before any pair writes, even if a later write runs out of space."""
    _private(directory, folder=True)
    _require(not any(directory.iterdir()) and len(baseline) == len(candidate) > 0, "expected a new complete batch")
    (directory / "blind").mkdir(mode=0o700)
    _write(directory / "expected.json", sorted(row["snapshot_sha256"] for row in baseline))
    for left, right in zip(baseline, candidate, strict=True):
        record_pair(directory, left, right)


def record_pair(directory: Path, baseline: dict, candidate: dict) -> None:
    """Start in an empty private directory or append a distinct snapshot to this validated run."""
    _validate_pair(baseline, candidate)
    pair = dict(baseline=baseline, candidate=candidate, case_id=secrets.token_hex(16))
    pair["mapping"] = {arm: [secrets.token_hex(16) for _ in pair[arm]["findings"]] for arm in _ARMS}
    rows = _blind(pair)
    directory.mkdir(mode=0o700, exist_ok=True)
    _private(directory, folder=True)
    path = directory / (baseline["snapshot_sha256"] + ".json")
    if any(directory.iterdir()):
        previous = _load(directory, appending=path.stem)
        _require(not path.exists(), "duplicate case")
        _require(not previous or _pins(pair) == _pins(previous[0]), "arm drift")
    else:
        (directory / "blind").mkdir(mode=0o700)
    _write(path, pair)
    if _completed(pair):
        _write(directory / "blind" / (pair["case_id"] + ".json"), rows)


def _quality(completed, adjudications):
    _require(type(adjudications) is dict and adjudications.keys() == completed.keys(), "judge all completed cases")
    if not completed:
        return None
    totals = {arm: Counter(hits=0, repeats=0, false_positives=0, noise=0) for arm in _ARMS}
    confirmed = fork_only = suggestion_only_lost = shared = candidate_only = 0
    for case, pair in completed.items():
        judgment = adjudications[case]
        _require(type(judgment) is dict and judgment.keys() == {"roots", "rows"}, "invalid adjudication")
        roots, rows = judgment["roots"], judgment["rows"]
        _require(type(roots) is dict, "invalid roots")
        for key, kind in roots.items():
            _require(isinstance(key, str) and key.strip() and kind in ("P0", "P1", "false_positive"), "invalid root")
        _require(type(rows) is dict and rows.keys() == {row["id"] for row in _blind(pair)}, "unmatched judgments")
        _require(all(v is None or (isinstance(v, str) and v in roots) for v in rows.values()), "unknown root")
        critical = {key for key, kind in roots.items() if kind != "false_positive"}
        _require((roots.keys() - critical).issubset(rows.values()), "unmatched false positive")
        confirmed += len(critical)
        hits = {}
        for arm in _ARMS:
            labels = Counter(rows[key] for key in pair["mapping"][arm])
            totals[arm]["noise"] += labels.pop(None, 0)
            hits[arm] = critical.intersection(labels)
            totals[arm]["hits"] += len(hits[arm])
            false_positives = labels.keys() - critical
            totals[arm]["false_positives"] += len(false_positives)
            totals[arm]["false_positive_cases"] += bool(false_positives)
            totals[arm]["repeats"] += labels.total() - len(labels)
        lost = hits["baseline"] - hits["candidate"]
        fork_only += len(lost)
        baseline = zip(pair["mapping"]["baseline"], pair["baseline"]["findings"], strict=True)
        review = {rows[key] for key, finding in baseline if finding["channel"] == "review"}
        suggestion_only_lost += len(lost - review)
        candidate_only += len(hits["candidate"] - hits["baseline"])
        shared += len(critical - hits["baseline"] - hits["candidate"])
    quality = dict(confirmed=confirmed, critical_fork_only=fork_only, shared_misses=shared,
                   critical_suggestion_only_lost=suggestion_only_lost, candidate_only=candidate_only)
    for arm, counts in totals.items():
        quality[arm] = dict(counts, misses=confirmed - counts["hits"],
                            recall=counts["hits"] / confirmed if confirmed else None,
                            false_positives_per_case=counts["false_positives"] / len(completed))
    return quality


def scorecard(directory: Path, *, adjudications: dict | None = None) -> dict:
    """Aggregate only. Optional {case_id: {roots: {root: P0|P1|false_positive}, rows: {row_id: root|None (noise)}}}."""
    pairs = _load(directory)
    completed = {p["case_id"]: p for p in pairs if _completed(p)}
    skipped = sum(p["baseline"]["status"] == "skip" for p in pairs)
    card = dict(pairs=len(pairs), completed=len(completed), skipped=skipped, promote=False,
                unsuccessful=len(pairs) - len(completed) - skipped,
                quality=None if adjudications is None else _quality(completed, adjudications))
    for arm in _ARMS:
        summary = {"statuses": dict(Counter(pair[arm]["status"] for pair in pairs))}
        for metric in ("calls", "elapsed_ms", "tokens", "cost_usd"):
            values = [pair[arm][metric] for pair in pairs]
            summary[metric] = None if None in values else sum(values)
        _require(type(summary["cost_usd"]) is not float or math.isfinite(summary["cost_usd"]), "cost overflow")
        card[arm] = summary
    return card
