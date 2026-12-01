"""add disbursement milestones and tranche fields

Revision ID: c3e5f8a2b914
Revises: a7c9e2d4f108
Create Date: 2026-12-01 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "c3e5f8a2b914"
down_revision: Union[str, Sequence[str], None] = "a7c9e2d4f108"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create disbursement_milestones table and link tranches on disbursements."""
    op.create_table(
        "disbursement_milestones",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "package_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("packages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "cooperative_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "submitted_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "reviewed_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("tranche_number", sa.Integer(), nullable=False),
        sa.Column("tranche_name", sa.String(length=120), nullable=False),
        sa.Column("tranche_amount", sa.Float(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column(
            "status",
            sa.Enum("PENDING", "APPROVED", "REJECTED", name="milestonestatus", native_enum=False),
            nullable=False,
            server_default="PENDING",
        ),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("disbursed_at", sa.DateTime(timezone=True), nullable=True),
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
        "ix_disbursement_milestones_package_id",
        "disbursement_milestones",
        ["package_id"],
    )
    op.create_index(
        "ix_disbursement_milestones_cooperative_id",
        "disbursement_milestones",
        ["cooperative_id"],
    )

    op.add_column("disbursements", sa.Column("tranche_number", sa.Integer(), nullable=True))
    op.add_column("disbursements", sa.Column("tranche_name", sa.String(length=120), nullable=True))
    op.add_column(
        "disbursements",
        sa.Column(
            "milestone_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("disbursement_milestones.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_disbursements_milestone_id",
        "disbursements",
        ["milestone_id"],
    )


def downgrade() -> None:
    """Drop tranche columns from disbursements and drop disbursement_milestones."""
    op.drop_index("ix_disbursements_milestone_id", table_name="disbursements")
    op.drop_column("disbursements", "milestone_id")
    op.drop_column("disbursements", "tranche_name")
    op.drop_column("disbursements", "tranche_number")

    op.drop_index(
        "ix_disbursement_milestones_cooperative_id",
        table_name="disbursement_milestones",
    )
    op.drop_index(
        "ix_disbursement_milestones_package_id",
        table_name="disbursement_milestones",
    )
    op.drop_table("disbursement_milestones")
