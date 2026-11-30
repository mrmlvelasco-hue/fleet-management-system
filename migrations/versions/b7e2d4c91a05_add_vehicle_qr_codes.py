"""Add vehicle_qr_codes (optional Vehicle QR Identification module)

Revision ID: b7e2d4c91a05
Revises: a1c4e8f29b36
Create Date: 2026-11-30 00:00:00.000000

Additive only: one new table, nothing existing is altered. Created
whether or not FMS_VEHICLE_QR_ENABLED is on, so switching the module on
later needs no migration and switching it off deletes nothing.
"""
from alembic import op
import sqlalchemy as sa

revision = 'b7e2d4c91a05'
down_revision = 'a1c4e8f29b36'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'vehicle_qr_codes',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('vehicle_id', sa.Integer(),
                  sa.ForeignKey('vehicles.id'), nullable=False),
        sa.Column('token', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=10), nullable=False,
                  server_default='ACTIVE'),
        sa.Column('replaced_at', sa.DateTime(), nullable=True),
        sa.Column('replaced_by', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('created_by', sa.Integer(), nullable=True),
        sa.Column('updated_by', sa.Integer(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False,
                  server_default=sa.true()),
        sa.UniqueConstraint('token', name='uq_vehicle_qr_codes_token'),
    )
    op.create_index('ix_vehicle_qr_codes_vehicle_id', 'vehicle_qr_codes',
                    ['vehicle_id'])


def downgrade():
    op.drop_index('ix_vehicle_qr_codes_vehicle_id',
                  table_name='vehicle_qr_codes')
    op.drop_table('vehicle_qr_codes')
