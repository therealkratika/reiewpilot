"""Persist the branch used for each fix publication attempt.

Revision ID: 0004_fix_publication_branch
Revises: 0003_fix_publication_tracking
"""

from alembic import op
import sqlalchemy as sa

revision = "0004_fix_publication_branch"
down_revision = "0003_fix_publication_tracking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "fix_proposals",
        sa.Column("publication_branch", sa.String(length=255)),
    )
    op.create_index(
        "ix_fix_proposals_publication_status",
        "fix_proposals",
        ["publication_status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_fix_proposals_publication_status",
        table_name="fix_proposals",
    )
    op.drop_column("fix_proposals", "publication_branch")
