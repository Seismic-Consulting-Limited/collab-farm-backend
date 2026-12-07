"""create investment_agreements table

Revision ID: b2e7f4a8c613
Revises: a9c4d8e2f517
Create Date: 2026-12-07 11:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "b2e7f4a8c613"
down_revision: Union[str, Sequence[str], None] = "a9c4d8e2f517"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create investment_agreements table for recording investor agreement & risk acceptance."""
    op.create_table(
        "investment_agreements",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False
        ),
        sa.Column("reference", sa.String(length=64), nullable=False),
        sa.Column(
            "investor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "package_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("packages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "investment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("investments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("amount", sa.Float(), nullable=True),
        sa.Column(
            "agreement_version",
            sa.String(length=40),
            nullable=False,
            server_default="1.0",
        ),
        sa.Column(
            "accepted_terms",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "accepted_risk_disclosure",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("acknowledged_risks", sa.JSON(), nullable=True),
        sa.Column("agreement_summary", sa.Text(), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
        sa.Column(
            "accepted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_investment_agreements_reference",
        "investment_agreements",
        ["reference"],
        unique=True,
    )
    op.create_index(
        "ix_investment_agreements_investor_id",
        "investment_agreements",
        ["investor_id"],
    )
    op.create_index(
        "ix_investment_agreements_package_id",
        "investment_agreements",
        ["package_id"],
    )
    op.create_index(
        "ix_investment_agreements_investment_id",
        "investment_agreements",
        ["investment_id"],
        unique=True,
    )


def downgrade() -> None:
    """Drop investment_agreements table."""
    op.drop_index(
        "ix_investment_agreements_investment_id",
        table_name="investment_agreements",
    )
    op.drop_index(
        "ix_investment_agreements_package_id",
        table_name="investment_agreements",
    )
    op.drop_index(
        "ix_investment_agreements_investor_id",
        table_name="investment_agreements",
    )
    op.drop_index(
        "ix_investment_agreements_reference",
        table_name="investment_agreements",
    )
    op.drop_table("investment_agreements")
