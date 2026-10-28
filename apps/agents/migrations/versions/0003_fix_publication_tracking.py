"""Track fix publication attempts and outcomes.

Revision ID: 0003_fix_publication_tracking
Revises: 0002_auth_sessions
"""

from alembic import op
import sqlalchemy as sa

revision = "0003_fix_publication_tracking"
down_revision = "0002_auth_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "fix_proposals",
        sa.Column("publication_attempted_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "fix_proposals",
        sa.Column("publication_error", sa.Text()),
    )
    op.execute(
        "UPDATE fix_proposals SET publication_status = 'pending' "
        "WHERE publication_status <> 'published'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE fix_proposals SET publication_status = 'not_attempted' "
        "WHERE publication_status <> 'published'"
    )
    op.drop_column("fix_proposals", "publication_error")
    op.drop_column("fix_proposals", "publication_attempted_at")
