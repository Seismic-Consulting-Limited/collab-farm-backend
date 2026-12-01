"""add closed package status

Revision ID: a7c9e2d4f108
Revises: ec1f90092ee2
Create Date: 2026-12-01 09:20:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a7c9e2d4f108"
down_revision: Union[str, Sequence[str], None] = "ec1f90092ee2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Allow CLOSED in packages.status CHECK constraint (if present) and close expired ACTIVE packages."""
    op.execute(
        """
        DO $$
        DECLARE
            constraint_rec RECORD;
        BEGIN
            FOR constraint_rec IN
                SELECT con.conname
                FROM pg_constraint con
                JOIN pg_class rel ON rel.oid = con.conrelid
                JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                WHERE rel.relname = 'packages'
                  AND nsp.nspname = current_schema()
                  AND con.contype = 'c'
                  AND pg_get_constraintdef(con.oid) ILIKE '%status%'
                  AND pg_get_constraintdef(con.oid) NOT ILIKE '%review_status%'
            LOOP
                EXECUTE format('ALTER TABLE packages DROP CONSTRAINT %I', constraint_rec.conname);
            END LOOP;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE packages
        ADD CONSTRAINT packagestatus
        CHECK (status IN ('PENDING', 'ACTIVE', 'CLOSED', 'DISBURSED', 'COMPLETED'));
        """
    )
    op.execute(
        """
        UPDATE packages
        SET status = 'CLOSED'
        WHERE status = 'ACTIVE'
          AND funding_closes_on < CURRENT_DATE;
        """
    )


def downgrade() -> None:
    """Revert CLOSED packages back to ACTIVE and restore original CHECK constraint."""
    op.execute(
        """
        UPDATE packages
        SET status = 'ACTIVE'
        WHERE status = 'CLOSED';
        """
    )
    op.execute("ALTER TABLE packages DROP CONSTRAINT IF EXISTS packagestatus;")
    op.execute(
        """
        ALTER TABLE packages
        ADD CONSTRAINT packagestatus
        CHECK (status IN ('PENDING', 'ACTIVE', 'DISBURSED', 'COMPLETED'));
        """
    )
