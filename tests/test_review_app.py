from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from app import review_app


def test_readiness_uses_scoped_reviewer_token_to_read_pull_requests():
    app = review_app.ReviewApp("acme/demo", "123", "test-key")
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with patch.object(review_app.jwt, "encode", return_value="app-jwt"), patch.object(
        review_app, "_request", side_effect=[
            {"slug": "demo-reviewer"}, {"id": 88},
            {"token": "reviewer-token", "expires_at": expires, "permissions": app.permissions}, [],
        ],
    ) as request:
        app.check_ready()
    assert request.call_args.args == ("/repos/acme/demo/pulls?per_page=1", "reviewer-token")


def test_installation_token_is_scoped_cached_and_refreshed():
    app = review_app.ReviewApp("acme/demo", "123", "test-key")
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with patch.object(review_app.jwt, "encode", return_value="app-jwt") as encode, patch.object(
        review_app, "_request", side_effect=[
            {"slug": "demo-reviewer"}, {"id": 88},
            {"token": "first", "expires_at": expires, "permissions": app.permissions},
            [], {"id": 88}, {"token": "second", "expires_at": expires, "permissions": app.permissions},
            {"state": "APPROVED"},
        ],
    ) as request:
        assert app.login() == "demo-reviewer[bot]"
        assert app.reviews(12) == []
        assert encode.call_count == 1
        app._expires = 0
        assert app.submit(12, "commit", "APPROVE", "Checked") == {"state": "APPROVED"}

    assert encode.call_count == 2
    assert request.call_args_list[2].args == (
        "/app/installations/88/access_tokens", "app-jwt",
        {"repositories": ["demo"], "permissions": {"pull_requests": "write"}},
    )
    assert request.call_args.args == (
        "/repos/acme/demo/pulls/12/reviews", "second",
        {"commit_id": "commit", "event": "APPROVE", "body": "Checked"},
    )


def test_coordinator_app_requests_readiness_permissions():
    app = review_app.CoordinatorApp("acme/demo", "456", "coordinator-key")
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with patch.object(review_app.jwt, "encode", return_value="coordinator-jwt"), patch.object(
        review_app, "_request", side_effect=[
            {"slug": "demo-coordinator"}, {"id": 88},
            {"token": "coordinator-token", "expires_at": expires, "permissions": app.permissions},
            [], [], {"ref": "refs/heads/main"},
            {"html_url": "https://github.com/acme/demo/pull/42"},
            {"html_url": "https://github.com/acme/demo/issues/42"},
        ],
    ) as request:
        app.check_ready()
        assert app.login() == "demo-coordinator[bot]"
        created_pr = app.create_pull_request("Fix CI", "Closes #42", "feat/issue-42", "main")
        created_issue = app.create_issue("CI failed", "Details")

    token_call = request.call_args_list[2].args
    assert token_call == (
        "/app/installations/88/access_tokens", "coordinator-jwt",
        {
            "repositories": ["demo"],
            "permissions": {"contents": "write", "issues": "write", "pull_requests": "write"},
        },
    )
    assert request.call_args_list[6].args == (
        "/repos/acme/demo/pulls", "coordinator-token",
        {"title": "Fix CI", "body": "Closes #42", "head": "feat/issue-42", "base": "main"},
        "POST",
    )
    assert created_pr["html_url"].endswith("/pull/42")
    assert created_issue["html_url"].endswith("/issues/42")


def test_readiness_rejects_token_without_issue_write():
    app = review_app.CoordinatorApp("acme/demo", "456", "coordinator-key")
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with patch.object(review_app.jwt, "encode", return_value="coordinator-jwt"), patch.object(
        review_app, "_request", side_effect=[
            {"slug": "demo-coordinator"}, {"id": 88},
            {"token": "limited-token", "expires_at": expires, "permissions": {**app.permissions, "issues": "read"}},
        ],
    ) as request:
        with pytest.raises(RuntimeError, match="запрошенные права"):
            app.check_ready()
    assert request.call_count == 3


def test_coordinator_app_merges_only_the_requested_commit():
    app = review_app.CoordinatorApp("acme/demo", "456", "coordinator-key")
    with patch.object(
        app, "_installation_token", return_value="token",
    ) as token, patch.object(
        review_app, "_request", return_value={"merged": True, "sha": "squash-commit"},
    ) as request:
        send_merge = app.prepare_merge(42, "verified-head")
        token.assert_called_once_with()
        request.assert_not_called()
        result = send_merge()
        token.assert_called_once_with()

    assert result == {"merged": True, "sha": "squash-commit"}
    request.assert_called_once_with(
        "/repos/acme/demo/pulls/42/merge", "token",
        {"sha": "verified-head", "merge_method": "squash"}, "PUT",
    )


def test_coordinator_app_deletes_branch_only_at_expected_sha():
    app = review_app.CoordinatorApp("acme/demo", "456", "coordinator-key")
    with patch.object(app, "request", return_value={"node_id": "repo-node"}), patch.object(
        app, "_installation_token", return_value="token",
    ), patch.object(
        review_app, "_graphql", return_value={"updateRefs": {"clientMutationId": None}},
    ) as graphql:
        app.delete_branch("feat/issue-42", "expected-head")

    graphql.assert_called_once_with(
        "mutation($repositoryId: ID!, $refUpdates: [RefUpdate!]!) { "
        "updateRefs(input: {repositoryId: $repositoryId, refUpdates: $refUpdates}) { clientMutationId } }",
        "token",
        {"repositoryId": "repo-node", "refUpdates": [{
            "name": "refs/heads/feat/issue-42",
            "beforeOid": "expected-head",
            "afterOid": "0" * 40,
            "force": False,
        }]},
    )
