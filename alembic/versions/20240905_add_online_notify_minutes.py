"""add online notify minutes

Revision ID: 20240905_online_minutes
Revises: add_last_activity
Create Date: 2024-09-05
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '20240905_online_minutes'
down_revision: Union[str, None] = 'add_last_activity'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('online_notify_minutes', sa.Integer(), nullable=False, server_default='5'))
    op.add_column('chats', sa.Column('online_notify_minutes', sa.Integer(), nullable=False, server_default='5'))
    op.alter_column('users', 'online_notify_minutes', server_default=None)
    op.alter_column('chats', 'online_notify_minutes', server_default=None)


def downgrade() -> None:
    op.drop_column('chats', 'online_notify_minutes')
    op.drop_column('users', 'online_notify_minutes')
