from json import loads

import pytest
from fastapi.testclient import TestClient

from app import main
from app.auth import AuthenticatedUser
from app.main import app
from app.reviewer import OpenAIConfigurationError, OpenAIRequestError
from app.schemas import ReviewAnalysis, ReviewInput


client = TestClient(app)
TEST_USER = AuthenticatedUser(1, 123, "test-user", "Test User", "", "user-token", "session", "csrf")


@pytest.fixture(autouse=True)
def authenticated_api_user():
    app.dependency_overrides[main.get_current_user] = lambda: TEST_USER
    yield
    app.dependency_overrides.pop(main.get_current_user, None)


def test_review_pipeline_rejects_invalid_request_body():
    response = client.post(
        "/v1/github/pulls/acme/widgets/1/review-pipeline",
        json={"unexpected": True},
    )

    assert response.status_code == 422
    assert response.json()["detail"]


def test_review_pipeline_rejects_non_positive_pull_number():
    response = client.post(
        "/v1/github/pulls/acme/widgets/0/review-pipeline",
        json={"propose_fix": False, "validate_fix": False},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "pull_number must be positive."


def test_review_pipeline_allows_vite_cors_origin():
    response = client.options(
        "/v1/github/pulls/acme/widgets/1/review-pipeline",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_job_status_reports_persisted_status_when_queue_is_unavailable(monkeypatch):
    class FakeDatabase:
        def get_job(self, job_id):
            return {"job_id": job_id, "owner": "acme", "repo": "widgets", "status": "retrying"}

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main,
        "queued_job_status",
        lambda job_id: (_ for _ in ()).throw(main.QueueUnavailableError("offline")),
    )

    response = client.get("/v1/github/jobs/webhook-test")

    assert response.status_code == 200
    assert response.json()["status"] == "retrying"


def test_job_status_maps_rq_failed_status(monkeypatch):
    class FakeDatabase:
        def get_job(self, job_id):
            return {"job_id": job_id, "owner": "acme", "repo": "widgets", "status": "retrying"}

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main, "queued_job_status", lambda job_id: "failed")

    response = client.get("/v1/github/jobs/webhook-test")

    assert response.status_code == 200
    assert response.json()["status"] == "failed"


def test_failed_job_status_is_preserved_when_quota_error_finishes_rq_job(monkeypatch):
    class FakeDatabase:
        def get_job(self, job_id):
            return {
                "job_id": job_id,
                "owner": "acme",
                "repo": "widgets",
                "status": "failed",
            }

    monkeypatch.setattr(main, "ReviewDatabase", FakeDatabase)
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main, "queued_job_status", lambda job_id: "finished")

    response = client.get("/v1/github/jobs/quota-failure")

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["queue_status"] == "finished"


def test_review_api_reports_openai_model(monkeypatch):
    monkeypatch.setattr(main, "authorize_repository", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main,
        "analyze_diff",
        lambda _diff: ReviewAnalysis(summary="No findings.", findings=[]),
    )
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    payload = ReviewInput(
        repository="acme/widgets",
        pull_request_number=7,
        head_sha="a" * 40,
        diff="diff",
    )

    response = main.analyze_review(payload, TEST_USER)

    assert loads(response.body)["model"] == "gpt-4.1-mini"


def test_openai_authentication_error_maps_to_401_without_provider_message():
    error = OpenAIRequestError(401, retryable=False)

    response = main.provider_error(error, "Reviewer")

    assert response.status_code == 401
    assert "OpenAI API request failed" in response.detail


def test_missing_openai_configuration_maps_to_503():
    response = main.provider_error(OpenAIConfigurationError(), "Reviewer")

    assert response.status_code == 503
    assert response.detail == "OPENAI_API_KEY is not configured."


def test_sensitive_api_rejects_unauthenticated_requests(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    app.dependency_overrides.pop(main.get_current_user, None)
    try:
        response = client.get("/v1/reviews/history")
    finally:
        app.dependency_overrides[main.get_current_user] = lambda: TEST_USER
    assert response.status_code == 401


def test_csrf_bootstrap_allows_only_configured_cors_origin(monkeypatch):
    monkeypatch.setenv("WEB_ORIGIN", "http://localhost:5173")
    user = AuthenticatedUser(
        1, 123, "test-user", "Test User", "", "user-token", "session", "csrf", "csrf-secret"
    )
    app.dependency_overrides[main.get_current_user] = lambda: user
    allowed = client.get(
        "/v1/auth/csrf",
        headers={"Origin": "http://localhost:5173"},
    )
    denied = client.get(
        "/v1/auth/csrf",
        headers={"Origin": "https://attacker.example"},
    )

    assert allowed.status_code == 200
    assert allowed.json() == {"csrf_token": "csrf-secret"}
    assert allowed.headers["cache-control"] == "no-store"
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert denied.status_code == 403
