"""add direct-wallet payment fields to payments + merge 3 heads

Revision ID: b0bc5a1d2e3f
Revises: a2e0ad4f2c8d, c720febc8cd2, d7e8f9a0b1c2
Create Date: 2026-12-31

Adds expires_at / crypto_amount / crypto_currency / wallet_address to
``payments`` for direct-wallet invoices (buyer sends crypto to the shop
address; details expire after 10 minutes). All nullable — hosted invoices
leave them null.

This revision also merges the three previously unmerged heads so
``alembic upgrade head`` works again on a fresh VPS deploy.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision: str = 'b0bc5a1d2e3f'
down_revision: Union[str, Sequence[str], None] = (
    'a2e0ad4f2c8d', 'c720febc8cd2', 'd7e8f9a0b1c2')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    existing = {c['name'] for c in inspector.get_columns('payments')}

    if 'expires_at' not in existing:
        op.add_column('payments', sa.Column(
            'expires_at', sa.DateTime(timezone=True), nullable=True))
    if 'crypto_amount' not in existing:
        op.add_column('payments', sa.Column(
            'crypto_amount', sa.Numeric(24, 8), nullable=True))
    if 'crypto_currency' not in existing:
        op.add_column('payments', sa.Column(
            'crypto_currency', sa.String(8), nullable=True))
    if 'wallet_address' not in existing:
        op.add_column('payments', sa.Column(
            'wallet_address', sa.String(128), nullable=True))

    indexes = {i['name'] for i in inspector.get_indexes('payments')}
    if 'ix_payments_expires_at' not in indexes:
        op.create_index('ix_payments_expires_at', 'payments', ['expires_at'])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    existing = {c['name'] for c in inspector.get_columns('payments')}

    indexes = {i['name'] for i in inspector.get_indexes('payments')}
    if 'ix_payments_expires_at' in indexes:
        op.drop_index('ix_payments_expires_at', table_name='payments')
    for col in ('wallet_address', 'crypto_currency', 'crypto_amount', 'expires_at'):
        if col in existing:
            op.drop_column('payments', col)
