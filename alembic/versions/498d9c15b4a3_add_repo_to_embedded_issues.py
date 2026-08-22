"""add_repo_to_embedded_issues

Revision ID: 498d9c15b4a3
Revises: de99b61f9168
Create Date: 2026-08-10 22:24:12.909934

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '498d9c15b4a3'
down_revision: Union[str, Sequence[str], None] = 'de99b61f9168'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """
    Ensures embedded_issues exists with the repo column and composite unique.

    Two cases handled:
    1. Table doesn't exist yet (fresh install) — create it from scratch.
    2. Table exists without repo column (old install) — add column + swap constraints.
    """
    conn = op.get_bind()
    table_exists = conn.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'embedded_issues')")
    ).scalar()

    if not table_exists:
        # Fresh install: create the table with the correct schema from the start.
        # Ensure the pgvector extension is enabled — required for the vector(768) type.
        op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
        op.execute(sa.text("""
            CREATE TABLE embedded_issues (
                id SERIAL PRIMARY KEY,
                repo VARCHAR NOT NULL,
                issue_number INTEGER NOT NULL,
                issue_text TEXT NOT NULL,
                embedding vector(768),
                CONSTRAINT uq_repo_issue_number UNIQUE (repo, issue_number)
            )
        """))
    else:
        # Existing table: add repo column and swap the unique constraint.
        col_exists = conn.execute(
            sa.text("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='embedded_issues' AND column_name='repo')")
        ).scalar()

        if not col_exists:
            op.add_column(
                "embedded_issues",
                sa.Column("repo", sa.String(), nullable=False, server_default="unknown/repo")
            )
            op.alter_column("embedded_issues", "repo", server_default=None)
            op.drop_constraint("embedded_issues_issue_number_key", "embedded_issues", type_="unique")
            op.create_unique_constraint(
                "uq_repo_issue_number", "embedded_issues", ["repo", "issue_number"]
            )


def downgrade() -> None:
    """Reverse: restore single-column unique on issue_number, drop repo column."""
    op.drop_constraint("uq_repo_issue_number", "embedded_issues", type_="unique")
    op.create_unique_constraint(
        "embedded_issues_issue_number_key", "embedded_issues", ["issue_number"]
    )
    op.drop_column("embedded_issues", "repo")

