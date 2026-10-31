import hashlib
import hmac
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import main, tasks
from app.auth import AuthenticatedUser, get_current_user
from app.database import ReviewDatabase
from app.github_client import GitHubAPIError, GitHubCommitOutcomeUnknown
from app.models import FixProposal, ReviewHistory, WebhookJob
from app.job_queue import webhook_job_id


HEAD_SHA = "a" * 40
WEBHOOK_SECRET = "integration-test-secret"


def review_result(head_sha=HEAD_SHA):
    return {
        "status": "review_completed",
        "pull_request": {
            "repository": "acme/widgets",
            "pull_number": 7,
            "title": "Improve widgets",
            "state": "open",
            "head_sha": head_sha,
            "html_url": "https://github.com/acme/widgets/pull/7",
        },
        "review": {
            "summary": "One issue found.",
            "findings": [
                {
                    "category": "bug",
                    "severity": "high",
                    "title": "Missing guard",
                    "description": "A missing value may cause a runtime failure.",
                    "evidence": "The added code accesses an unchecked value.",
                    "suggested_fix": "Check the value before accessing it.",
                    "file_path": "src/index.js",
                    "line_start": 3,
                    "line_end": 3,
                    "confidence": 0.9,
                }
            ],
        },
        "fix": {
            "status": "proposal_ready",
            "file_path": "src/index.js",
            "explanation": "Adds the missing guard.",
            "updated_code": "const value = safe();",
            "patch": "-const value = unsafe();\n+const value = safe();",
            "tests_to_add": ["Add a missing-value regression test."],
            "assumptions": ["safe() handles absent values."],
            "structural_validation": {"passed": True, "message": "One file changed."},
        },
        "validation": {"status": "not_attempted", "applied": False},
    }


class FakeGitHub:
    def __init__(self):
        self.create_results = []
        self.commits = []
        self.pull_sha = HEAD_SHA
        self.branch = "feature"
        self.state = "open"

    def get_pull_request(self, *_args):
        return {
            "state": self.state,
            "head": {"sha": self.pull_sha, "ref": self.branch},
        }

    def get_pull_files(self, *_args):
        return [{"filename": "src/index.js"}]

    def create_commit_on_branch(self, *args):
        self.commits.append(args)
        if self.create_results:
            next_result = self.create_results.pop(0)
            if isinstance(next_result, Exception):
                raise next_result
            return next_result
        return {
            "oid": "c" * 40,
            "url": "https://github.com/acme/widgets/commit/" + "c" * 40,
        }


class FakeLeaseStore:
    token = "integration-worker-token"

    def __init__(self, **_kwargs):
        self.owned = False

    def claim(self, _key):
        self.owned = True
        return self.token

    def owns(self, _key, token):
        return self.owned and token == self.token

    def refresh(self, key, token):
        return self.owns(key, token)

    def release(self, key, token):
        if not self.owns(key, token):
            return False
        self.owned = False
        return True


@pytest.fixture
def integrated_app(monkeypatch, tmp_path):
    database = ReviewDatabase(tmp_path / "integration.sqlite3")
    database.initialize()
    user_id = database.upsert_github_user(
        {"id": 9001, "login": "integration-user", "name": "Integration User", "avatar_url": ""},
        datetime.now(timezone.utc),
    )
    user = AuthenticatedUser(
        user_id,
        9001,
        "integration-user",
        "Integration User",
        "",
        "fake-oauth-token",
        "session-hash",
        "csrf-hash",
    )
    github = FakeGitHub()
    monkeypatch.setattr(main, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(tasks, "ReviewDatabase", lambda: database)
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda _user, _owner, _repo, **_kwargs: github,
    )
    main.app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(main.app) as client:
        yield {
            "client": client,
            "database": database,
            "github": github,
            "user": user,
        }
    main.app.dependency_overrides.clear()


def create_manual_proposal(monkeypatch, integrated_app):
    result = review_result()
    monkeypatch.setattr(main, "run_github_review_pipeline", lambda *_args, **_kwargs: result)
    response = integrated_app["client"].post(
        "/v1/github/pulls/acme/widgets/7/review-pipeline",
        json={"propose_fix": True, "target_file": "src/index.js"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["fix"]["publication_status"] == "pending"
    return payload["fix"]["proposal_id"]


def create_approval(client, proposal_id):
    response = client.post(f"/v1/github/fixes/{proposal_id}/approve")
    assert response.status_code == 200
    return response.json()["approval_id"]


def sign_webhook(payload):
    body = json.dumps(payload).encode()
    digest = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return body, f"sha256={digest}"


def test_webhook_queue_worker_and_fix_persistence_end_to_end(monkeypatch, integrated_app):
    client = integrated_app["client"]
    database = integrated_app["database"]
    event = {
        "action": "opened",
        "repository": {"name": "widgets", "owner": {"login": "acme"}},
        "pull_request": {"number": 7, "head": {"sha": HEAD_SHA}},
    }
    body, signature = sign_webhook(event)
    queued = {}

    def enqueue(parsed_event):
        job_id = webhook_job_id(parsed_event)
        database.register_webhook_job(job_id, parsed_event)
        database.update_job(job_id, "queued")
        queued["event"] = parsed_event
        queued["job_id"] = job_id
        return job_id, True

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setattr(main, "enqueue_webhook_review", enqueue)
    monkeypatch.setattr(tasks, "RedisWebhookEventStore", FakeLeaseStore)

    def process_review(parsed_event, before_publish):
        before_publish()
        return review_result(parsed_event["head_sha"])

    monkeypatch.setattr(tasks, "initiate_review", process_review)
    response = client.post(
        "/v1/github/webhooks",
        content=body,
        headers={
            "x-hub-signature-256": signature,
            "x-github-event": "pull_request",
        },
    )
    assert response.status_code == 202
    assert response.json()["job_id"] == queued["job_id"]
    assert database.get_job(queued["job_id"])["status"] == "queued"

    worker_result = tasks.process_webhook_review_job(
        queued["job_id"],
        queued["event"],
    )
    assert worker_result["status"] == "review_completed"
    assert database.get_job(queued["job_id"])["status"] == "completed"
    with Session(database.engine) as session:
        review = session.scalar(select(ReviewHistory).where(ReviewHistory.job_id == queued["job_id"]))
        proposal = session.scalar(select(FixProposal).where(FixProposal.review_id == review.id))
        job = session.get(WebhookJob, queued["job_id"])
    assert review is not None
    assert proposal is not None
    assert proposal.publication_status == "pending"
    assert job.attempts == 1


def test_invalid_webhook_signature_is_rejected_without_queueing(monkeypatch, integrated_app):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setattr(
        main,
        "enqueue_webhook_review",
        lambda *_args: pytest.fail("Invalid signatures must not enqueue work."),
    )
    response = integrated_app["client"].post(
        "/v1/github/webhooks",
        content=b'{"action":"opened"}',
        headers={
            "x-hub-signature-256": "sha256=invalid",
            "x-github-event": "pull_request",
        },
    )
    assert response.status_code == 401


def test_manual_review_approval_publication_and_status_api_end_to_end(monkeypatch, integrated_app):
    client = integrated_app["client"]
    github = integrated_app["github"]
    proposal_id = create_manual_proposal(monkeypatch, integrated_app)

    status = client.get(f"/v1/github/fixes/{proposal_id}/status")
    assert status.status_code == 200
    assert status.json()["publication_status"] == "pending"
    assert status.json()["retry_eligible"] is False

    approval = create_approval(client, proposal_id)
    response = client.post(
        "/v1/github/fixes/publish",
        json={"approval_id": approval, "dry_run": False},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "published"
    assert response.json()["commit_sha"] == "c" * 40
    assert len(github.commits) == 1

    status = client.get(f"/v1/github/fixes/{proposal_id}/status")
    assert status.json()["publication_status"] == "published"
    assert status.json()["commit_url"].endswith("c" * 40)
    assert status.json()["retry_eligible"] is False


def test_unauthorized_user_cannot_read_approve_or_publish_proposal(
    monkeypatch,
    integrated_app,
):
    client = integrated_app["client"]
    proposal_id = create_manual_proposal(monkeypatch, integrated_app)
    approval_id = create_approval(client, proposal_id)
    other_user = AuthenticatedUser(
        123456,
        123456,
        "outsider",
        "Outsider",
        "",
        "fake-token",
        "other-session",
        "other-csrf",
    )
    main.app.dependency_overrides[get_current_user] = lambda: other_user
    monkeypatch.setattr(
        main,
        "authorize_repository",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(HTTPException(403, "Not authorized.")),
    )

    assert client.get(f"/v1/github/fixes/{proposal_id}/status").status_code == 404
    assert client.post(f"/v1/github/fixes/{proposal_id}/approve").status_code == 403
    published = client.post(
        "/v1/github/fixes/publish",
        json={"approval_id": approval_id, "dry_run": False},
    )
    assert published.status_code == 404


def test_timeout_becomes_unknown_then_reconciliation_persists_commit(monkeypatch, integrated_app):
    client = integrated_app["client"]
    database = integrated_app["database"]
    github = integrated_app["github"]
    proposal_id = create_manual_proposal(monkeypatch, integrated_app)
    approval_id = create_approval(client, proposal_id)
    github.create_results.append(GitHubCommitOutcomeUnknown())

    timeout_response = client.post(
        "/v1/github/fixes/publish",
        json={"approval_id": approval_id, "dry_run": False},
    )
    assert timeout_response.status_code == 502
    unknown = client.get(f"/v1/github/fixes/{proposal_id}/status").json()
    assert unknown["publication_status"] == "outcome_unknown"
    assert unknown["retry_eligible"] is False

    monkeypatch.setattr(
        main,
        "reconcile_fix_publication",
        lambda **_kwargs: {
            "status": "found",
            "commit_sha": "d" * 40,
            "commit_url": "https://github.com/acme/widgets/commit/" + "d" * 40,
        },
    )
    reconciled = client.post(f"/v1/github/fixes/{proposal_id}/reconcile")
    assert reconciled.status_code == 200
    assert reconciled.json()["status"] == "published"
    status = client.get(f"/v1/github/fixes/{proposal_id}/status").json()
    assert status["publication_status"] == "published"
    assert status["commit_sha"] == "d" * 40
    with Session(database.engine) as session:
        proposal = session.get(FixProposal, proposal_id)
    assert proposal.publication_status == "published"
    assert len(github.commits) == 1


def test_retry_requires_definite_failure_and_persists_success(monkeypatch, integrated_app):
    client = integrated_app["client"]
    github = integrated_app["github"]
    proposal_id = create_manual_proposal(monkeypatch, integrated_app)
    approval_id = create_approval(client, proposal_id)
    github.create_results.append(GitHubAPIError(403, "GitHub rejected the commit."))

    failure = client.post(
        "/v1/github/fixes/publish",
        json={"approval_id": approval_id, "dry_run": False},
    )
    assert failure.status_code == 403
    failed = client.get(f"/v1/github/fixes/{proposal_id}/status").json()
    assert failed["publication_status"] == "failed"
    assert failed["retry_eligible"] is True

    retry = client.post(f"/v1/github/fixes/{proposal_id}/retry")
    assert retry.status_code == 200
    assert retry.json()["status"] == "published"
    final_status = client.get(f"/v1/github/fixes/{proposal_id}/status").json()
    assert final_status["publication_status"] == "published"
    assert final_status["commit_sha"] == "c" * 40
    assert len(github.commits) == 2


def test_concurrent_publication_requests_create_at_most_one_commit(monkeypatch, integrated_app):
    client = integrated_app["client"]
    github = integrated_app["github"]
    proposal_id = create_manual_proposal(monkeypatch, integrated_app)
    approval_id = create_approval(client, proposal_id)
    barrier = threading.Barrier(2)
    calls = 0
    calls_lock = threading.Lock()
    original_get_pull_request = github.get_pull_request

    def synchronized_get_pull_request(*args):
        nonlocal calls
        with calls_lock:
            calls += 1
            wait_for_peer = calls <= 2
        if wait_for_peer:
            barrier.wait(timeout=5)
        return original_get_pull_request(*args)

    github.get_pull_request = synchronized_get_pull_request

    def publish():
        return client.post(
            "/v1/github/fixes/publish",
            json={"approval_id": approval_id, "dry_run": False},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _index: publish(), range(2)))

    assert sorted(response.status_code for response in responses) == [200, 409]
    assert len(github.commits) == 1
    status = client.get(f"/v1/github/fixes/{proposal_id}/status").json()
    assert status["publication_status"] == "published"


def test_duplicate_publication_request_is_blocked(integrated_app, monkeypatch):
    client = integrated_app["client"]
    github = integrated_app["github"]
    proposal_id = create_manual_proposal(monkeypatch, integrated_app)
    approval_id = create_approval(client, proposal_id)
    payload = {"approval_id": approval_id, "dry_run": False}

    first = client.post("/v1/github/fixes/publish", json=payload)
    duplicate = client.post("/v1/github/fixes/publish", json=payload)

    assert first.status_code == 200
    assert duplicate.status_code == 409
    assert len(github.commits) == 1


def test_ambiguous_retry_cannot_be_repeated(integrated_app, monkeypatch):
    client = integrated_app["client"]
    github = integrated_app["github"]
    proposal_id = create_manual_proposal(monkeypatch, integrated_app)
    approval_id = create_approval(client, proposal_id)
    github.create_results.append(GitHubAPIError(403, "Definite rejection."))
    failed = client.post(
        "/v1/github/fixes/publish",
        json={"approval_id": approval_id, "dry_run": False},
    )
    assert failed.status_code == 403

    github.create_results.append(GitHubCommitOutcomeUnknown())
    retry = client.post(f"/v1/github/fixes/{proposal_id}/retry")
    assert retry.status_code == 502
    status = client.get(f"/v1/github/fixes/{proposal_id}/status").json()
    assert status["publication_status"] == "outcome_unknown"
    assert status["retry_eligible"] is False
    retry_again = client.post(f"/v1/github/fixes/{proposal_id}/retry")
    assert retry_again.status_code == 409
    assert len(github.commits) == 2
