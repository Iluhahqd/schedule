"""add short schedule flag

Revision ID: add_short_schedule_flag
Revises: 20240905_online_minutes
Create Date: 2025-10-07 00:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'add_short_schedule_flag'
down_revision: Union[str, None] = '20240905_online_minutes'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'users',
        sa.Column('is_sched_short', sa.Boolean(), nullable=False, server_default='0')
    )
    op.add_column(
        'chats',
        sa.Column('is_sched_short', sa.Boolean(), nullable=False, server_default='0')
    )
    op.alter_column('users', 'is_sched_short', server_default=None)
    op.alter_column('chats', 'is_sched_short', server_default=None)


def downgrade() -> None:
    op.drop_column('chats', 'is_sched_short')
    op.drop_column('users', 'is_sched_short')
