"""remove legacy non-tranche pending disbursements

Revision ID: f7b3e9c1d412
Revises: e4b8d2f1a309
Create Date: 2026-12-03 11:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f7b3e9c1d412"
down_revision: Union[str, Sequence[str], None] = "e4b8d2f1a309"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Remove auto-generated full-allocation PENDING disbursements that have no tranche_number."""
    op.execute(
        sa.text(
            """
            DELETE FROM disbursements
            WHERE tranche_number IS NULL
              AND status = 'PENDING'
              AND id NOT IN (
                  SELECT disbursement_id
                  FROM settlements
                  WHERE disbursement_id IS NOT NULL
              )
            """
        )
    )


def downgrade() -> None:
    """Irreversible cleanup of legacy auto-generated non-tranche pending rows."""
    pass
