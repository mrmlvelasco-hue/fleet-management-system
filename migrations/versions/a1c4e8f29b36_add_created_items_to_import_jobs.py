"""Add created_items to import_jobs

Revision ID: a1c4e8f29b36
Revises: b8d4f2a6c915
Create Date: 2026-11-27 00:00:00.000000

v317: the Vehicle/Driver/Vendor Excel importers' async job already
tracked which rows FAILED (`errors`) but never which rows SUCCEEDED --
only a bare count. Michael needed the list of vehicles/assignees a
migration actually created, not just the list of problems, to check it
against his source sheet. `created_items` carries that list
({row, identifier} per row), the same shape `errors` uses minus
`problems`.
"""
from alembic import op
import sqlalchemy as sa

revision = 'a1c4e8f29b36'
down_revision = 'b8d4f2a6c915'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('import_jobs',
                  sa.Column('created_items', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('import_jobs', 'created_items')
