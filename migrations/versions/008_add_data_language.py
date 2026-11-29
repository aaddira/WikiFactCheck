"""Add a data language to datasets, pairs and test sample sets.

Revision ID: 008
Revises: 007
Create Date: 2026-11-29 12:00:00.000000

Arabic and English data are kept apart: every dataset, pair and test set carries its language.
All existing rows are English (server default), so nothing changes for current data.
"""
from alembic import op
import sqlalchemy as sa


revision = '008'
down_revision = '007'
branch_labels = None
depends_on = None


def upgrade():
    for table in ('datasets', 'pairs', 'test_sample_sets'):
        op.add_column(table, sa.Column('language', sa.String(length=8), nullable=False, server_default='en'))
    op.create_index('ix_pairs_language', 'pairs', ['language'])


def downgrade():
    op.drop_index('ix_pairs_language', table_name='pairs')
    for table in ('test_sample_sets', 'pairs', 'datasets'):
        op.drop_column(table, 'language')
