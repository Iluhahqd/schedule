"""add admin flag to bans

Revision ID: add_admin_flag_to_bans
Revises: add_short_schedule_flag
Create Date: 2025-01-10 00:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'add_admin_flag_to_bans'
down_revision: Union[str, None] = 'add_short_schedule_flag'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'bans',
        sa.Column('by_admin', sa.Boolean(), nullable=False, server_default='0')
    )
    op.alter_column('bans', 'by_admin', server_default=None)


def downgrade() -> None:
    op.drop_column('bans', 'by_admin')
