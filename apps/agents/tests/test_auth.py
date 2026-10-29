from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from json import loads
from threading import Lock
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from starlette.requests import Request

from app import auth, main
from app.auth import AuthenticatedUser
from app.database import ReviewDatabase
from app.github_client import GitHubAPIError, GitHubCommitOutcomeUnknown
from app.schemas import GitHubFixPublishInput, GitHubPipelineInput, GitHubPublishInput


def _request(method="GET", cookies=None, headers=None):
    headers = dict(headers or {})
    if cookies:
        headers["cookie"] = "; ".join(f"{key}={value}" for key, value in cookies.items())
    encoded_headers = [(key.lower().encode(), value.encode()) for key, value in headers.items()]
    return Request({
        "type": "http",
        "method": method,
        "path": "/",
        "headers": encoded_headers,
        "query_string": b"",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 50000),
        "scheme": "http",
    })


def _database(tmp_path, monkeypatch):
    database = ReviewDatabase(tmp_path / "auth.sqlite3")
    monkeypatch.setattr(auth, "_rate_limit", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("SESSION_COOKIE_SAMESITE", "lax")
    return database


def _create_session(database, *, expires_at=None, csrf="csrf-secret"):
    now = datetime.now(timezone.utc)
    user_id = database.upsert_github_user(
        {"id": 101, "login": "test-user", "name": "Test User", "avatar_url": ""},
        now,
    )
    session_secret = "opaque-session-secret"
    database.create_user_session(
        user_id,
        auth._hash(session_secret),
        auth._hash(csrf),
        auth._fernet().encrypt(b"github-user-token").decode("ascii"),
        now,
        expires_at or now + timedelta(hours=1),
    )
    return user_id, session_secret, csrf


def test_invalid_and_expired_sessions_are_rejected(tmp_path, monkeypatch):
    database = _database(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as missing:
        auth._load_user(_request(), database)
    assert missing.value.status_code == 401

    _, session_secret, csrf = _create_session(
        database,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        csrf="expired-csrf",
    )
    with pytest.raises(HTTPException) as expired:
        auth._load_user(
            _request(cookies={
                auth.SESSION_COOKIE: session_secret,
                auth.CSRF_COOKIE: "expired-csrf",
            }),
            database,
        )
    assert expired.value.status_code == 401


def test_valid_session_decrypts_token_and_requires_csrf_for_writes(tmp_path, monkeypatch):
    database = _database(tmp_path, monkeypatch)
    user_id, session_secret, csrf = _create_session(database)
    request = _request(cookies={
        auth.SESSION_COOKIE: session_secret,
        auth.CSRF_COOKIE: csrf,
    })
    user = auth._load_user(request, database)
    assert user.id == user_id
    assert user.access_token == "github-user-token"

    with pytest.raises(HTTPException) as invalid_csrf:
        auth._load_user(
            _request(
                method="POST",
                cookies={auth.SESSION_COOKIE: session_secret, auth.CSRF_COOKIE: csrf},
                headers={"x-csrf-token": "forged"},
            ),
            database,
        )
    assert invalid_csrf.value.status_code == 403

    valid_write = auth._load_user(
        _request(
            method="POST",
            cookies={auth.SESSION_COOKIE: session_secret, auth.CSRF_COOKIE: csrf},
            headers={"x-csrf-token": csrf, "origin": "http://localhost:5173"},
        ),
        database,
    )
    assert valid_write.username == "test-user"
    assert auth.get_csrf_token(
        _request(headers={"origin": "http://localhost:5173"}),
        valid_write,
    ) == csrf


def test_csrf_bootstrap_rejects_untrusted_or_missing_origin(monkeypatch):
    user = AuthenticatedUser(
        1, 101, "test-user", "Test User", "", "token", "session", "hash", "csrf-token"
    )
    monkeypatch.setenv("WEB_ORIGIN", "https://dashboard.example")
    assert auth.get_csrf_token(
        _request(headers={"origin": "https://dashboard.example"}),
        user,
    ) == "csrf-token"
    for headers in ({}, {"origin": "https://attacker.example"}):
        with pytest.raises(HTTPException) as denied:
            auth.get_csrf_token(_request(headers=headers), user)
        assert denied.value.status_code == 403


def test_rate_limit_blocks_requests_after_configured_window_limit(monkeypatch):
    auth._local_requests.clear()
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "1")
    request = _request()
    auth._rate_limit(request, "test-user")
    with pytest.raises(HTTPException) as limited:
        auth._rate_limit(request, "test-user")
    assert limited.value.status_code == 429


def test_production_requires_an_explicit_web_origin(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("WEB_ORIGIN", raising=False)
    with pytest.raises(HTTPException) as missing_origin:
        auth._web_origin()
    assert missing_origin.value.status_code == 503


def test_oauth_state_is_one_time_and_tokens_are_only_in_encrypted_storage(
    tmp_path,
    monkeypatch,
):
    database = _database(tmp_path, monkeypatch)
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "client-id")
    monkeypatch.setenv("GITHUB_APP_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("GITHUB_OAUTH_CALLBACK_URL", "http://localhost:8000/v1/auth/callback")
    monkeypatch.setattr(
        auth,
        "_exchange_oauth_code",
        lambda *_args: (
            "github-user-token",
            {"id": 202, "login": "oauth-user", "name": "OAuth User", "avatar_url": ""},
        ),
    )

    login_response = auth.start_github_login(database)
    state = parse_qs(urlparse(login_response.headers["location"]).query)["state"][0]
    state_cookie = login_response.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    callback_request = _request(cookies={auth.OAUTH_STATE_COOKIE: state_cookie})
    callback = auth.complete_github_login(callback_request, "oauth-code", state, database)

    cookies = callback.headers.getlist("set-cookie")
    session_cookie = next(value for value in cookies if auth.SESSION_COOKIE in value)
    csrf_cookie = next(value for value in cookies if auth.CSRF_COOKIE in value)
    assert "httponly" in session_cookie.lower()
    assert "httponly" not in csrf_cookie.lower()
    assert "github-user-token" not in session_cookie

    with pytest.raises(HTTPException) as replay:
        auth.complete_github_login(callback_request, "oauth-code", state, database)
    assert replay.value.status_code == 400


def test_repository_permission_is_checked_with_user_credential(monkeypatch):
    user = AuthenticatedUser(1, 101, "member", "Member", "", "user-token", "session", "csrf")

    class FakeGitHubClient:
        def __init__(self, token):
            assert token == "user-token"

        def get_repository_permission(self, owner, repo):
            assert (owner, repo) == ("acme", "private")
            return {"full_name": "acme/private", "pull": False, "push": False,
                    "admin": False, "maintain": False}

    monkeypatch.setattr(auth, "GitHubClient", FakeGitHubClient)
    with pytest.raises(HTTPException) as denied:
        auth.authorize_repository(user, "acme", "private")
    assert denied.value.status_code == 403


def test_review_publication_requires_repository_write_permission(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")

    def deny_write(*_args, **_kwargs):
        raise HTTPException(status_code=403, detail="No write permission.")

    monkeypatch.setattr(main, "authorize_repository", deny_write)
    monkeypatch.setattr(
        main,
        "publish_review",
        lambda *_args, **_kwargs: pytest.fail("Review publication must not be called."),
    )
    payload = GitHubPublishInput(
        owner="acme",
        repo="private",
        pull_number=1,
        expected_head_sha="a" * 40,
        summary="Review",
        dry_run=False,
    )
    with pytest.raises(HTTPException) as denied:
        main.publish_github_review(payload, user)
    assert denied.value.status_code == 403


def test_job_status_is_hidden_without_repository_authorization(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")

    class FakeDatabase:
        def get_job(self, _job_id):
            return {"owner": "acme", "repo": "private"}

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            HTTPException(status_code=404, detail="Repository was not found.")
        ),
    )
    with pytest.raises(HTTPException) as denied:
        main.get_webhook_job("another-users-job", user)
    assert denied.value.status_code == 404


def test_fix_approval_cannot_be_forged_or_used_by_another_user(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")

    class FakeDatabase:
        def get_fix_approval(self, approval_id, user_id):
            assert (approval_id, user_id) == (11, 7)
            return None

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    with pytest.raises(HTTPException) as denied:
        main.publish_github_fix(GitHubFixPublishInput(approval_id=11), user)
    assert denied.value.status_code == 404


def test_stale_sha_approval_is_rejected(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    now = datetime.now(timezone.utc)
    approval_record = {
        "consumed_at": None,
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "head_sha": "old-sha",
        "proposal_head_sha": "new-sha",
        "publication_status": "pending",
    }

    class FakeDatabase:
        def get_fix_approval(self, _approval_id, _user_id):
            return approval_record

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    with pytest.raises(HTTPException) as stale:
        main.publish_github_fix(GitHubFixPublishInput(approval_id=11), user)
    assert stale.value.status_code == 409


def test_current_pr_head_change_invalidates_an_approval(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    now = datetime.now(timezone.utc)
    record = {
        "consumed_at": None,
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "head_sha": "a" * 40,
        "proposal_head_sha": "a" * 40,
        "publication_status": "pending",
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 2,
        "file_path": "src/index.js",
        "updated_code": "updated",
    }

    class FakeDatabase:
        def get_fix_approval(self, _approval_id, _user_id):
            return record

    class ChangedHeadGitHub:
        def get_pull_request(self, *_args):
            return {"state": "open", "head": {"sha": "b" * 40}}

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: ChangedHeadGitHub())
    with pytest.raises(HTTPException) as stale:
        main.publish_github_fix(
            GitHubFixPublishInput(approval_id=11, dry_run=False),
            user,
        )
    assert stale.value.status_code == 409


def test_authenticated_user_can_create_current_head_approval(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    proposal = {
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 2,
        "head_sha": "a" * 40,
        "repository_id": 99,
        "publication_status": "pending",
    }
    persisted = {}
    audit_events = []

    class FakeDatabase:
        def get_fix_proposal(self, proposal_id):
            assert proposal_id == 22
            return proposal

        def record_audit_event(self, **_values):
            audit_events.append(_values)

        def create_fix_approval(self, **values):
            persisted.update(values)
            return 31

    class FakeGitHub:
        def get_pull_request(self, *_args):
            return {"state": "open", "head": {"sha": "a" * 40}}

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: FakeGitHub())
    result = main.approve_fix_proposal(22, user)
    assert result["approval_id"] == 31
    assert persisted["user_id"] == user.id
    assert persisted["repository_id"] == 99
    assert persisted["head_sha"] == "a" * 40
    assert audit_events[0]["action"] == "fix.approve"


def test_valid_server_approval_is_rechecked_and_consumed_before_commit(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    now = datetime.now(timezone.utc)
    record = {
        "fix_proposal_id": 22,
        "consumed_at": None,
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "head_sha": "a" * 40,
        "proposal_head_sha": "a" * 40,
        "publication_status": "pending",
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 2,
        "file_path": "src/index.js",
        "updated_code": "updated",
    }

    class FakeDatabase:
        publication = {
            "status": "pending",
            "commit_sha": None,
            "commit_url": None,
            "publication_error": None,
        }
        audit_events = []

        def get_fix_approval(self, _approval_id, _user_id):
            return record

        def start_fix_publication(self, approval_id, user_id, fix_proposal_id, branch, now):
            assert (approval_id, user_id, fix_proposal_id) == (11, 7, 22)
            assert branch == "feature"
            self.publication.update({
                "status": "publishing",
                "publication_attempted_at": now,
            })
            return True

        def record_audit_event(self, **values):
            self.audit_events.append(values)

        def update_fix_publication(self, fix_proposal_id, publication, **_kwargs):
            assert fix_proposal_id == record["fix_proposal_id"]
            self.publication.update(publication)

    class FakeGitHub:
        commits = []

        def get_pull_request(self, *_args):
            return {"state": "open", "head": {"sha": "a" * 40, "ref": "feature"}}

        def get_pull_files(self, *_args):
            return [{"filename": "src/index.js"}]

        def create_commit_on_branch(self, *args):
            assert database.publication["status"] == "publishing"
            self.commits.append(args)
            return {"oid": "b" * 40, "url": "https://github.com/acme/widgets/commit"}

    database = FakeDatabase()
    github = FakeGitHub()
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda *_args, **_kwargs: github,
    )

    result = main.publish_github_fix(
        GitHubFixPublishInput(approval_id=11, dry_run=False),
        user,
    )
    assert result.status_code == 200
    assert b'"status":"published"' in result.body
    assert database.publication["status"] == "published"
    assert database.publication["commit_sha"] == "b" * 40
    assert database.publication["commit_url"] == "https://github.com/acme/widgets/commit"
    assert database.publication["publication_attempted_at"] is not None
    assert database.publication["publication_error"] is None
    assert database.audit_events[0]["action"] == "fix.publish"
    assert len(github.commits) == 1


@pytest.mark.parametrize(
    ("commit_error", "expected_status", "expected_http_status"),
    [
        (
            GitHubAPIError(403, "GitHub token lacks permission to create commits."),
            "failed",
            403,
        ),
        (
            GitHubCommitOutcomeUnknown(),
            "outcome_unknown",
            502,
        ),
    ],
)
def test_fix_publication_persists_commit_failures(
    monkeypatch,
    commit_error,
    expected_status,
    expected_http_status,
):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    now = datetime.now(timezone.utc)
    record = {
        "fix_proposal_id": 22,
        "consumed_at": None,
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "head_sha": "a" * 40,
        "proposal_head_sha": "a" * 40,
        "publication_status": "pending",
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 2,
        "file_path": "src/index.js",
        "updated_code": "updated",
    }

    class FakeDatabase:
        publication = {"status": "pending"}

        def get_fix_approval(self, _approval_id, _user_id):
            return record

        def start_fix_publication(self, *_args):
            self.publication = {"status": "publishing"}
            return True

        def record_audit_event(self, **_values):
            pass

        def update_fix_publication(self, proposal_id, publication, **_kwargs):
            assert proposal_id == record["fix_proposal_id"]
            self.publication.update(publication)

    class FailedCommitGitHub:
        def get_pull_request(self, *_args):
            return {"state": "open", "head": {"sha": "a" * 40, "ref": "feature"}}

        def get_pull_files(self, *_args):
            return [{"filename": "src/index.js"}]

        def create_commit_on_branch(self, *_args):
            raise commit_error

    database = FakeDatabase()
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda *_args, **_kwargs: FailedCommitGitHub(),
    )

    with pytest.raises(HTTPException) as raised:
        main.publish_github_fix(
            GitHubFixPublishInput(approval_id=11, dry_run=False),
            user,
        )

    assert raised.value.status_code == expected_http_status
    assert database.publication["status"] == expected_status
    assert database.publication["error_message"]
    if expected_status == "outcome_unknown":
        assert "unknown" in raised.value.detail


def test_unknown_fix_publication_cannot_be_published_again(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    record = {
        "consumed_at": None,
        "publication_status": "outcome_unknown",
    }

    class FakeDatabase:
        def get_fix_approval(self, _approval_id, _user_id):
            return record

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    with pytest.raises(HTTPException) as denied:
        main.publish_github_fix(
            GitHubFixPublishInput(approval_id=11, dry_run=False),
            user,
        )
    assert denied.value.status_code == 409
    assert "Reconcile" in denied.value.detail


def _retry_publication_record(status="failed"):
    return {
        "fix_proposal_id": 22,
        "publication_status": status,
        "publication_branch": "feature",
        "expected_head_sha": "a" * 40,
        "proposal_head_sha": "a" * 40,
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 2,
        "file_path": "src/index.js",
        "updated_code": "updated",
        "patch": "stored patch",
        "commit_sha": None,
        "commit_url": None,
    }


class RetryFakeDatabase:
    def __init__(self, record):
        self.record = record
        self.attempt_count = 1
        self.lock = Lock()
        self.updates = []

    def get_fix_reconciliation(self, proposal_id, user_id):
        assert proposal_id == 22
        assert user_id == 7
        return {**self.record, "publication_attempt_count": self.attempt_count}

    def start_fix_retry(self, proposal_id, user_id, expected_head_sha, branch, now):
        assert (proposal_id, user_id, expected_head_sha, branch) == (
            22, 7, "a" * 40, "feature"
        )
        with self.lock:
            if self.record["publication_status"] != "failed":
                return False
            self.record["publication_status"] = "publishing"
            self.attempt_count += 1
            return True

    def update_fix_publication(self, proposal_id, values, **kwargs):
        assert proposal_id == 22
        self.updates.append((values, kwargs))
        self.record["publication_status"] = values["status"]
        self.record.update(values)
        return True

    def record_audit_event(self, **_values):
        pass


class RetryFakeGitHub:
    def __init__(self, sha="a" * 40):
        self.sha = sha
        self.commits = []
        self.lock = Lock()

    def get_pull_request(self, *_args):
        return {"state": "open", "head": {"sha": self.sha, "ref": "feature"}}

    def get_pull_files(self, *_args):
        return [{"filename": "src/index.js"}]

    def create_commit_on_branch(self, *args):
        with self.lock:
            self.commits.append(args)
        return {"oid": "b" * 40, "url": "https://github.com/acme/widgets/commit"}


def test_explicit_retry_after_definite_failure_publishes_and_persists_attempt(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    database = RetryFakeDatabase(_retry_publication_record())
    github = RetryFakeGitHub()
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: github)

    response = main.retry_github_fix_publication(22, user)

    assert response.status_code == 200
    assert b'"status":"published"' in response.body
    assert database.record["publication_status"] == "published"
    assert database.attempt_count == 2
    assert len(github.commits) == 1
    assert github.commits[0][-1] == (
        "Apply ReviewPilot fix: src/index.js\n\nReviewPilot-Proposal-ID: 22"
    )


@pytest.mark.parametrize("status", ["pending", "publishing", "published", "outcome_unknown"])
def test_retry_rejects_ineligible_publication_states(monkeypatch, status):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    database = RetryFakeDatabase(_retry_publication_record(status))
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda *_args, **_kwargs: pytest.fail("Ineligible retries must not reach GitHub."),
    )

    with pytest.raises(HTTPException) as rejected:
        main.retry_github_fix_publication(22, user)

    assert rejected.value.status_code == 409


def test_retry_rejects_changed_pr_head(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    database = RetryFakeDatabase(_retry_publication_record())
    github = RetryFakeGitHub(sha="c" * 40)
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: github)

    with pytest.raises(HTTPException) as rejected:
        main.retry_github_fix_publication(22, user)

    assert rejected.value.status_code == 409
    assert database.record["publication_status"] == "failed"
    assert github.commits == []


def test_retry_timeout_records_unknown_and_blocks_another_retry(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    database = RetryFakeDatabase(_retry_publication_record())
    github = RetryFakeGitHub()

    def timeout(*_args):
        raise GitHubCommitOutcomeUnknown()

    github.create_commit_on_branch = timeout
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: github)

    with pytest.raises(HTTPException) as unknown:
        main.retry_github_fix_publication(22, user)

    assert unknown.value.status_code == 502
    assert database.record["publication_status"] == "outcome_unknown"
    with pytest.raises(HTTPException) as blocked:
        main.retry_github_fix_publication(22, user)
    assert blocked.value.status_code == 409
    assert database.attempt_count == 2


def test_simultaneous_retry_requests_start_only_one_commit(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    database = RetryFakeDatabase(_retry_publication_record())
    github = RetryFakeGitHub()
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: github)

    def retry():
        try:
            return main.retry_github_fix_publication(22, user)
        except HTTPException as error:
            return error.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _index: retry(), range(2)))

    assert len(github.commits) == 1
    assert database.attempt_count == 2
    assert sum(result == 409 for result in results) == 1


def test_user_cannot_retry_another_users_proposal(monkeypatch):
    user = AuthenticatedUser(8, 808, "other", "Other", "", "token", "session", "csrf")

    class FakeDatabase:
        def get_fix_reconciliation(self, proposal_id, user_id):
            assert (proposal_id, user_id) == (22, 8)
            return None

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda *_args, **_kwargs: pytest.fail("Unauthorized users must not reach GitHub."),
    )
    with pytest.raises(HTTPException) as denied:
        main.retry_github_fix_publication(22, user)
    assert denied.value.status_code == 404


def test_new_approval_is_rejected_for_unknown_publication(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    proposal = {
        "publication_status": "outcome_unknown",
    }

    class FakeDatabase:
        def get_fix_proposal(self, proposal_id):
            assert proposal_id == 22
            return proposal

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda *_args, **_kwargs: pytest.fail("Unknown publications must block new approvals."),
    )
    with pytest.raises(HTTPException) as blocked:
        main.approve_fix_proposal(22, user)
    assert blocked.value.status_code == 409


def test_fix_publication_status_route_is_user_scoped(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    status_result = {
        "fix_proposal_id": 22,
        "publication_status": "failed",
        "commit_sha": None,
        "commit_url": None,
        "updated_at": "2026-12-03T00:00:00+00:00",
        "retry_eligible": True,
    }

    class FakeDatabase:
        def get_user_fix_publication_status(self, proposal_id, user_id):
            assert (proposal_id, user_id) == (22, 7)
            return status_result

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    assert main.get_github_fix_publication_status(22, user) == status_result

    class MissingDatabase:
        def get_user_fix_publication_status(self, proposal_id, user_id):
            assert (proposal_id, user_id) == (22, 7)
            return None

    monkeypatch.setattr(main, "ReviewDatabase", MissingDatabase)
    with pytest.raises(HTTPException) as denied:
        main.get_github_fix_publication_status(22, user)
    assert denied.value.status_code == 404


def test_review_pipeline_returns_persisted_fix_publication_status(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    pipeline_result = {
        "fix": {"status": "proposal_ready"},
        "pull_request": {"head_sha": "a" * 40},
    }

    class FakeDatabase:
        def save_review_result(self, *_args, **_kwargs):
            return 15

        def get_fix_proposal_id(self, review_id):
            assert review_id == 15
            return 22

        def get_fix_proposal(self, proposal_id):
            assert proposal_id == 22
            return {"publication_status": "pending"}

    monkeypatch.setattr(main, "authorize_repository", lambda *_args: object())
    monkeypatch.setattr(main, "run_github_review_pipeline", lambda *_args, **_kwargs: pipeline_result)
    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)

    response = main.github_review_pipeline(
        "acme",
        "widgets",
        2,
        GitHubPipelineInput(propose_fix=True, target_file="src/index.js"),
        user,
    )
    body = loads(response.body)

    assert body["fix"]["proposal_id"] == 22
    assert body["fix"]["publication_status"] == "pending"


def test_expected_head_conflict_is_definite_failure_and_next_retry_checks_head(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    database = RetryFakeDatabase(_retry_publication_record())
    github = RetryFakeGitHub()

    def conflict(*_args):
        github.sha = "c" * 40
        raise GitHubAPIError(409, "The PR head changed before the commit was created.")

    github.create_commit_on_branch = conflict
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: github)

    with pytest.raises(HTTPException) as rejected:
        main.retry_github_fix_publication(22, user)

    assert rejected.value.status_code == 409
    assert database.record["publication_status"] == "failed"
    with pytest.raises(HTTPException) as stale:
        main.retry_github_fix_publication(22, user)
    assert stale.value.status_code == 409
    assert database.attempt_count == 2


def test_reconciliation_updates_exact_proposal_and_is_idempotent(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    record = {
        "fix_proposal_id": 22,
        "publication_status": "outcome_unknown",
        "publication_branch": "feature",
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 2,
        "expected_head_sha": "a" * 40,
        "file_path": "src/index.js",
        "updated_code": "updated",
        "patch": "stored patch",
        "commit_sha": None,
        "commit_url": None,
    }
    updates = []
    calls = []

    class FakeDatabase:
        def get_fix_reconciliation(self, proposal_id, user_id):
            assert (proposal_id, user_id) == (22, 7)
            return record

        def update_fix_publication(self, proposal_id, values, **kwargs):
            updates.append((proposal_id, values, kwargs))
            record.update(values)
            record["publication_status"] = values["status"]
            return True

    class ReadOnlyGitHub:
        pass

    def reconcile(**kwargs):
        calls.append(kwargs)
        return {
            "status": "found",
            "commit_sha": "b" * 40,
            "commit_url": "https://github.com/acme/widgets/commit/confirmed",
        }

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: ReadOnlyGitHub())
    monkeypatch.setattr(main, "reconcile_fix_publication", reconcile)

    first = main.reconcile_github_fix_publication(22, user)
    assert first["status"] == "published"
    assert first["commit_sha"] == "b" * 40
    assert updates[0][0] == 22
    assert updates[0][1]["error_message"] is None
    assert updates[0][2]["expected_status"] == "outcome_unknown"

    second = main.reconcile_github_fix_publication(22, user)
    assert second["status"] == "published"
    assert second["commit_url"] == "https://github.com/acme/widgets/commit/confirmed"
    assert len(calls) == 1
    assert len(updates) == 1


def test_user_cannot_reconcile_another_users_proposal(monkeypatch):
    user = AuthenticatedUser(8, 808, "other", "Other", "", "token", "session", "csrf")

    class FakeDatabase:
        def get_fix_reconciliation(self, proposal_id, user_id):
            assert (proposal_id, user_id) == (22, 8)
            return None

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda *_args, **_kwargs: pytest.fail("Unauthorized users must not reach GitHub."),
    )
    with pytest.raises(HTTPException) as denied:
        main.reconcile_github_fix_publication(22, user)
    assert denied.value.status_code == 404


@pytest.mark.parametrize(
    ("branch_changed", "expected_message"),
    [
        (False, "No matching commit was found"),
        (True, "PR branch changed"),
    ],
)
def test_unmatched_reconciliation_preserves_unknown_status(
    monkeypatch,
    branch_changed,
    expected_message,
):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    record = {
        "fix_proposal_id": 22,
        "publication_status": "outcome_unknown",
        "publication_branch": "feature",
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 2,
        "expected_head_sha": "a" * 40,
        "file_path": "src/index.js",
        "updated_code": "updated",
        "patch": "stored patch",
    }
    updates = []

    class FakeDatabase:
        def get_fix_reconciliation(self, *_args):
            return record

        def update_fix_publication(self, proposal_id, values, **kwargs):
            updates.append((proposal_id, values, kwargs))
            return True

    def not_found(**_kwargs):
        return {
            "status": "not_found",
            "branch_changed": branch_changed,
            "head_sha": "b" * 40 if branch_changed else "a" * 40,
        }

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(main, "reconcile_fix_publication", not_found)

    result = main.reconcile_github_fix_publication(22, user)

    assert result["status"] == "outcome_unknown"
    assert result["published"] is False
    assert expected_message in result["message"]
    assert updates[0][0] == 22
    assert updates[0][1]["status"] == "outcome_unknown"
    assert updates[0][2]["expected_status"] == "outcome_unknown"


def test_github_unavailable_during_reconciliation_keeps_outcome_unknown(monkeypatch):
    user = AuthenticatedUser(7, 707, "user", "User", "", "token", "session", "csrf")
    record = {
        "fix_proposal_id": 22,
        "publication_status": "outcome_unknown",
        "publication_branch": "feature",
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 2,
        "expected_head_sha": "a" * 40,
        "file_path": "src/index.js",
        "updated_code": "updated",
        "patch": "stored patch",
    }
    updates = []

    class FakeDatabase:
        def get_fix_reconciliation(self, *_args):
            return record

        def update_fix_publication(self, proposal_id, values, **kwargs):
            updates.append((proposal_id, values, kwargs))
            return True

    def unavailable(**_kwargs):
        raise GitHubAPIError(502, "internal API detail")

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(main, "reconcile_fix_publication", unavailable)

    with pytest.raises(HTTPException) as failed:
        main.reconcile_github_fix_publication(22, user)

    assert failed.value.status_code == 502
    assert "internal API detail" not in failed.value.detail
    assert updates == [
        (
            22,
            {
                "status": "outcome_unknown",
                "error_message": "GitHub could not be reached to verify the commit.",
            },
            {"expected_status": "outcome_unknown"},
        )
    ]
