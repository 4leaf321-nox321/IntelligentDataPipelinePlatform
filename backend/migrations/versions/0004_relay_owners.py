"""파이프라인의 담당자(`relay_owners`) — 그 파이프라인의 알림을 받을 사람.

Revision ID: 0004_relay_owners
Revises: 0003_relay_definitions
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0004_relay_owners"
down_revision: Union[str, Sequence[str], None] = "0003_relay_definitions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "relay_owners",
        sa.Column("pipeline_slug", sa.String(length=40), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("created_by_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["created_by_id"],
            ["users.id"],
            name=op.f("fk_relay_owners_created_by_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_relay_owners_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("pipeline_slug", "user_id", name=op.f("pk_relay_owners")),
    )
    op.create_index(op.f("ix_relay_owners_user_id"), "relay_owners", ["user_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_relay_owners_user_id"), table_name="relay_owners")
    op.drop_table("relay_owners")
