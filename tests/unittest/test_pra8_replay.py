"""Run against each pinned tree separately; see PRA-8-replay.md. Synthetic completions only."""

import os
import socket
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from starlette_context import request_cycle_context

from pr_agent.config_loader import get_settings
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
OFF = ("config.publish_output", "config.publish_output_progress", "config.enable_auto_approval",
       "github.publish_as_check_run", "github_action_config.enable_output", "push_outputs.enable")


def unit_profile():
    # Minimal unit-test settings, not the profile to use for an actual comparison.
    settings = {
        "config": dict(model=MODELS[0], ensemble_models=MODELS, ensemble_consolidator_model=MODELS[0],
                       reasoning_effort="medium", max_model_tokens=32000, custom_model_max_tokens=32000,
                       repo_context_sibling_repos=[SIBLING]),
        "pr_reviewer": dict(minimal_commits_for_incremental_review=3, minimal_minutes_for_incremental_review=30,
                            require_all_thresholds_for_incremental_review=False, num_max_findings=2,
                            require_ticket_analysis_review=False, enable_risk_checks=False,
                            require_tests_review=False, require_estimate_effort_to_review=False),
        "litellm": dict(turn_off_message_logging=True),
    }
    if BASELINE:
        settings["repo_context"] = dict(enabled=True, include_related_prs=True, include_external_repos=True,
                                        allowed_external_repo_urls=[f"https://github.com/{SIBLING}.git"])
        settings["pr_code_suggestions"] = dict(suggestions_score_threshold=8, publish_output_no_suggestions=False)
    else:
        settings["repo_evidence"] = dict(enabled=True, include_related_prs=True, repositories=[PRIMARY, SIBLING])
    return settings


@pytest.fixture
def isolated(monkeypatch):
    arm = "baseline" if BASELINE else "candidate"
    assert os.getenv("PRA8_ARM", arm) == arm and Path(pr_reviewer.__file__).resolve().is_relative_to(Path.cwd())
    attempts = []

    def reject(operation, *args, **kwargs):
        attempts.append(str(operation))
        raise AssertionError("side effect")

    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket, "getaddrinfo", reject)
    if not BASELINE:
        monkeypatch.setattr("pr_agent.algo.run_output._send_output", reject)
    explicit = os.getenv("PRA8_PROFILE")
    if explicit:
        from tests.replay.profiles.validate import effective_snapshot, profile_settings

        path = Path(explicit)
        assert path.name == f"{arm}.toml", "wrong replay arm"
        settings = profile_settings(path)
    else:
        base = get_settings(use_context=False)
        _ = base.config
        settings = deepcopy(base)
        for section, values in unit_profile().items():
            for key, value in values.items():
                settings.set(f"{section}.{key}", value)
    with request_cycle_context({"settings": settings}):
        digest = effective_snapshot(path)["sha256"] if explicit else "unit-only"
        for key in OFF:
            settings.set(key, False)
        settings.set("config.is_auto_command", True)
        settings.data = {}
        assert settings.config.max_model_tokens == settings.config.custom_model_max_tokens == 32000
        assert settings.config.reasoning_effort == "medium"
        try:
            yield settings, reject, digest
        finally:
            assert not attempts, f"blocked side effects: {attempts}"
            assert all(get_settings().get(key) is False for key in OFF)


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
    assert [s["score"] for s in tool.data["code_suggestions"]] == [8] and TITLE in settings.data["artifact"]


async def replay(monkeypatch, isolated, event, *, skip=False, missing=None, failure=False):
    settings, reject, digest = isolated
    provider = Provider(event, BASELINE, reject)
    freeze_clock(monkeypatch, pr_reviewer, event)
    fetched = mirror(monkeypatch, event, BASELINE, missing)
    monkeypatch.setattr(pr_reviewer, "get_git_provider_with_context", lambda url: provider)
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
        # An early exception swallowed by run() must not look like a threshold skip.
        gate = command._can_run_incremental_review
        decisions = []

        def record_gate():
            decisions.append(gate())
            return decisions[-1]

        monkeypatch.setattr(command, "_can_run_incremental_review", record_gate)
    await command.run()
    if push:
        assert decisions == [not skip]
    calls = [call.kwargs for call in complete.await_args_list]
    artifact = settings.data.get("artifact")
    if skip:
        assert not calls and not fetched and not artifact and not command.prediction
    else:
        if [call["model"] for call in calls] != [*MODELS, MODELS[0]] or not artifact:
            raise ValueError("incomplete review")
        assert calls[0]["user"] == calls[1]["user"] and calls[0]["system"] == calls[1]["system"]
        assert all(HEAD.strip() in c["user"] for c in calls)
        assert event["description"] in calls[0]["user"]
        if BASELINE:
            assert command.ensemble_models_used == MODELS and command.ensemble_consolidated
        else:
            assert command._review_done and not command._review_degraded and command._ensemble.consolidated == {0}
            assert all(event["instructions"] in call["system"] for call in calls)
            assert not command.remaining_files_list and not command.partial_files_list
        assert TITLE in artifact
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
        elif not push:
            await suggestions(monkeypatch, provider, settings)
    print(f"PRA8_PAIR {fingerprint(event)} {'skip' if skip else 'run'} profile={digest}")


@pytest.mark.parametrize(("count", "minutes", "skip"), [(0, 0, False), (2, 29, True), (3, 29, False), (1, 30, False)])
async def test_replay(monkeypatch, isolated, count, minutes, skip):
    await replay(monkeypatch, isolated, snapshot(count, minutes), skip=skip)


@pytest.mark.parametrize("missing", [PRIMARY, SIBLING])
async def test_unavailable_or_partial_is_not_clean(monkeypatch, isolated, missing):
    with pytest.raises(ValueError, match="unmatched evidence refs|missing evidence"):
        await replay(monkeypatch, isolated, snapshot(0, 0), missing=missing)


async def test_harness_rejects_mismatched_sibling_revision_label(monkeypatch, isolated):
    event = snapshot(0, 0)
    repo, ref, _, files = event["related"]
    event["related"] = (repo, ref, "e" * 40, files)
    with pytest.raises(ValueError, match="unmatched evidence refs"):
        await replay(monkeypatch, isolated, event)


async def test_failed_member_is_not_clean(monkeypatch, isolated):
    with pytest.raises(ValueError, match="incomplete review"):
        await replay(monkeypatch, isolated, snapshot(0, 0), failure=True)


@pytest.mark.parametrize(("key", "message"), [("head", "head mismatch"), ("agent", "unmatched anchor"),
                                              ("event", "future input")])
async def test_unmatched_event(monkeypatch, isolated, key, message):
    event = snapshot(3, 29)
    if key == "agent":
        event["comments"][0] = ("not-the-agent", *event["comments"][0][1:])
    else:
        event[key] = "2020-01-01T00:00:00+00:00" if key == "event" else "d" * 40
    with pytest.raises(ValueError, match=message):
        await replay(monkeypatch, isolated, event)
