"""add invoices table (purchase PDF receipts)

Revision ID: c9d0e1f2a3b4
Revises: b0bc5a1d2e3f
Create Date: 2026-12-31

One row per successful purchase (single-buy or cart checkout). ``items``
is a JSON snapshot of the bought lines including the delivered codes, so
the buyer-facing invoice PDF can be regenerated identically at any time
from the "My Invoices" menu.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision: str = 'c9d0e1f2a3b4'
down_revision: Union[str, Sequence[str], None] = 'b0bc5a1d2e3f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    if 'invoices' not in inspector.get_table_names():
        op.create_table(
            'invoices',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('user_id', sa.BigInteger(), nullable=True),
            sa.Column('items', sa.JSON(), nullable=False),
            sa.Column('total', sa.Numeric(12, 2), nullable=False),
            sa.Column('currency', sa.String(8), nullable=False),
            sa.Column('payment_method', sa.String(32), nullable=False),
            sa.Column('status', sa.String(16), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.ForeignKeyConstraint(['user_id'], ['users.telegram_id'],
                                    ondelete='SET NULL'),
        )
        op.create_index('ix_invoices_user_id', 'invoices', ['user_id'])
        op.create_index('ix_invoices_user_created_id', 'invoices',
                        ['user_id', 'created_at', 'id'])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if 'invoices' in inspector.get_table_names():
        op.drop_table('invoices')
