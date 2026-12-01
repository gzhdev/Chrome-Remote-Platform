"""Add review-driven columns: console session key binding, capture epoch/gen, instance cleanup_pending."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a2f8c31e9012"
down_revision: str | Sequence[str] | None = "7cbc971042dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "console_sessions",
        sa.Column("api_key_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        op.f("ix_console_sessions_api_key_id"),
        "console_sessions",
        ["api_key_id"],
        unique=False,
    )
    op.create_foreign_key(
        "fk_console_sessions_api_key_id_api_keys",
        "console_sessions",
        "api_keys",
        ["api_key_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.add_column(
        "browser_instances",
        sa.Column(
            "cleanup_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )

    op.add_column(
        "captures",
        sa.Column("lease_epoch", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "captures",
        sa.Column("instance_generation", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("captures", "instance_generation")
    op.drop_column("captures", "lease_epoch")
    op.drop_column("browser_instances", "cleanup_pending")
    op.drop_constraint(
        "fk_console_sessions_api_key_id_api_keys",
        "console_sessions",
        type_="foreignkey",
    )
    op.drop_index(op.f("ix_console_sessions_api_key_id"), table_name="console_sessions")
    op.drop_column("console_sessions", "api_key_id")
