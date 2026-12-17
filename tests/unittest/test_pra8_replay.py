"""Run against each pinned tree separately; see PRA-8-replay.md. Synthetic completions only."""

import os
import socket
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
from starlette_context import request_cycle_context

from pr_agent.config_loader import get_settings
from tests.replay.pra8 import PRIMARY, SIBLING, fingerprint, snapshot
from tests.replay.shadow_runner import BASELINE, MODELS, pr_reviewer, replay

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
    reject = Mock(side_effect=AssertionError("side effect"))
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
            reject.assert_not_called()
            assert all(get_settings().get(key) is False for key in OFF)


@pytest.mark.parametrize(("count", "minutes", "skip"), [(0, 0, False), (2, 29, True), (3, 29, False), (1, 30, False)])
async def test_replay(monkeypatch, isolated, count, minutes, skip):
    event = snapshot(count, minutes)
    await replay(monkeypatch, isolated, event, skip=skip)
    print(f"PRA8_PAIR {fingerprint(event)} {'skip' if skip else 'run'} profile={isolated[2]}")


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
