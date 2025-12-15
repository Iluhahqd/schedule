"""
Update semester boundaries with session dates
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'semester_boundaries'
down_revision = '20250220_welcome_sent_chats'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column('semester_boundaries', 'first_date', new_column_name='regular_first_date')
    op.alter_column('semester_boundaries', 'last_date', new_column_name='regular_last_date')

    op.add_column('semester_boundaries', sa.Column('session_first_date', sa.String(length=20), nullable=True))
    op.add_column('semester_boundaries', sa.Column('session_last_date', sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column('semester_boundaries', 'session_last_date')
    op.drop_column('semester_boundaries', 'session_first_date')

    op.alter_column('semester_boundaries', 'regular_last_date', new_column_name='last_date')
    op.alter_column('semester_boundaries', 'regular_first_date', new_column_name='first_date')
