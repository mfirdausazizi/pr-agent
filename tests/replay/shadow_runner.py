"""Exercise one pinned reviewer with synthetic events and scripted completions only."""

import re
from pathlib import Path
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import yaml

from tests.replay.pra8 import (
    ANCHOR,
    BOT,
    HEAD,
    PATH,
    PRIMARY,
    SIBLING,
    URL,
    Provider,
    fingerprint,
    freeze_clock,
    mirror,
    snapshot,
)

BASELINE = Path("pr_agent/tools/pr_reviewer.py").is_file()
if BASELINE:
    from pr_agent.tools import pr_code_suggestions, pr_reviewer
else:
    from pr_agent.commands import pr_reviewer

MODELS = ["openai/claude-opus-5-5", "openai/gpt-6.3-astra"]
TITLE = "Empty rows"
CLAIM = "Empty rows throw on access to id. Restore optional chaining."
ISSUE = dict(relevant_file=PATH, start_line=1, end_line=1, issue_header=TITLE, issue_content=CLAIM, confidence=10)
REVIEW = yaml.safe_dump({"review": {"key_issues_to_review": [ISSUE], "security_concerns": "No"}})

# The parent verifies the envelope. Match its unpacked payload with tuple/list equivalence.
SKIP_EVENT = fingerprint(snapshot(2, 29))
RUN_EVENTS = {
    fingerprint(dict(snapshot(0, 0), action=action)) for action in ("opened", "reopened", "ready_for_review")
} | {fingerprint(snapshot(count, minutes)) for count, minutes in ((3, 29), (1, 30), (3, 30))}


async def suggestions(monkeypatch, provider, settings):
    suggestion = dict(one_sentence_summary=TITLE, suggestion_content=CLAIM, label="possible issue", relevant_file=PATH,
                      existing_code=HEAD.strip(), improved_code=ANCHOR.strip())
    feedback = dict(suggestion_score=8, why="fixture", relevant_lines_start=1, relevant_lines_end=1)
    replies = [yaml.safe_dump({"code_suggestions": [item]}) for item in (suggestion, suggestion, feedback)]
    complete = AsyncMock(side_effect=[(reply, "stop") for reply in replies])
    monkeypatch.setattr(pr_code_suggestions, "get_git_provider_with_context", lambda url: provider)
    tool = pr_code_suggestions.PRCodeSuggestions(URL, ai_handler=lambda: SimpleNamespace(chat_completion=complete))
    settings.data = {}
    await tool.run()
    assert [call.kwargs["model"] for call in complete.await_args_list] == [*MODELS, MODELS[0]]
    assert tool.ensemble_models_used == MODELS and tool.ensemble_consolidated
    assert all(HEAD.strip() in call.kwargs["user"] for call in complete.await_args_list)
    assert CLAIM in complete.await_args_list[-1].kwargs["user"]
    item, = tool.data["code_suggestions"]
    artifact = settings.data["artifact"]
    claim, fix = item["suggestion_content"].strip(), item["improved_code"].strip()
    if (item["score"] != 8 or TITLE not in artifact or not claim or claim not in artifact
            or not fix or f"\n+{fix}\n" not in artifact):
        raise ValueError("missing visible suggestion")
    return complete.await_count, dict(channel="improve", file=item["relevant_file"], start=item["relevant_lines_start"],
                                      end=item["relevant_lines_end"], claim=claim, fix=fix)


async def replay(monkeypatch, isolated, event, *, skip=False, missing=None, failure=False):
    """Shared PRA-8 controls. A missing artifact alone never establishes a skip."""
    settings, reject, _ = isolated
    provider = Provider(event, BASELINE, reject)
    freeze_clock(monkeypatch, pr_reviewer, event)
    fetched = mirror(monkeypatch, event, BASELINE, missing)
    monkeypatch.setattr(pr_reviewer, "get_git_provider_with_context", lambda url: provider)
    render = Mock(wraps=pr_reviewer.convert_to_markdown_v2)
    monkeypatch.setattr(pr_reviewer, "convert_to_markdown_v2", render)
    replies = [(REVIEW, "stop"), TimeoutError() if failure else (REVIEW, "stop"), (REVIEW, "stop")]
    complete = AsyncMock(side_effect=replies)
    push = event["action"] == "synchronize"
    handler = SimpleNamespace(chat_completion=complete)
    command = pr_reviewer.PRReviewer(URL, args=["-i"] if push else [], ai_handler=lambda: handler,
                                     **({"is_auto": True} if BASELINE else {}))
    assert command.vars["date"] == event["event"][:10]
    if push:
        scope = command.incremental
        if not scope.is_incremental or provider.previous_review.user.login != BOT:
            raise ValueError("unmatched anchor")
        assert scope.last_seen_commit_sha == event["commits"][0][0]
        assert [c.sha for c in scope.commits_range] == [c[0] for c in event["commits"][1:]]
        assert scope.first_new_commit_sha == event["commits"][1][0]
        gate = command._can_run_incremental_review
        decisions = []

        def record_gate():
            decisions.append(gate())
            return decisions[-1]

        monkeypatch.setattr(command, "_can_run_incremental_review", record_gate)
    await command.run()
    if push and decisions != [not skip]:
        raise ValueError("missing or unexpected incremental gate decision")
    calls = [call.kwargs for call in complete.await_args_list]
    artifact = settings.data.get("artifact")
    if skip:
        assert push and not calls and not fetched and not artifact and not command.prediction
        return len(calls), []

    if [call["model"] for call in calls] != [*MODELS, MODELS[0]] or not artifact:
        raise ValueError("incomplete review")
    assert calls[0]["user"] == calls[1]["user"] and calls[0]["system"] == calls[1]["system"]
    assert all(HEAD.strip() in c["user"] for c in calls)
    assert event["description"] in calls[0]["user"] and CLAIM in calls[2]["user"]
    if BASELINE:
        if command.ensemble_models_used != MODELS or not command.ensemble_consolidated:
            raise ValueError("degraded review")
    else:
        if not command._review_done or command._review_degraded or command._ensemble.consolidated != {0}:
            raise ValueError("degraded review")
        assert all(event["instructions"] in call["system"] for call in calls)
        assert not command.remaining_files_list and not command.partial_files_list
    if push:
        assert scope.first_new_commit_sha in artifact
    primary = (PRIMARY, "refs/pull/7/head" if BASELINE else event["head"], event["head"])
    expected = [primary, (SIBLING, "refs/pull/11/head", "c" * 40)]
    if missing:
        assert any(repo == missing for repo, _, _ in fetched)
        if not BASELINE:
            evidence = command.vars["repo_evidence"]
            assert not evidence if missing == PRIMARY else "partial scan" in evidence
    if fetched != expected:
        raise ValueError("unmatched evidence refs")
    if not all("PRIMARY_CALL" in c["user"] and "SIBLING_CALL" in c["user"] for c in calls):
        raise ValueError("missing evidence")
    if not BASELINE:
        assert all("completed scan" in c["user"] and "partial evidence" not in c["user"] for c in calls)

    # Use the post-filter renderer input, not member predictions or the pre-cap list.
    render.assert_called_once()
    issue, = render.call_args.args[0]["review"]["key_issues_to_review"]
    claim = issue["issue_content"].strip()
    if TITLE not in artifact or claim != CLAIM or claim not in artifact:
        raise ValueError("missing visible review finding")
    findings = [dict(channel="review", file=issue["relevant_file"], start=issue["start_line"], end=issue["end_line"],
                     claim=claim, fix="")]
    count = len(calls)
    if BASELINE and not push:
        extra, suggestion = await suggestions(monkeypatch, provider, settings)
        count += extra
        findings.append(suggestion)
    return count, findings


async def run_arm(monkeypatch, isolated, event, snapshot_sha256: str, revision: str) -> dict:
    """Run one verified event. The parent pins the envelope digest and actual source revision."""
    if not __debug__:
        raise RuntimeError("replay requires assertions")
    _, reject, profile = isolated
    for value, length in ((snapshot_sha256, 64), (revision, 40), (profile, 64)):
        if not isinstance(value, str) or len(value) != length or not re.fullmatch("[0-9a-f]+", value):
            raise ValueError("invalid replay pin")
    key = fingerprint(event)
    skip = key == SKIP_EVENT
    if not skip and key not in RUN_EVENTS:
        raise ValueError("expected a sealed synthetic event")
    started = perf_counter_ns()
    calls, findings = await replay(monkeypatch, isolated, event, skip=skip)
    elapsed_ms = (perf_counter_ns() - started) // 1_000_000
    reject.assert_not_called()
    return {
        "arm": "baseline" if BASELINE else "candidate", "snapshot_sha256": snapshot_sha256,
        "revision": revision, "profile_sha256": profile, "action": event["action"],
        "status": "skip" if skip else "ok", "calls": calls, "coverage_complete": not skip,
        "elapsed_ms": elapsed_ms, "tokens": None, "cost_usd": None, "findings": findings,
    }
