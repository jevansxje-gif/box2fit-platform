"""one_off_charges: punch pass sessions and sessions used

Revision ID: d4a7e2c9b815
Revises: c6e4a1f7d392
Create Date: 2026-12-14
"""
from alembic import op
import sqlalchemy as sa

revision = 'd4a7e2c9b815'
down_revision = 'c6e4a1f7d392'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('one_off_charges') as batch:
        batch.add_column(sa.Column('sessions', sa.Integer(), nullable=True))
        batch.add_column(sa.Column('sessions_used', sa.Integer(), nullable=False, server_default='0'))


def downgrade():
    with op.batch_alter_table('one_off_charges') as batch:
        batch.drop_column('sessions_used')
        batch.drop_column('sessions')
