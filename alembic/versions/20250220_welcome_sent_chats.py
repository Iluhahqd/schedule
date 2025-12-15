"""
Add welcome_sent flag to chats
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '20250220_welcome_sent_chats'
down_revision = 'add_admin_flag_to_bans'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('chats', sa.Column('welcome_sent', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.alter_column('chats', 'welcome_sent', server_default=None)


def downgrade() -> None:
    op.drop_column('chats', 'welcome_sent')
