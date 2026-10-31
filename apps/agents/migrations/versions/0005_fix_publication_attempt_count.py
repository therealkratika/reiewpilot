"""Persist the number of fix publication attempts.

Revision ID: 0005_fix_publication_attempt_count
Revises: 0004_fix_publication_branch
"""

from alembic import op
import sqlalchemy as sa

revision = "0005_fix_publication_attempt_count"
down_revision = "0004_fix_publication_branch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.alter_column(
            "alembic_version",
            "version_num",
            existing_type=sa.String(length=32),
            type_=sa.String(length=64),
            existing_nullable=False,
        )
    op.add_column(
        "fix_proposals",
        sa.Column(
            "publication_attempt_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.execute(
        "UPDATE fix_proposals SET publication_attempt_count = 1 "
        "WHERE publication_attempted_at IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("fix_proposals", "publication_attempt_count")
