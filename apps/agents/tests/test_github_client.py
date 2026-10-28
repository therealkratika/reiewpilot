from unittest.mock import Mock

import pytest
import requests
from app.github_client import GitHubAPIError, GitHubClient, GitHubCommitOutcomeUnknown


def test_missing_token_is_reported():
    with pytest.raises(GitHubAPIError, match="GITHUB_TOKEN is not configured"):
        GitHubClient(token="")._headers()


@pytest.mark.parametrize("value", ["../other", "owner/repo", r"owner\repo", ""])
def test_invalid_identifier_is_rejected(value):
    with pytest.raises(ValueError):
        GitHubClient._identifier(value, "owner")


def test_get_pull_files_fetches_multiple_pages(monkeypatch):
    client = GitHubClient(token="test-token")
    first_page = Mock()
    first_page.ok = True
    first_page.json.return_value = [{"filename": f"file_{i}.py"} for i in range(100)]
    second_page = Mock()
    second_page.ok = True
    second_page.json.return_value = [{"filename": "file_100.py"}]
    responses = [first_page, second_page]
    calls = []

    def fake_get(url, **kwargs):
        calls.append(kwargs["params"]["page"])
        return responses.pop(0)

    monkeypatch.setattr("app.github_client.requests.get", fake_get)

    files = client.get_pull_files("acme", "widgets", 1)

    assert len(files) == 101
    assert calls == [1, 2]


def test_get_pull_reviews_returns_reviews(monkeypatch):
    client = GitHubClient(token="test-token")
    response = Mock()
    response.ok = True
    response.json.return_value = [{"id": 10, "state": "COMMENTED"}]
    monkeypatch.setattr(
        "app.github_client.requests.get",
        lambda *args, **kwargs: response,
    )

    reviews = client.get_pull_reviews("acme", "widgets", 1)

    assert reviews == [{"id": 10, "state": "COMMENTED"}]


def test_get_pull_reviews_fetches_all_pages(monkeypatch):
    client = GitHubClient(token="test-token")
    first_page = Mock()
    first_page.ok = True
    first_page.json.return_value = [{"id": review_id} for review_id in range(100)]
    second_page = Mock()
    second_page.ok = True
    second_page.json.return_value = [{"id": 100}]
    responses = [first_page, second_page]
    pages = []

    def fake_get(url, **kwargs):
        pages.append(kwargs["params"]["page"])
        return responses.pop(0)

    monkeypatch.setattr("app.github_client.requests.get", fake_get)

    reviews = client.get_pull_reviews("acme", "widgets", 1)

    assert len(reviews) == 101
    assert pages == [1, 2]


def test_get_retries_rate_limited_read(monkeypatch):
    client = GitHubClient(token="test-token")
    rate_limited = Mock()
    rate_limited.status_code = 429
    rate_limited.headers = {"Retry-After": "0"}
    successful = Mock()
    successful.status_code = 200
    successful.ok = True
    successful.json.return_value = {"state": "open"}
    responses = [rate_limited, successful]
    attempts = []

    def fake_get(*args, **kwargs):
        attempts.append(kwargs)
        return responses.pop(0)

    monkeypatch.setattr("app.github_client.requests.get", fake_get)
    monkeypatch.setattr("app.github_client.time.sleep", lambda _: None)

    result = client.get_pull_request("acme", "widgets", 1)

    assert result == {"state": "open"}
    assert len(attempts) == 2


@pytest.mark.parametrize("status_code", [403, 404, 422])
def test_pull_lookup_surfaces_github_api_errors(monkeypatch, status_code):
    client = GitHubClient(token="test-token")
    response = Mock()
    response.status_code = status_code
    response.ok = False
    response.headers = {}
    monkeypatch.setattr("app.github_client.requests.get", lambda *args, **kwargs: response)

    with pytest.raises(GitHubAPIError) as raised:
        client.get_pull_request("acme", "widgets", 7)

    assert raised.value.status_code == status_code


def test_branch_commit_listing_and_commit_lookup_use_exact_repo_and_branch(monkeypatch):
    client = GitHubClient(token="test-token")
    branch_response = Mock()
    branch_response.ok = True
    branch_response.json.return_value = [{"sha": "commit-sha", "parents": []}]
    commit_response = Mock()
    commit_response.ok = True
    commit_response.json.return_value = {"sha": "commit-sha"}
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs.get("params")))
        return branch_response if url.endswith("/commits") else commit_response

    monkeypatch.setattr("app.github_client.requests.get", fake_get)

    commits = client.get_branch_commits("acme", "widgets", "feature/name")
    commit = client.get_commit("acme", "widgets", "commit-sha")

    assert commits[0]["sha"] == "commit-sha"
    assert commit["sha"] == "commit-sha"
    assert calls[0][0].endswith("/repos/acme/widgets/commits")
    assert calls[0][1] == {"sha": "feature/name", "per_page": 100, "page": 1}
    assert calls[1][0].endswith("/repos/acme/widgets/commits/commit-sha")


def test_commit_request_timeout_is_classified_as_unknown(monkeypatch):
    client = GitHubClient(token="test-token")

    def timeout(*_args, **_kwargs):
        raise requests.Timeout("request timed out")

    monkeypatch.setattr("app.github_client.requests.post", timeout)

    with pytest.raises(GitHubCommitOutcomeUnknown):
        client.create_commit_on_branch(
            "acme",
            "widgets",
            "feature",
            "a" * 40,
            "src/index.js",
            "updated",
            "Apply fix",
        )


def test_commit_request_sends_stable_proposal_marker_in_message_body(monkeypatch):
    client = GitHubClient(token="test-token")
    response = Mock()
    response.ok = True
    response.json.return_value = {
        "data": {"createCommitOnBranch": {"commit": {"oid": "commit-sha", "url": "commit-url"}}}
    }
    calls = []

    def fake_post(*args, **kwargs):
        calls.append(kwargs["json"]["variables"]["input"])
        return response

    monkeypatch.setattr("app.github_client.requests.post", fake_post)
    client.create_commit_on_branch(
        "acme",
        "widgets",
        "feature",
        "a" * 40,
        "src/index.js",
        "updated",
        "Apply ReviewPilot fix: src/index.js\n\nReviewPilot-Proposal-ID: 22",
    )

    request_input = calls[0]
    assert request_input["expectedHeadOid"] == "a" * 40
    assert request_input["message"] == {
        "headline": "Apply ReviewPilot fix: src/index.js",
        "body": "ReviewPilot-Proposal-ID: 22",
    }


def test_unclassified_graphql_mutation_error_is_ambiguous(monkeypatch):
    client = GitHubClient(token="test-token")
    response = Mock()
    response.ok = True
    response.json.return_value = {"errors": [{"message": "Internal resolver failure"}]}
    monkeypatch.setattr("app.github_client.requests.post", lambda *_args, **_kwargs: response)

    with pytest.raises(GitHubCommitOutcomeUnknown):
        client.create_commit_on_branch(
            "acme",
            "widgets",
            "feature",
            "a" * 40,
            "src/index.js",
            "updated",
            "Apply fix",
        )
