"""Run against the candidate or, separately, the reference fork (see PRA-8-profiles.md)."""

import json
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from pr_agent.algo.ai_handlers import litellm_ai_handler
from pr_agent.algo.types import FilePatchInfo
from pr_agent.config_loader import get_settings
from tests.replay.profiles.validate import effective_snapshot, load_profile, profile_settings

PROFILES = Path(__file__).resolve().parents[1] / "replay" / "profiles"
CANDIDATE = PROFILES / "candidate.toml"
BASELINE = PROFILES / "baseline.toml"
OPUS = "openai/claude-opus-5-5"
ASTRA = "openai/gpt-6.3-astra"

if find_spec("pr_agent.commands") is not None:
    from pr_agent.algo.pr_processing import OUTPUT_BUFFER_TOKENS_HARD_THRESHOLD
    from pr_agent.commands import pr_reviewer
    from pr_agent.config_loader import safe_request_cycle_context

    PROFILE = CANDIDATE
else:
    from pr_agent.algo.repo_context.context_builder import RepoContextBundle, RepoContextSnippet
    from pr_agent.tools import pr_reviewer
    from starlette_context import request_cycle_context as safe_request_cycle_context

    from pr_agent.algo.utils import get_max_tokens

    PROFILE = BASELINE


def test_comparison_policy():
    candidate = load_profile(CANDIDATE)
    baseline = load_profile(BASELINE)
    commands = ["/describe --pr_description.final_update_message=false", "/review"]
    assert candidate["github_app"]["pr_commands"] == commands
    assert baseline["github_app"]["pr_commands"] == [*commands, "/improve"]
    for profile in (candidate, baseline):
        assert profile["github_app"]["push_commands"] == ["/review -i"]
        reviewer = profile["pr_reviewer"]
        assert reviewer["num_max_findings"] == 2
        assert reviewer["minimal_commits_for_incremental_review"] == 3
        assert reviewer["minimal_minutes_for_incremental_review"] == 30
        assert reviewer["require_all_thresholds_for_incremental_review"] is False
    assert candidate["pr_reviewer"].items() >= baseline["pr_reviewer"].items()
    assert candidate["pr_code_suggestions"] == {"committable_code_suggestions": False, "extra_instructions": ""}
    assert baseline["pr_code_suggestions"]["suggestions_score_threshold"] == 8
    assert candidate["repo_evidence"]["repositories"] == ["org/primary", "org/sibling"]
    assert candidate["config"]["repo_context_sibling_repos"] == ["org/sibling"]
    assert baseline["repo_context"]["allowed_external_repo_urls"] == ["https://github.com/org/sibling.git"]


def test_reject_modified_profile(tmp_path):
    changed = tmp_path / PROFILE.name
    changed.write_bytes(PROFILE.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA-256"):
        load_profile(changed)


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(litellm_ai_handler.litellm, "turn_off_message_logging", PROFILE == BASELINE, raising=False)
    with safe_request_cycle_context({"settings": profile_settings(PROFILE)}):
        yield get_settings()


def test_effective_snapshot(settings):
    settings.set("config.unlisted", "not part of the snapshot")
    snapshot = effective_snapshot(PROFILE)
    assert snapshot["settings"] == load_profile(PROFILE)
    print(PROFILE.name, json.dumps(snapshot, sort_keys=True))


@pytest.mark.parametrize(("key", "value"), [
    ("config.publish_output", 0),  # equal to False, but not a boolean
    ("github_app.push_commands", "/review -i"),
    ("pr_reviewer.ensemble_models", []),
    ("litellm.turn_off_message_logging", False),
])
def test_reject_effective_drift(settings, key, value):
    settings.set(key, value)
    with pytest.raises(ValueError, match="mismatch"):
        effective_snapshot(PROFILE)


def test_cap_alone_does_not_resolve_aliases(settings):
    assert settings.config.max_model_tokens == 32000
    settings.set("config.custom_model_max_tokens", -1)
    resolve = (litellm_ai_handler.LiteLLMAIHandler().get_model_token_limits if PROFILE == CANDIDATE
               else get_max_tokens)
    for model in (OPUS, ASTRA):
        with pytest.raises(Exception, match="custom_model_max_tokens"):
            resolve(model)


async def test_budgeted_review_route(settings, monkeypatch):
    effective_snapshot(PROFILE)
    provider = MagicMock()
    provider.pr.title = "Change a constant"
    provider.get_files.return_value = ["app.py"]
    provider.get_num_of_files.return_value = 1
    provider.get_pr_file_paths.return_value = ["app.py"]
    provider.get_filtered_diff_file_names.return_value = []
    provider.get_pr_description.return_value = ("Synthetic change", [])
    provider.get_languages.return_value = {"Python": 100}
    provider.get_commit_messages.return_value = "Update x"
    provider.get_pr_branch.return_value = "feature"
    provider.get_pr_url.return_value = "https://example.invalid/org/primary/pull/1"
    provider.is_supported.return_value = False
    provider.get_diff_files.return_value = [
        FilePatchInfo("x = 1\n", "x = 2\n", "@@ -1 +1 @@\n-x = 1\n+x = 2", "app.py")
    ]
    monkeypatch.setattr(pr_reviewer, "get_git_provider_with_context", lambda url: provider)
    if PROFILE == CANDIDATE:
        monkeypatch.setattr(pr_reviewer, "build_repo_context", lambda provider: "SYSTEM_INSTRUCTIONS")
        monkeypatch.setattr(pr_reviewer, "build_repo_evidence", AsyncMock(return_value="SOURCE_EVIDENCE"))
    else:
        snippet = RepoContextSnippet("org/sibling", "org/sibling", "lib.py", 1, 1, "SOURCE_EVIDENCE")
        bundle = RepoContextBundle(status="ok", snippets=[snippet])
        monkeypatch.setattr(pr_reviewer.PRReviewer, "_build_repo_context_bundle", lambda self: bundle)
        # The fork does not consume the message-logging flag.
        monkeypatch.setattr(litellm_ai_handler, "get_logger", Mock())
        monkeypatch.setattr(pr_reviewer, "get_logger", Mock())

    reply = 'review:\n  key_issues_to_review: []\n  security_concerns: "No"\n'
    payload = {"choices": [{"message": {"content": reply}, "finish_reason": "stop"}]}
    response = MagicMock()
    response.__getitem__.side_effect = payload.__getitem__
    response.dict.return_value = payload
    completion = AsyncMock(return_value=response)
    monkeypatch.setattr(litellm_ai_handler, "acompletion", completion)
    command = pr_reviewer.PRReviewer(provider.get_pr_url())
    await command.run()
    calls = [call.kwargs for call in completion.await_args_list]
    assert [call["model"] for call in calls] == [OPUS, ASTRA, OPUS]
    assert all(call["reasoning_effort"] == "medium" for call in calls)
    assert all(call["api_base"] == "https://example.invalid/v1" for call in calls)
    assert calls[0]["messages"] == calls[1]["messages"]
    assert all("app.py" in call["messages"][-1]["content"] for call in calls)
    assert all("SOURCE_EVIDENCE" in call["messages"][-1]["content"] for call in calls)
    assert "P0/P1" in calls[0]["messages"][0]["content"]
    assert "No major issues detected" in settings.data["artifact"]
    if PROFILE == CANDIDATE:
        assert litellm_ai_handler.litellm.turn_off_message_logging is True
        ensemble = command._ensemble
        assert not ensemble.degraded and ensemble.consolidated == {0}
        assert set(ensemble.budgets) == {OPUS, ASTRA}
        for budget in [*ensemble.budgets.values(), ensemble.consolidation_budget]:
            assert budget.context_window == 32000
            limit = budget.input_token_limit(OUTPUT_BUFFER_TOKENS_HARD_THRESHOLD, preserve_minimum=True)
            assert 0 < budget.prompt_tokens < limit < 32000
        assert "SYSTEM_INSTRUCTIONS" in calls[0]["messages"][0]["content"]
    else:
        assert command.ensemble_consolidated
        assert get_max_tokens(OPUS) == get_max_tokens(ASTRA) == 32000
    provider.publish_comment.assert_not_called()
    provider.publish_persistent_comment.assert_not_called()
    provider.publish_persistent_comment_full.assert_not_called()
    provider.publish_labels.assert_not_called()
    provider._publish_check_run.assert_not_called()
    provider.auto_approve.assert_not_called()
    effective_snapshot(PROFILE)
