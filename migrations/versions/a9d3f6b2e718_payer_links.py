"""payer_links: someone other than the account holder pays for one membership

Revision ID: a9d3f6b2e718
Revises: d4a7e2c9b815
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = 'a9d3f6b2e718'
down_revision = 'd4a7e2c9b815'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'payer_links',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('client_account_id', sa.Integer(), sa.ForeignKey('client_accounts.id'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('attendee_id', sa.Integer(), sa.ForeignKey('attendee_profiles.id'), nullable=False),
        sa.Column('kind', sa.String(8), nullable=False),
        sa.Column('token_hash', sa.String(64), nullable=False, unique=True),
        sa.Column('name', sa.String(120), nullable=False),
        sa.Column('email', sa.String(255), nullable=False),
        sa.Column('phone', sa.String(40)),
        sa.Column('first_charge_on', sa.Date()),
        sa.Column('created_by', sa.String(120)),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('revoked_at', sa.DateTime()),
        sa.Column('claimed_at', sa.DateTime()),
        sa.Column('completed_at', sa.DateTime()),
        sa.Column('stopped_at', sa.DateTime()),
        sa.Column('stripe_customer_id', sa.String(64)),
        sa.Column('stripe_setup_intent_id', sa.String(64)),
        sa.Column('card_brand', sa.String(20)),
        sa.Column('card_last4', sa.String(4)),
        sa.Column('subscription_id', sa.Integer()),
        sa.Column('replaced_stripe_id', sa.String(64)),
        sa.Column('replaced_done_at', sa.DateTime()),
        sa.Column('confirmed_at', sa.DateTime()),
        sa.Column('problem', sa.String(12)),
        sa.Column('agreed', sa.JSON()),
        sa.Column('agreed_at', sa.DateTime()),
        sa.Column('agreed_ip', sa.String(64)),
    )
    for col in ('client_account_id', 'user_id', 'attendee_id', 'replaced_stripe_id'):
        op.create_index(f'ix_payer_links_{col}', 'payer_links', [col])
    op.add_column('subscriptions', sa.Column('payer_link_id', sa.Integer(), nullable=True))
    op.create_index('ix_subscriptions_payer_link_id', 'subscriptions', ['payer_link_id'])


def downgrade():
    op.drop_index('ix_subscriptions_payer_link_id', 'subscriptions')
    with op.batch_alter_table('subscriptions') as batch:
        batch.drop_column('payer_link_id')
    op.drop_table('payer_links')
