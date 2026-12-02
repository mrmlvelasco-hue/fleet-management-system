"""Add mobile_devices and the Emergency Force-Track tables
(optional module FMS_FORCE_TRACK_ENABLED)

Revision ID: d4a9f2c6b8e1
Revises: c3f8a1d6e7b2
Create Date: 2026-12-02 00:00:00.000000

Additive only: four new tables, nothing existing altered. Created
whether or not the module is switched on, so switching it on needs no
migration and switching it off deletes nothing.
"""
from alembic import op
import sqlalchemy as sa

revision = 'd4a9f2c6b8e1'
down_revision = 'c3f8a1d6e7b2'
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
        'mobile_devices',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('device_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'),
                  nullable=True),
        sa.Column('platform', sa.String(length=10), nullable=False),
        sa.Column('push_provider', sa.String(length=10), nullable=False),
        sa.Column('push_token', sa.String(length=512), nullable=True),
        sa.Column('token_updated_at', sa.DateTime(), nullable=True),
        sa.Column('token_invalid_at', sa.DateTime(), nullable=True),
        sa.Column('app_version', sa.String(length=40), nullable=True),
        sa.Column('os_version', sa.String(length=60), nullable=True),
        sa.Column('device_model', sa.String(length=120), nullable=True),
        sa.Column('location_permission', sa.String(length=15),
                  nullable=False),
        sa.Column('notifications_allowed', sa.Boolean(), nullable=False),
        sa.Column('background_session', sa.Boolean(), nullable=False),
        sa.Column('battery_unrestricted', sa.Boolean(), nullable=True),
        sa.Column('last_seen_at', sa.DateTime(), nullable=True),
        *_audit_columns(),
        sa.UniqueConstraint('device_id', name='uq_mobile_devices_device_id'),
    )
    op.create_index('ix_mobile_devices_user_id', 'mobile_devices',
                    ['user_id'])
    # A prefix index: MySQL utf8mb4 cannot index all 512 characters, and
    # the first 191 are already unique for any real FCM token.
    op.create_index('ix_mobile_devices_push_token', 'mobile_devices',
                    ['push_token'], mysql_length={'push_token': 191})

    op.create_table(
        'force_track_requests',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('document_number', sa.String(length=40), nullable=True),
        sa.Column('client_uuid', sa.String(length=36), nullable=True),
        sa.Column('vehicle_id', sa.Integer(), sa.ForeignKey('vehicles.id'),
                  nullable=False),
        sa.Column('driver_id', sa.Integer(), sa.ForeignKey('drivers.id'),
                  nullable=True),
        sa.Column('target_user_id', sa.Integer(), sa.ForeignKey('users.id'),
                  nullable=False),
        sa.Column('requested_by', sa.Integer(), sa.ForeignKey('users.id'),
                  nullable=False),
        sa.Column('reason_code', sa.String(length=30), nullable=False),
        sa.Column('reason_text', sa.Text(), nullable=False),
        sa.Column('duration_seconds', sa.Integer(), nullable=False),
        sa.Column('interval_seconds', sa.Integer(), nullable=False),
        sa.Column('starts_at', sa.DateTime(), nullable=False),
        sa.Column('ends_at', sa.DateTime(), nullable=False),
        sa.Column('status', sa.String(length=12), nullable=False,
                  server_default='ACTIVE'),
        sa.Column('delivery_state', sa.String(length=20), nullable=False,
                  server_default='NO_DEVICE'),
        sa.Column('tracking_session_uuid', sa.String(length=36),
                  nullable=True),
        sa.Column('tracking_device_id', sa.String(length=64), nullable=True),
        sa.Column('tracking_started_at', sa.DateTime(), nullable=True),
        sa.Column('push_attempts', sa.Integer(), nullable=False,
                  server_default='0'),
        sa.Column('last_push_at', sa.DateTime(), nullable=True),
        sa.Column('cancelled_by', sa.Integer(), sa.ForeignKey('users.id'),
                  nullable=True),
        sa.Column('cancelled_at', sa.DateTime(), nullable=True),
        sa.Column('cancel_reason', sa.String(length=255), nullable=True),
        sa.Column('ended_at', sa.DateTime(), nullable=True),
        *_audit_columns(),
        sa.UniqueConstraint('document_number',
                            name='uq_force_track_requests_document_number'),
        sa.UniqueConstraint('client_uuid',
                            name='uq_force_track_requests_client_uuid'),
    )
    op.create_index('ix_force_track_requests_document_number',
                    'force_track_requests', ['document_number'])
    op.create_index('ix_force_track_requests_vehicle_id',
                    'force_track_requests', ['vehicle_id'])
    op.create_index('ix_force_track_requests_target_user_id',
                    'force_track_requests', ['target_user_id'])
    op.create_index('ix_force_track_requests_ends_at',
                    'force_track_requests', ['ends_at'])
    op.create_index('ix_force_track_requests_status',
                    'force_track_requests', ['status'])
    op.create_index('ix_force_track_requests_tracking_session_uuid',
                    'force_track_requests', ['tracking_session_uuid'])
    op.create_index('ix_force_track_requests_vehicle_status',
                    'force_track_requests', ['vehicle_id', 'status'])

    op.create_table(
        'force_track_events',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('request_id', sa.Integer(),
                  sa.ForeignKey('force_track_requests.id'), nullable=False),
        sa.Column('event', sa.String(length=20), nullable=False),
        sa.Column('detail', sa.String(length=500), nullable=True),
        sa.Column('actor_user_id', sa.Integer(), sa.ForeignKey('users.id'),
                  nullable=True),
        sa.Column('device_id', sa.String(length=64), nullable=True),
        sa.Column('occurred_at', sa.DateTime(), nullable=True),
        sa.Column('recorded_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_force_track_events_request_id',
                    'force_track_events', ['request_id'])

    op.create_table(
        'force_track_consents',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'),
                  nullable=False),
        sa.Column('notice_hash', sa.String(length=64), nullable=False),
        sa.Column('notice_text', sa.Text(), nullable=False),
        sa.Column('device_id', sa.String(length=64), nullable=True),
        sa.Column('accepted_at', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('user_id', 'notice_hash',
                            name='uq_force_track_consents_user_notice'),
    )


def downgrade():
    op.drop_table('force_track_consents')
    op.drop_index('ix_force_track_events_request_id',
                  table_name='force_track_events')
    op.drop_table('force_track_events')
    for name in ('vehicle_status', 'tracking_session_uuid', 'status',
                 'ends_at', 'target_user_id', 'vehicle_id',
                 'document_number'):
        op.drop_index(f'ix_force_track_requests_{name}',
                      table_name='force_track_requests')
    op.drop_table('force_track_requests')
    op.drop_index('ix_mobile_devices_push_token',
                  table_name='mobile_devices')
    op.drop_index('ix_mobile_devices_user_id', table_name='mobile_devices')
    op.drop_table('mobile_devices')
