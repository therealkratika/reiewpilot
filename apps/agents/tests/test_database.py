from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.database import AGENT_ROOT, ReviewDatabase
from app.models import (
    AuditLog,
    FixApproval,
    FixProposal,
    Repository,
    ReviewFinding,
    ReviewHistory,
    User,
    WebhookJob,
)


def _event():
    return {
        "owner": "acme",
        "repo": "widgets",
        "pull_number": 7,
        "head_sha": "a" * 40,
        "action": "synchronize",
    }


def _result():
    return {
        "status": "review_completed",
        "pull_request": {
            "repository": "acme/widgets",
            "pull_number": 7,
            "title": "Improve widgets",
            "state": "open",
            "head_sha": "a" * 40,
            "html_url": "https://github.com/acme/widgets/pull/7",
        },
        "review": {
            "summary": "One issue found.",
            "findings": [
                {
                    "category": "bug",
                    "severity": "high",
                    "title": "Missing guard",
                    "description": "A concrete input can cause a runtime failure.",
                    "evidence": "The added code accesses a missing value.",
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
            "assumptions": ["safe() returns null when unavailable."],
            "structural_validation": {"passed": True},
        },
    }


def test_migrations_and_persistent_review_records(tmp_path):
    database = ReviewDatabase(tmp_path / "reviewpilot.sqlite3")
    event = _event()
    job_id = "webhook-" + "b" * 64

    database.register_webhook_job(job_id, event)
    database.register_webhook_job(job_id, event)
    database.update_job(job_id, "started", increment_attempts=True)
    review_id = database.save_review_result(event, _result(), job_id=job_id)
    proposal_id = database.get_fix_proposal_id(review_id)
    with Session(database.engine) as session:
        initial_proposal = session.get(FixProposal, proposal_id)
    assert initial_proposal.publication_status == "pending"
    assert initial_proposal.publication_attempted_at is None
    assert initial_proposal.publication_error is None
    database.update_review_publication(
        "acme",
        "widgets",
        7,
        event["head_sha"],
        {"status": "published", "review_id": "42", "html_url": "https://example.invalid/review"},
    )
    database.update_fix_publication(
        proposal_id,
        {"status": "published", "commit_sha": "c" * 40, "commit_url": "https://example.invalid/commit"},
    )
    database.update_job(job_id, "completed")

    assert review_id is not None
    assert database.get_job(job_id)["status"] == "completed"
    assert database.get_job(job_id)["attempts"] == 1

    with Session(database.engine) as session:
        assert session.scalar(select(func.count()).select_from(Repository)) == 1
        assert session.scalar(select(func.count()).select_from(WebhookJob)) == 1
        finding = session.scalar(select(ReviewFinding))
        review = session.get(ReviewHistory, review_id)
        proposal = session.scalar(select(FixProposal))

    assert finding.title == "Missing guard"
    assert review.publication_status == "published"
    assert review.publication_id == "42"
    assert proposal.publication_status == "published"
    assert proposal.commit_sha == "c" * 40
    assert proposal.updated_code == "const value = safe();"


def test_manual_review_history_can_be_saved_without_webhook_job(tmp_path):
    database = ReviewDatabase(tmp_path / "reviewpilot.sqlite3")

    review_id = database.save_review_result(_event(), _result())

    assert review_id is not None
    with Session(database.engine) as session:
        history = session.get(ReviewHistory, review_id)
    assert history.job_id is None


def test_review_history_and_fix_approvals_are_scoped_to_user(tmp_path):
    database = ReviewDatabase(tmp_path / "scoped.sqlite3")
    now = datetime.now(timezone.utc)
    user_one = database.upsert_github_user(
        {"id": 101, "login": "one", "name": "One", "avatar_url": ""},
        now,
    )
    user_two = database.upsert_github_user(
        {"id": 202, "login": "two", "name": "Two", "avatar_url": ""},
        now,
    )
    review_id = database.save_review_result(_event(), _result(), user_id=user_one)
    proposal_id = database.get_fix_proposal_id(review_id)
    proposal = database.get_fix_proposal(proposal_id)
    approval_id = database.create_fix_approval(
        fix_proposal_id=proposal_id,
        user_id=user_one,
        repository_id=proposal["repository_id"],
        pull_number=proposal["pull_number"],
        head_sha=proposal["head_sha"],
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
    )

    assert len(database.list_user_review_history(user_one)) == 1
    assert database.list_user_review_history(user_two) == []
    assert database.get_fix_approval(approval_id, user_one)["head_sha"] == _event()["head_sha"]
    assert database.get_fix_approval(approval_id, user_two) is None

    with Session(database.engine) as session:
        assert session.scalar(select(func.count()).select_from(User)) == 2
        assert session.scalar(select(func.count()).select_from(FixApproval)) == 1


def test_fix_publication_updates_proposal_referenced_by_approval_when_matches_exist(tmp_path):
    database = ReviewDatabase(tmp_path / "exact-proposal.sqlite3")
    now = datetime.now(timezone.utc)
    user_id = database.upsert_github_user(
        {"id": 404, "login": "publisher", "name": "Publisher", "avatar_url": ""},
        now,
    )
    first_review_id = database.save_review_result(_event(), _result(), user_id=user_id)
    second_review_id = database.save_review_result(_event(), _result(), user_id=user_id)
    first_proposal_id = database.get_fix_proposal_id(first_review_id)
    second_proposal_id = database.get_fix_proposal_id(second_review_id)

    approval_id = database.create_fix_approval(
        fix_proposal_id=first_proposal_id,
        user_id=user_id,
        repository_id=database.get_fix_proposal(first_proposal_id)["repository_id"],
        pull_number=7,
        head_sha=_event()["head_sha"],
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    approval = database.get_fix_approval(approval_id, user_id)
    assert approval["fix_proposal_id"] == first_proposal_id

    started_at = now + timedelta(seconds=1)
    assert database.start_fix_publication(
        approval_id,
        user_id,
        first_proposal_id,
        "feature",
        started_at,
    )
    with Session(database.engine) as session:
        publishing = session.get(FixProposal, first_proposal_id)
        matching_other = session.get(FixProposal, second_proposal_id)
        consumed_approval = session.get(FixApproval, approval_id)
    assert publishing.publication_status == "publishing"
    assert publishing.publication_attempt_count == 1
    assert publishing.publication_branch == "feature"
    assert publishing.publication_attempted_at.replace(tzinfo=timezone.utc) == started_at
    assert publishing.publication_error is None
    assert consumed_approval.consumed_at.replace(tzinfo=timezone.utc) == started_at
    assert matching_other.publication_status == "pending"

    database.update_fix_publication(
        first_proposal_id,
        {
            "status": "published",
            "commit_sha": "b" * 40,
            "commit_url": "https://example.invalid/commit/intended",
        },
    )

    with Session(database.engine) as session:
        intended = session.get(FixProposal, first_proposal_id)
        matching_other = session.get(FixProposal, second_proposal_id)
    assert intended.publication_status == "published"
    assert intended.publication_attempted_at.replace(tzinfo=timezone.utc) == started_at
    assert intended.publication_error is None
    assert intended.commit_sha == "b" * 40
    assert matching_other.publication_status == "pending"
    assert matching_other.commit_sha is None


def test_fix_publication_missing_proposal_does_not_update_matching_proposal(tmp_path):
    database = ReviewDatabase(tmp_path / "missing-proposal.sqlite3")
    review_id = database.save_review_result(_event(), _result())
    proposal_id = database.get_fix_proposal_id(review_id)

    database.update_fix_publication(
        proposal_id + 100_000,
        {
            "status": "published",
            "commit_sha": "c" * 40,
            "commit_url": "https://example.invalid/commit/missing",
        },
    )

    with Session(database.engine) as session:
        proposal = session.get(FixProposal, proposal_id)
    assert proposal.publication_status == "pending"
    assert proposal.commit_sha is None
    assert proposal.commit_url is None


def test_fix_publication_failure_status_and_error_persist(tmp_path):
    database_path = tmp_path / "failure-status.sqlite3"
    database = ReviewDatabase(database_path)
    persisted_values = (
        ("failed", "GitHub token lacks permission to create commits."),
        ("outcome_unknown", "The GitHub commit request outcome is unknown."),
    )

    for index, (status, error_message) in enumerate(persisted_values, start=1):
        event = _event()
        event["head_sha"] = f"{index:040x}"
        review_id = database.save_review_result(event, _result())
        proposal_id = database.get_fix_proposal_id(review_id)
        database.update_fix_publication(
            proposal_id,
            {"status": status, "error_message": error_message},
        )

        with Session(ReviewDatabase(database_path).engine) as session:
            proposal = session.get(FixProposal, proposal_id)
        assert proposal.publication_status == status
        assert proposal.publication_error == error_message
        assert proposal.updated_at is not None


def test_fix_reconciliation_is_scoped_to_consumed_user_approval(tmp_path):
    database = ReviewDatabase(tmp_path / "reconciliation-scope.sqlite3")
    now = datetime.now(timezone.utc)
    user_one = database.upsert_github_user(
        {"id": 505, "login": "one-reconcile", "name": "One", "avatar_url": ""},
        now,
    )
    user_two = database.upsert_github_user(
        {"id": 606, "login": "two-reconcile", "name": "Two", "avatar_url": ""},
        now,
    )
    review_id = database.save_review_result(_event(), _result(), user_id=user_one)
    proposal_id = database.get_fix_proposal_id(review_id)
    proposal = database.get_fix_proposal(proposal_id)
    approval_id = database.create_fix_approval(
        fix_proposal_id=proposal_id,
        user_id=user_one,
        repository_id=proposal["repository_id"],
        pull_number=proposal["pull_number"],
        head_sha=proposal["head_sha"],
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    assert database.start_fix_publication(
        approval_id,
        user_one,
        proposal_id,
        "feature",
        now + timedelta(seconds=1),
    )
    database.update_fix_publication(
        proposal_id,
        {
            "status": "outcome_unknown",
            "error_message": "Unknown after timeout.",
        },
        expected_status="publishing",
    )

    reconciliation = database.get_fix_reconciliation(proposal_id, user_one)
    assert reconciliation["fix_proposal_id"] == proposal_id
    assert reconciliation["publication_branch"] == "feature"
    assert reconciliation["expected_head_sha"] == _event()["head_sha"]
    assert database.get_fix_reconciliation(proposal_id, user_two) is None
    retry_approval_id = database.create_fix_approval(
        fix_proposal_id=proposal_id,
        user_id=user_one,
        repository_id=proposal["repository_id"],
        pull_number=proposal["pull_number"],
        head_sha=proposal["head_sha"],
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    assert not database.start_fix_publication(
        retry_approval_id,
        user_one,
        proposal_id,
        "feature",
        now + timedelta(seconds=2),
    )
    with Session(database.engine) as session:
        retry_approval = session.get(FixApproval, retry_approval_id)
        persisted_proposal = session.get(FixProposal, proposal_id)
    assert retry_approval.consumed_at is None
    assert persisted_proposal.publication_status == "outcome_unknown"


def test_fix_publication_status_is_user_scoped_and_reports_retry_eligibility(tmp_path):
    database = ReviewDatabase(tmp_path / "fix-publication-status.sqlite3")
    now = datetime.now(timezone.utc)
    user_one = database.upsert_github_user(
        {"id": 505, "login": "status-owner", "name": "Status Owner", "avatar_url": ""},
        now,
    )
    user_two = database.upsert_github_user(
        {"id": 606, "login": "status-other", "name": "Status Other", "avatar_url": ""},
        now,
    )
    review_id = database.save_review_result(_event(), _result(), user_id=user_one)
    proposal_id = database.get_fix_proposal_id(review_id)
    proposal = database.get_fix_proposal(proposal_id)

    pending = database.get_user_fix_publication_status(proposal_id, user_one)
    assert pending["publication_status"] == "pending"
    assert pending["retry_eligible"] is False
    assert database.get_user_fix_publication_status(proposal_id, user_two) is None

    approval_id = database.create_fix_approval(
        fix_proposal_id=proposal_id,
        user_id=user_one,
        repository_id=proposal["repository_id"],
        pull_number=proposal["pull_number"],
        head_sha=proposal["head_sha"],
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    assert database.start_fix_publication(
        approval_id,
        user_one,
        proposal_id,
        "feature",
        now + timedelta(seconds=1),
    )
    database.update_fix_publication(
        proposal_id,
        {"status": "failed", "error_message": "Private provider detail"},
        expected_status="publishing",
    )

    failed = database.get_user_fix_publication_status(proposal_id, user_one)
    assert failed["publication_status"] == "failed"
    assert failed["retry_eligible"] is True
    assert "publication_error" not in failed
    assert "Private provider detail" not in str(failed)

    other_approval_id = database.create_fix_approval(
        fix_proposal_id=proposal_id,
        user_id=user_two,
        repository_id=proposal["repository_id"],
        pull_number=proposal["pull_number"],
        head_sha=proposal["head_sha"],
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    assert other_approval_id
    other_user_status = database.get_user_fix_publication_status(proposal_id, user_two)
    assert other_user_status["publication_status"] == "failed"
    assert other_user_status["retry_eligible"] is False


def test_fix_retry_start_is_atomic_and_requires_owned_consumed_approval(tmp_path):
    database = ReviewDatabase(tmp_path / "atomic-fix-retry.sqlite3")
    now = datetime.now(timezone.utc)
    user_id = database.upsert_github_user(
        {"id": 707, "login": "retry-owner", "name": "Retry Owner", "avatar_url": ""},
        now,
    )
    review_id = database.save_review_result(_event(), _result(), user_id=user_id)
    proposal_id = database.get_fix_proposal_id(review_id)
    proposal = database.get_fix_proposal(proposal_id)
    approval_id = database.create_fix_approval(
        fix_proposal_id=proposal_id,
        user_id=user_id,
        repository_id=proposal["repository_id"],
        pull_number=proposal["pull_number"],
        head_sha=proposal["head_sha"],
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    assert database.start_fix_publication(
        approval_id,
        user_id,
        proposal_id,
        "feature",
        now + timedelta(seconds=1),
    )
    database.update_fix_publication(
        proposal_id,
        {"status": "failed", "error_message": "Definite rejection."},
        expected_status="publishing",
    )

    assert not database.start_fix_retry(
        proposal_id,
        user_id + 100,
        _event()["head_sha"],
        "feature",
        now + timedelta(seconds=2),
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(
            lambda seconds: database.start_fix_retry(
                proposal_id,
                user_id,
                _event()["head_sha"],
                "feature",
                now + timedelta(seconds=seconds),
            ),
            (3, 4),
        ))

    assert sum(results) == 1
    with Session(database.engine) as session:
        persisted = session.get(FixProposal, proposal_id)
    assert persisted.publication_status == "publishing"
    assert persisted.publication_attempt_count == 2


def test_logout_revokes_session_and_persists_audit_record(tmp_path):
    database = ReviewDatabase(tmp_path / "logout.sqlite3")
    now = datetime.now(timezone.utc)
    user_id = database.upsert_github_user(
        {"id": 303, "login": "logout-user", "name": "Logout User", "avatar_url": ""},
        now,
    )
    session_hash = "f" * 64
    database.create_user_session(
        user_id,
        session_hash,
        "c" * 64,
        "encrypted",
        now,
        now + timedelta(hours=1),
    )
    assert database.revoke_user_session(session_hash, now) is True
    assert database.get_user_session(session_hash, now) is None

    with Session(database.engine) as session:
        audit = session.scalar(select(AuditLog))
    assert audit.user_id == user_id
    assert audit.action == "auth.logout"
    assert audit.outcome == "revoked"


def test_auth_migration_preserves_existing_review_rows(tmp_path):
    database_path = tmp_path / "existing.sqlite3"
    url = f"sqlite:///{database_path}"
    config = Config(str(AGENT_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "0004_fix_publication_branch")

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO repositories "
                "(id, owner, name, created_at, updated_at) VALUES "
                "(1, 'acme', 'widgets', '2025-01-01', '2025-01-01')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO pull_requests "
                "(id, repository_id, number, title, state, head_sha, html_url, created_at, updated_at) "
                "VALUES (1, 1, 7, 'Existing PR', 'open', :sha, '', '2025-01-01', '2025-01-01')"
            ),
            {"sha": "a" * 40},
        )
        connection.execute(
            text(
                "INSERT INTO review_history "
                "(id, job_id, pull_request_id, head_sha, summary, status, publication_status, "
                "created_at, updated_at) VALUES "
                "(1, NULL, 1, :sha, 'Existing review', 'review_completed', "
                "'not_attempted', '2025-01-01', '2025-01-01')"
            ),
            {"sha": "a" * 40},
        )
        connection.execute(
            text(
                "INSERT INTO fix_proposals "
                "(id, review_id, file_path, explanation, updated_code, patch, tests_to_add, "
                "assumptions, structural_validation, publication_status, publication_attempted_at, "
                "publication_error, publication_branch, created_at, updated_at) "
                "VALUES (1, 1, 'src/index.js', 'Existing fix', 'safe()', 'patch', '[]', '[]', '{}', "
                "'failed', '2025-01-02', 'GitHub rejected the request.', 'feature', "
                "'2025-01-01', '2025-01-02')"
            )
        )
    command.upgrade(config, "head")

    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT id, summary, user_id FROM review_history WHERE id=1")
        ).one()
        proposal = connection.execute(
            text(
                "SELECT id, publication_status, publication_attempted_at, publication_error, "
                "publication_branch, publication_attempt_count FROM fix_proposals WHERE id=1"
            )
        ).one()
    assert row == (1, "Existing review", None)
    assert proposal == (
        1,
        "failed",
        "2025-01-02",
        "GitHub rejected the request.",
        "feature",
        1,
    )
