"""Add incidents and incident_status_history (optional Accident &
Incident Management module)

Revision ID: c3f8a1d6e7b2
Revises: b7e2d4c91a05
Create Date: 2026-11-30 00:00:00.000000

Additive only: two new tables, nothing existing altered. Created whether
or not FMS_INCIDENT_MODULE_ENABLED is on, so switching the module on
needs no migration and switching it off deletes nothing.
"""
from alembic import op
import sqlalchemy as sa

revision = 'c3f8a1d6e7b2'
down_revision = 'b7e2d4c91a05'
branch_labels = None
depends_on = None


def _audit_columns():
    return [
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('created_by', sa.Integer(), nullable=True),
        sa.Column('updated_by', sa.Integer(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False,
                  server_default=sa.true()),
    ]


def upgrade():
    op.create_table(
        'incidents',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('document_number', sa.String(length=40), nullable=True),
        sa.Column('incident_type', sa.String(length=40), nullable=False),
        sa.Column('occurred_at', sa.DateTime(), nullable=False),
        sa.Column('vehicle_id', sa.Integer(),
                  sa.ForeignKey('vehicles.id'), nullable=False),
        sa.Column('driver_id', sa.Integer(),
                  sa.ForeignKey('drivers.id'), nullable=True),
        sa.Column('branch_id', sa.Integer(),
                  sa.ForeignKey('branches.id'), nullable=True),
        sa.Column('company_id', sa.Integer(),
                  sa.ForeignKey('org_companies.id'), nullable=True),
        sa.Column('latitude', sa.Numeric(10, 7), nullable=True),
        sa.Column('longitude', sa.Numeric(10, 7), nullable=True),
        sa.Column('location_accuracy_m', sa.Numeric(8, 1), nullable=True),
        sa.Column('location_text', sa.String(length=255), nullable=True),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('status', sa.String(length=24), nullable=False,
                  server_default='SUBMITTED'),
        sa.Column('reported_by', sa.Integer(),
                  sa.ForeignKey('users.id'), nullable=False),
        sa.Column('findings', sa.Text(), nullable=True),
        sa.Column('resolution', sa.Text(), nullable=True),
        sa.Column('resolved_at', sa.DateTime(), nullable=True),
        sa.Column('closed_at', sa.DateTime(), nullable=True),
        sa.Column('maintenance_order_id', sa.Integer(),
                  sa.ForeignKey('maintenance_orders.id'), nullable=True),
        sa.Column('client_uuid', sa.String(length=36), nullable=True),
        *_audit_columns(),
        sa.UniqueConstraint('document_number',
                            name='uq_incidents_document_number'),
        sa.UniqueConstraint('client_uuid', name='uq_incidents_client_uuid'),
    )
    op.create_index('ix_incidents_document_number', 'incidents',
                    ['document_number'])
    op.create_index('ix_incidents_vehicle_id', 'incidents', ['vehicle_id'])
    op.create_index('ix_incidents_status', 'incidents', ['status'])
    op.create_index('ix_incidents_reported_by', 'incidents', ['reported_by'])

    op.create_table(
        'incident_status_history',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('incident_id', sa.Integer(),
                  sa.ForeignKey('incidents.id'), nullable=False),
        sa.Column('from_status', sa.String(length=24), nullable=True),
        sa.Column('to_status', sa.String(length=24), nullable=False),
        sa.Column('remarks', sa.Text(), nullable=True),
        sa.Column('changed_by', sa.Integer(),
                  sa.ForeignKey('users.id'), nullable=True),
        *_audit_columns(),
    )
    op.create_index('ix_incident_status_history_incident_id',
                    'incident_status_history', ['incident_id'])


def downgrade():
    op.drop_index('ix_incident_status_history_incident_id',
                  table_name='incident_status_history')
    op.drop_table('incident_status_history')
    op.drop_index('ix_incidents_reported_by', table_name='incidents')
    op.drop_index('ix_incidents_status', table_name='incidents')
    op.drop_index('ix_incidents_vehicle_id', table_name='incidents')
    op.drop_index('ix_incidents_document_number', table_name='incidents')
    op.drop_table('incidents')
