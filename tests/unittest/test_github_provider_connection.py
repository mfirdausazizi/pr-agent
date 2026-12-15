from http.client import RemoteDisconnected
from unittest.mock import MagicMock

import pytest
from github import GithubException
from requests.exceptions import ConnectionError

from pr_agent.git_providers.github_provider import GithubProvider


def test_provider_recovers_from_dropped_repo_connection(monkeypatch):
    client = MagicMock()
    repo = MagicMock()
    repo.get_pull.return_value.get_commits.return_value = [MagicMock()]
    client.get_repo.side_effect = [ConnectionError(RemoteDisconnected()), repo]
    monkeypatch.setattr(GithubProvider, "_get_github_client", lambda self: client)

    provider = GithubProvider("https://api.github.com/repos/example/project/pulls/42")

    assert provider.pr is repo.get_pull.return_value
    assert client.get_repo.call_count == 2
    repo.get_pull.assert_called_once_with(42)


@pytest.mark.parametrize("error, attempts", [(ConnectionError(), 2), (GithubException(403, {}, {}), 1)])
def test_provider_propagates_repo_failure(monkeypatch, error, attempts):
    client = MagicMock()
    client.get_repo.side_effect = error
    monkeypatch.setattr(GithubProvider, "_get_github_client", lambda self: client)

    with pytest.raises(type(error)):
        GithubProvider("https://api.github.com/repos/example/project/pulls/42")

    assert client.get_repo.call_count == attempts
