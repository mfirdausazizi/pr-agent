"""Exercise GitHub event dispatch through real provider lookup and command selection, without network or writes."""

from copy import deepcopy
from http.client import RemoteDisconnected
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from github import GithubException
from requests.exceptions import ConnectionError as RequestsConnectionError

from pr_agent.commands.pr_description import PRDescription
from pr_agent.commands.pr_reviewer import PRReviewer
from pr_agent.config_loader import get_settings, safe_request_cycle_context
from pr_agent.git_providers import github_provider as gp
from pr_agent.servers import github_app

URL = "https://api.github.com/repos/org/repo/pulls/7"


@pytest.fixture
def delivery(monkeypatch):
    settings = deepcopy(get_settings())
    settings.set("config.git_provider", "github")
    settings.set("config.publish_output", False)
    settings.set("config.use_repo_settings_file", True)
    settings.set("github.api_retries", 0)
    settings.set("github_app.handle_pr_actions", ["opened", "reopened", "ready_for_review"])
    settings.set("github_app.handle_push_trigger", True)
    settings.set("github_app.pr_commands", [
        "/describe --pr_description.final_update_message=false", "/review", "/improve",
    ])
    settings.set("github_app.push_commands", ["/review -i", "/improve"])
    monkeypatch.setenv("PR_REVIEWER__NUM_MAX_FINDINGS", "2")
    monkeypatch.setenv("PR_REVIEWER__REQUIRE_TESTS_REVIEW", "false")
    monkeypatch.setenv("PR_REVIEWER__REQUIRE_SECURITY_REVIEW", "true")
    repo = (b"[pr_reviewer]\nnum_max_findings=7\nrequire_tests_review=true\nrequire_security_review=false\n"
            b"enable_intro_text=false\n")
    pr = Mock(title="Change", html_url="https://github.com/org/repo/pull/7")
    pr.head.sha = "after"
    pr.get_commits.return_value = [SimpleNamespace(sha="after", parents=[])]
    lookup = Mock(return_value=pr)
    sleep = Mock()
    monkeypatch.setattr(gp, "_pr_lookup_sleep", sleep)
    monkeypatch.setattr(gp.GithubProvider, "_get_github_client", Mock())
    monkeypatch.setattr(gp.GithubProvider, "_get_pr", lookup)
    monkeypatch.setattr(gp.GithubProvider, "get_repo_settings", Mock(return_value=repo))
    monkeypatch.setattr(gp.GithubProvider, "add_eyes_reaction", Mock())
    monkeypatch.setattr(gp.GithubProvider, "react_to_outcome", Mock())
    commands = []

    async def create_command(self, command_class, pr_url, args):
        assert pr_url == URL
        assert get_settings().config.publish_output is False
        policy = get_settings().pr_reviewer
        assert policy.num_max_findings == 2 and policy.require_tests_review is False
        assert policy.require_security_review is True
        assert policy.enable_intro_text is False  # An unpinned repo setting still took effect.
        if command_class is PRDescription:
            assert get_settings().pr_description.final_update_message is False
        commands.append((command_class, args))
        return SimpleNamespace(run=AsyncMock())

    monkeypatch.setattr(github_app.PRAgent, "_create_command", create_command)
    body = {
        "sender": {"login": "alice", "id": 1, "type": "User"}, "repository": {"full_name": "org/repo"},
        "pull_request": {"url": URL, "state": "open", "title": "Change", "draft": False,
                         "created_at": "2026-01-01", "updated_at": "2026-01-02"},
        "before": "before", "after": "after",
    }
    with safe_request_cycle_context({"settings": settings}):
        yield SimpleNamespace(body=body, lookup=lookup, sleep=sleep, commands=commands, pr=pr)
    pr.create_issue_comment.assert_not_called()
    pr.create_review.assert_not_called()


@pytest.mark.parametrize("action", ["opened", "reopened", "ready_for_review", "synchronize", "created"])
async def test_webhook_dispatch_after_disconnect_and_502(delivery, action):
    delivery.lookup.side_effect = [
        RequestsConnectionError(RemoteDisconnected("connection closed")), GithubException(502), delivery.pr,
    ]
    body = dict(delivery.body, action=action)
    event = "pull_request"
    if action == "created":
        event = "issue_comment"
        body["issue"] = {"pull_request": body.pop("pull_request")}
        body["comment"] = {"id": 9, "body": "/review"}
        expected = [(PRReviewer, [])]
    elif action == "synchronize":
        expected = [(PRReviewer, ["-i"])]
    else:
        expected = [(PRDescription, []), (PRReviewer, [])]

    await github_app.handle_request(body, event)

    assert delivery.sleep.call_args_list == [call(1), call(2)]
    assert delivery.lookup.call_count == 3
    assert delivery.commands == expected


@pytest.mark.parametrize(("status", "waits"), [(403, []), (502, [1, 2, 4])])
async def test_failed_open_reports_failure_without_running_commands(delivery, status, waits):
    delivery.lookup.side_effect = GithubException(status)
    body = dict(delivery.body, action="opened")

    assert await github_app._dispatch_request(body, "pull_request", "opened") is False
    assert delivery.sleep.call_args_list == [call(delay) for delay in waits]
    assert delivery.lookup.call_count == len(waits) + 1
    assert not delivery.commands
