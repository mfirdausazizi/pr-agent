"""Offline review orchestration, including the request boundary but no live completions."""

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import yaml

from pr_agent.algo.ai_handlers import litellm_ai_handler
from pr_agent.algo.cli_args import CliArgs
from pr_agent.algo.comment_identity import PRReviewIdentity
from pr_agent.algo.ensemble import resolve_ensemble_config
from pr_agent.algo.pr_processing import PackedPRDiffs
from pr_agent.algo.review_finding_state import parse_review_state, reconcile_review_findings, serialize_review_state
from pr_agent.algo.run_details import command_failed, get_run_details
from pr_agent.algo.types import FilePatchInfo
from pr_agent.commands import pr_reviewer
from pr_agent.config_loader import get_settings, safe_request_cycle_context
from pr_agent.config_security import is_repo_host_only_key
from pr_agent.git_providers.github_provider import GithubProvider

FIRST = "openai/claude-opus-5-5"
SECOND = "openai/gpt-6.3-astra"


def review(*titles):
    issues = [dict(relevant_file="app.py", start_line=1, end_line=1, issue_header=title,
                   issue_content=f"Trigger for {title}") for title in titles]
    return yaml.safe_dump({"review": {"key_issues_to_review": issues, "security_concerns": "No"}})


class Handler:
    def __init__(self):
        self.chat_completion = AsyncMock(return_value=(review(), "stop"))

    def get_model_token_limits(self, model, **kwargs):
        return (32000, None) if model == FIRST else (64000, 16000)

    def prompt_cache_active(self, *args, **kwargs):
        return False


@pytest.fixture
def setup_review(monkeypatch):
    base = get_settings(use_context=False)
    _ = base.config
    settings = deepcopy(base)
    for key, value in {
        "config.model": FIRST, "config.fallback_models": [SECOND], "config.ensemble_models": [FIRST, SECOND],
        "config.ensemble_consolidator_model": FIRST, "config.is_auto_command": True, "config.publish_output": True,
        "config.propagate_command_errors": True, "config.enable_auto_approval": False,
        "pr_reviewer.num_max_findings": 2, "pr_reviewer.require_security_review": True,
        "pr_reviewer.enable_review_coverage_footer": True, "pr_reviewer.min_finding_confidence": 0,
    }.items():
        settings.set(key, value)
    for flag in ("persistent_comment", "persistent_finding_state", "inline_key_issues", "enable_risk_checks",
                 "require_ticket_analysis_review", "require_tests_review", "require_estimate_effort_to_review",
                 "require_merge_recommendation", "per_commit_review", "enable_large_pr_chunking", "enable_help_text"):
        settings.set(f"pr_reviewer.{flag}", False)
    provider = MagicMock()
    provider.pr.title = "Small change"
    provider.get_pr_description.return_value = ("Description", [])
    provider.get_files.return_value = ["app.py"]
    provider.get_num_of_files.return_value = 1
    provider.get_languages.return_value = {"Python": 100}
    provider.get_commit_messages.return_value = "full history"
    provider.get_pr_branch.return_value = "feature"
    provider.get_pr_file_paths.return_value = ["app.py"]
    provider.get_filtered_diff_file_names.return_value = []
    provider.get_diff_files.return_value = [
        FilePatchInfo("x = 1\n", "x = 2\n", "@@ -1 +1 @@\n-x = 1\n+x = 2", "app.py")
    ]
    provider.is_supported.return_value = False
    provider.supports_review_comment_identity.return_value = True
    provider.supports_review_finding_state.return_value = False
    provider.should_publish_review_as_thread.return_value = False
    provider.get_pr_url.return_value = "https://example.org/pull/1"
    monkeypatch.setattr(pr_reviewer, "get_git_provider_with_context", lambda url: provider)
    monkeypatch.setattr(pr_reviewer, "build_repo_context", lambda provider: "SYSTEM_CONTEXT")
    monkeypatch.setattr(pr_reviewer, "push_outputs_async", AsyncMock())
    monkeypatch.setattr(pr_reviewer, "github_action_output", Mock())
    with safe_request_cycle_context({"settings": settings}):
        yield settings, provider


def reviewer(args=None):
    return pr_reviewer.PRReviewer("https://example.org/pull/1", args=args, ai_handler=Handler)


@pytest.mark.parametrize("second", [SECOND, "openai/gpt-6.1-sol"])
async def test_compatible_route_and_medium_reasoning_at_litellm_boundary(setup_review, monkeypatch, second):
    settings, provider = setup_review
    settings.set("config.ensemble_models", f"{FIRST}, {second}")
    settings.set("config.additional_reasoning_effort_models", [FIRST, second])
    settings.set("config.reasoning_effort", "medium")
    settings.set("config.custom_model_max_tokens", 32000)
    settings.set("openai.api_base", "https://example.invalid/v1")
    response = MagicMock()
    payload = {"choices": [{"message": {"content": review()}, "finish_reason": "stop"}]}
    response.__getitem__.side_effect = payload.__getitem__
    response.dict.return_value = payload
    completion = AsyncMock(return_value=response)
    monkeypatch.setattr(litellm_ai_handler, "acompletion", completion)
    command = pr_reviewer.PRReviewer("https://example.org/pull/1")
    await command.run()
    calls = [call.kwargs for call in completion.await_args_list]
    assert [call["model"] for call in calls] == [FIRST, second, FIRST]
    assert all(call["reasoning_effort"] == "medium" for call in calls)
    assert all(call["api_base"] == "https://example.invalid/v1" for call in calls)
    assert calls[0]["messages"] == calls[1]["messages"]
    assert "Independent reviews (JSON)" in calls[2]["messages"][-1]["content"]
    provider.publish_comment.assert_called_once()
    assert get_run_details().models_used == [FIRST, second]
    assert not get_run_details().fallback_used


@pytest.mark.parametrize("evidence", [None, "USER_EVIDENCE {{ untrusted }}"])
async def test_frozen_inputs_incremental_identity_and_single_publication(setup_review, evidence, monkeypatch):
    settings, provider = setup_review
    settings.set("repo_evidence.enabled", bool(evidence))
    monkeypatch.setattr(pr_reviewer, "build_repo_evidence", AsyncMock(return_value=evidence))
    command = reviewer(["-i"])
    command.incremental.first_new_commit = Mock(sha="b" * 40)
    command.incremental.commits_range = [command.incremental.first_new_commit]
    provider.incremental = command.incremental
    provider.unreviewed_files_map = {"app.py": True}
    command.vars["previous_findings"] = "earlier issue"
    completion = command.ai_handler.chat_completion
    completion.side_effect = [(review("A", "B"), "stop"), (review("B", "C"), "stop"),
                              (review("B", "B", "A", "C"), "stop")]
    await command.run()
    first, second, combined = [call.kwargs for call in completion.await_args_list]
    assert first["system"] == second["system"] and first["user"] == second["user"]
    for call in (first, second, combined):
        assert "SYSTEM_CONTEXT" in call["system"] and "USER_EVIDENCE" not in call["system"]
        assert (evidence in call["user"] if evidence else "USER_EVIDENCE" not in call["user"])
        assert "earlier issue" in call["user"] and "app.py" in call["user"] and "full history" not in call["user"]
    assert "Trigger for A" not in second["user"] and "Trigger for C" not in first["user"]
    assert "Trigger for A" in combined["user"] and "Trigger for C" in combined["user"]
    provider.publish_comment.assert_called_once()
    provider.publish_structured_review.assert_called_once()
    issues = provider.publish_structured_review.call_args.args[0]["review"]["key_issues_to_review"]
    assert [issue["issue_header"] for issue in issues] == ["B", "A"]
    assert len(command.review_all_issues) == 3
    body = provider.publish_comment.call_args.args[0]
    assert PRReviewIdentity.INCREMENTAL.value in body and "b" * 40 in body
    provider.get_pr_head_sha.return_value = "a" * 40
    provider.max_comment_chars = 65536
    provider.limit_output_characters.side_effect = lambda body, limit: body[:limit]
    assert '"reviewed_head_sha":"' + "a" * 40 + '"' in GithubProvider._publishable_comment(provider, body)
    assert not command._review_degraded


@pytest.mark.parametrize("bad", [TimeoutError(), ("", "stop"), ("review: {other: 1}", "stop"), (review(), "length")])
async def test_one_valid_member_forces_visible_warning_even_when_quiet(setup_review, bad):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    settings.set("pr_reviewer.publish_output_no_suggestions", False)
    command = reviewer()
    command.ai_handler.chat_completion.side_effect = [bad, (review(), "stop")]
    await command.run()
    assert command.ai_handler.chat_completion.await_count == 2
    assert command._review_degraded and get_run_details().models_used == [SECOND]
    provider.publish_comment.assert_called_once()
    body = provider.publish_comment.call_args.args[0]
    assert "Incomplete ensemble" in body and f"`{FIRST}` 0/1" in body and f"`{SECOND}` 1/1" in body
    assert provider.publish_structured_review.call_args.args[0]["ensemble"]["consolidated_chunks"] == 0


@pytest.mark.parametrize("member_style, selected_style", [("|-", "|"), ("|", "|-")])
async def test_consolidation_keeps_member_prose_across_yaml_line_endings(setup_review, member_style, selected_style):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    command = reviewer()

    def answer(style):
        return f"""review:
  key_issues_to_review:
    - relevant_file: app.py
      start_line: 1
      end_line: 1
      issue_header: {style}
        A
      issue_content: {style}
        Trigger for A
  security_concerns: 'No'
"""

    member = answer(member_style)
    command.ai_handler.chat_completion.side_effect = [
        (review(), "stop"), (member, "stop"), (answer(selected_style), "stop"),
    ]
    await command.run()
    result = provider.publish_structured_review.call_args.args[0]
    assert result["ensemble"]["consolidated_chunks"] == 1 and not command._review_degraded
    assert result["review"]["key_issues_to_review"] == yaml.safe_load(member)["review"]["key_issues_to_review"]


@pytest.mark.parametrize("change", [
    {"issue_content": "Different trigger"}, {"issue_header": "a"}, {"issue_content": "Trigger  for A"},
    {"issue_content": "Trigger for A\n\n"}, {"relevant_file": "app.py\n"}, {"start_line": 2, "end_line": 2},
    {"confidence": 9}, {"existing_code": "x = 2\n"}, {"improved_code": "x = 3\n"},
])
async def test_consolidation_rejects_changed_finding_fields(setup_review, change):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    command = reviewer()
    member = yaml.safe_load(review("A"))
    member["review"]["key_issues_to_review"][0].update(existing_code="x = 2", improved_code="x = 3")
    selected = deepcopy(member)
    selected["review"]["key_issues_to_review"][0].update(change)
    command.ai_handler.chat_completion.side_effect = [
        (yaml.safe_dump(member), "stop"), (review("B"), "stop"), (yaml.safe_dump(selected), "stop"),
    ]
    await command.run()
    assert command._review_degraded and "Incomplete ensemble" in provider.publish_comment.call_args.args[0]
    assert command.review_all_issues[0] == member["review"]["key_issues_to_review"][0]
    assert [issue["issue_header"] for issue in command.review_all_issues] == ["A", "B"]


@pytest.mark.parametrize("bad", [TimeoutError(), ("", "stop"), (review("invented"), "stop")])
async def test_consolidation_failure_merges_valid_members_without_losing_identity(setup_review, bad):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    command = reviewer()
    first = yaml.safe_load(review("A"))
    first["review"].update(score=90, relevant_tests="Yes")
    command.ai_handler.chat_completion.side_effect = [
        (yaml.safe_dump(first, sort_keys=False), "stop"), (review("A", "B"), "stop"), bad,
    ]
    await command.run()
    assert [issue["issue_header"] for issue in command.review_all_issues] == ["A", "B"]
    fields = list(provider.publish_structured_review.call_args.args[0]["review"])
    assert fields.index("security_concerns") < fields.index("score") < fields.index("relevant_tests")
    assert command._review_degraded and "Incomplete ensemble" in provider.publish_comment.call_args.args[0]


async def test_all_fail_or_cancel_never_publish_a_clean_review(setup_review):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    command = reviewer()
    command.ai_handler.chat_completion.side_effect = [TimeoutError(), ("", "stop")]
    await command.run()
    assert command_failed() and not get_run_details().models_used
    assert command.ai_handler.chat_completion.await_count == 2
    command.ai_handler.chat_completion.side_effect = [asyncio.CancelledError(), (review(), "stop")]
    with pytest.raises(asyncio.CancelledError):
        await command.run()
    provider.publish_comment.assert_not_called()
    provider.publish_structured_review.assert_not_called()


async def test_shared_chunk_plan_partial_coverage_and_actual_counts(setup_review, monkeypatch):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    settings.set("pr_reviewer.enable_large_pr_chunking", True)
    plan = Mock(return_value=PackedPRDiffs(["chunk-A", "chunk-B", "chunk-C"], ["left.py"], ["clip.py"]))
    monkeypatch.setattr(pr_reviewer, "get_pr_multi_diffs", plan)
    monkeypatch.setattr(pr_reviewer, "get_pr_diff", lambda *args, **kwargs: ("short", ["left.py"]))
    command = reviewer()

    async def respond(model, user, **kwargs):
        if "chunk-B" in user:
            raise TimeoutError
        return (review("A", "shared") if "chunk-A" in user else review("shared", "C")), "stop"

    completion = command.ai_handler.chat_completion
    completion.side_effect = respond
    await command.run()
    plan.assert_called_once()
    assert plan.call_args.args[2] == SECOND  # its input ceiling beats the larger context window
    members = [c.kwargs for c in completion.await_args_list if "Independent reviews (JSON)" not in c.kwargs["user"]]
    assert len(members) == 6 and completion.await_count == 8
    for chunk in plan.return_value.chunks:
        pair = [c for c in members if chunk in c["user"]]
        assert [c["model"] for c in pair] == [FIRST, SECOND]
        assert pair[0]["user"] == pair[1]["user"]
    provider.publish_comment.assert_called_once()
    data = provider.publish_structured_review.call_args.args[0]
    assert data["ensemble"] == {"members": {FIRST: 2, SECOND: 2}, "consolidator": FIRST,
                                "consolidated_chunks": 2, "total_chunks": 3}
    assert data["coverage"] == {"total_chunks": 3, "failed_chunks": 1, "files_not_reviewed": ["left.py"],
                                "files_partially_reviewed": ["clip.py"]}
    assert len(data["review"]["key_issues_to_review"]) == 2
    assert len(command.review_all_issues) == 3
    assert "Incomplete ensemble" in provider.publish_comment.call_args.args[0]


async def test_real_chunk_packing_leaves_room_for_both_answers(setup_review, monkeypatch):
    settings, provider = setup_review
    settings.set("pr_reviewer.enable_large_pr_chunking", True)
    monkeypatch.setattr(Handler, "get_model_token_limits", lambda self, model, **kwargs: (12000, None))
    source = "x = 1\n" * 1500
    provider.get_diff_files.return_value = [
        FilePatchInfo("", source, "@@ -0,0 +1,1500 @@\n" + "+x = 1\n" * 1500, "large.py")
    ]
    command = reviewer()
    answer = yaml.safe_load(review())
    answer["review"]["security_concerns"] = "context " * 800
    command.ai_handler.chat_completion.return_value = (yaml.safe_dump(answer), "stop")
    await command.run()
    assert command.partial_files_list == ["large.py"]
    assert command.ai_handler.chat_completion.await_count == 3
    assert not command._review_degraded


async def test_no_over_budget_consolidation_or_silent_clipping(setup_review, monkeypatch):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    settings.set("pr_reviewer.ensemble_consolidator_model", "openai/small")
    monkeypatch.setattr(Handler, "get_output_token_reserve",
                        lambda self, model, default: 63999 if model == "openai/small" else default, raising=False)
    command = reviewer()
    await command.run()
    assert command.ai_handler.chat_completion.await_count == 2
    assert command._review_degraded and "0/1 chunks" in provider.publish_comment.call_args.args[0]


async def test_skipped_incremental_scope_spends_no_predictions(setup_review):
    settings, provider = setup_review
    command = reviewer(["-i"])
    command.incremental.commits_range = ["a"]
    settings.set("pr_reviewer.minimal_commits_for_incremental_review", 3)
    settings.set("pr_reviewer.require_all_thresholds_for_incremental_review", True)
    await command.run()
    command.ai_handler.chat_completion.assert_not_called()
    provider.publish_comment.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "limit", "dropped", "complete"])
async def test_resolution_requires_complete_uncapped_members_and_no_dropped_findings(setup_review, monkeypatch, case):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    settings.set("pr_reviewer.persistent_comment", True)
    settings.set("pr_reviewer.persistent_finding_state", True)
    provider.supports_review_finding_state.return_value = True
    provider.is_supported.side_effect = lambda feature: feature == "get_issue_comments"
    provider.get_pr_head_sha.return_value = "new-head"
    provider.publish_persistent_comment_full.return_value = True
    previous = reconcile_review_findings(
        None, [{"body": "Previously active", "path": "app.py", "line_start": 1, "line_end": 1}],
        allow_resolution=True, head_sha="old-head",
    ).state
    monkeypatch.setattr(pr_reviewer.PRReviewer, "_load_review_finding_state",
                        lambda self: parse_review_state(serialize_review_state(previous)))
    command = reviewer()
    first = {"missing": TimeoutError(), "limit": (review("A", "B"), "stop"),
             "dropped": (review("A"), "stop"), "complete": (review(), "stop")}[case]
    second = review("A", "B") if case == "limit" else review()
    command.ai_handler.chat_completion.side_effect = [first, (second, "stop"), (second, "stop")]
    await command.run()
    assert command._review_degraded is (case == "missing")
    assert bool(command._review_state_result.resolved_ids) is (case == "complete")
    assert command._review_state_result.state["last_run"]["complete"] is (case == "complete")
    provider.publish_persistent_comment_full.assert_called_once()
    provider.publish_comment.assert_not_called()


async def test_degraded_review_cannot_grant_a_clean_verdict(setup_review, monkeypatch):
    settings, provider = setup_review
    settings.set("config.propagate_command_errors", False)
    settings.set("config.enable_auto_approval", True)
    settings.set("pr_reviewer.require_merge_recommendation", True)
    monkeypatch.setattr(pr_reviewer, "compute_merge_verdict", lambda *args, **kwargs: {
        "recommendation": "no_concerns_found", "checks": [], "decided_by": [],
    })
    command = reviewer()
    clean = yaml.safe_load(review())
    clean["review"].update(merge_recommendation="no_concerns_found", risk_level="low")
    command.ai_handler.chat_completion.side_effect = [TimeoutError(), (yaml.safe_dump(clean), "stop")]
    await command.run()
    assert command._merge_recommendation_status == "needs_review"
    provider.auto_approve.assert_not_called()


async def test_reviewer_opt_out_preserves_normal_chain(setup_review):
    settings, provider = setup_review
    settings.set("pr_reviewer.ensemble_models", [])
    command = reviewer()
    command.ai_handler.chat_completion.side_effect = [TimeoutError(), (review(), "stop")]
    await command.run()
    assert [c.kwargs["model"] for c in command.ai_handler.chat_completion.await_args_list] == [FIRST, SECOND]
    assert get_run_details().fallback_used and "Ensemble" not in provider.publish_comment.call_args.args[0]
    assert "ensemble" not in provider.publish_structured_review.call_args.args[0]


@pytest.mark.parametrize("invalid", [42, [FIRST], [FIRST, FIRST], [FIRST, SECOND, "third"], [FIRST, 42]])
def test_invalid_config_does_not_become_a_single_model_success(setup_review, invalid):
    settings, _ = setup_review
    settings.set("pr_reviewer.ensemble_models", invalid)
    with pytest.raises(ValueError, match="ensemble_models"):
        resolve_ensemble_config("pr_reviewer")


@pytest.mark.parametrize("section", ["config", "pr_reviewer"])
@pytest.mark.parametrize("key", ["ensemble_models", "ensemble_consolidator_model"])
def test_host_only_routing(section, key):
    assert is_repo_host_only_key(section, key)
    assert not CliArgs.validate_user_args([f"--{section}.{key}=other"])[0]
