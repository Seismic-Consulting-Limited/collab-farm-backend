"""reset disbursed_at on partially disbursed milestones

Revision ID: a9c4d8e2f517
Revises: f7b3e9c1d412
Create Date: 2026-12-03 12:48:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a9c4d8e2f517"
down_revision: Union[str, Sequence[str], None] = "f7b3e9c1d412"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Reset disbursed_at to NULL on any milestone that still has PENDING or REVIEWING disbursements."""
    op.execute(
        sa.text(
            """
            UPDATE disbursement_milestones
            SET disbursed_at = NULL
            WHERE disbursed_at IS NOT NULL
              AND EXISTS (
                  SELECT 1
                  FROM disbursements
                  WHERE disbursements.milestone_id = disbursement_milestones.id
                    AND disbursements.status IN ('PENDING', 'REVIEWING')
              )
            """
        )
    )


def downgrade() -> None:
    """Data repair migration; no schema changes to revert."""
    pass
