"""add investor payout fields to settlements

Revision ID: d9a4c1e7f205
Revises: c3e5f8a2b914
Create Date: 2026-12-01 10:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "d9a4c1e7f205"
down_revision: Union[str, Sequence[str], None] = "c3e5f8a2b914"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Track when and by whom verified settlement funds were paid out to investors' wallets."""
    op.add_column(
        "settlements",
        sa.Column("investors_paid_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "settlements",
        sa.Column(
            "investors_paid_by_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "settlements_investors_paid_by_id_fkey",
        "settlements",
        "users",
        ["investors_paid_by_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    """Drop investor payout tracking fields from settlements."""
    op.drop_constraint(
        "settlements_investors_paid_by_id_fkey", "settlements", type_="foreignkey"
    )
    op.drop_column("settlements", "investors_paid_by_id")
    op.drop_column("settlements", "investors_paid_at")
