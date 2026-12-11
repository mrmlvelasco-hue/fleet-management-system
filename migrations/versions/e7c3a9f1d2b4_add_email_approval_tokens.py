"""Secure email approval: email_action_tokens + approval_actions.source

Revision ID: e7c3a9f1d2b4
Revises: d4a9f2c6b8e1
Create Date: 2026-12-11 00:00:00.000000

Additive only. One new table (the single-use, action-bound approval
link records -- token HASHES only, never raw tokens) and one nullable
column on approval_actions recording the channel a decision came
through ("EMAIL"; NULL = the FMS screens, which is every existing row).
Nothing existing is altered or backfilled; downgrade removes both.
"""
from alembic import op
import sqlalchemy as sa

revision = 'e7c3a9f1d2b4'
down_revision = 'd4a9f2c6b8e1'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('approval_actions',
                  sa.Column('source', sa.String(length=10), nullable=True))

    op.create_table(
        'email_action_tokens',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('approval_instance_id', sa.Integer(),
                  sa.ForeignKey('approval_instances.id'), nullable=False),
        sa.Column('approval_task_id', sa.Integer(),
                  sa.ForeignKey('approval_tasks.id'), nullable=False),
        sa.Column('document_type_id', sa.Integer(),
                  sa.ForeignKey('document_types.id'), nullable=False),
        sa.Column('reference_table', sa.String(length=100), nullable=False),
        sa.Column('reference_id', sa.Integer(), nullable=False),
        sa.Column('level_number', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'),
                  nullable=False),
        sa.Column('action', sa.String(length=10), nullable=False),
        sa.Column('status', sa.String(length=10), nullable=False,
                  server_default='ACTIVE'),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('used_at', sa.DateTime(), nullable=True),
        sa.Column('revoked_at', sa.DateTime(), nullable=True),
        sa.Column('revoke_reason', sa.String(length=20), nullable=True),
        sa.Column('approval_action_id', sa.Integer(),
                  sa.ForeignKey('approval_actions.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('created_by', sa.Integer(), nullable=True),
        sa.Column('updated_by', sa.Integer(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False,
                  server_default=sa.true()),
    )
    op.create_index('ix_email_action_tokens_token_hash',
                    'email_action_tokens', ['token_hash'], unique=True)
    op.create_index('ix_email_action_tokens_approval_instance_id',
                    'email_action_tokens', ['approval_instance_id'])
    op.create_index('ix_email_action_tokens_approval_task_id',
                    'email_action_tokens', ['approval_task_id'])
    op.create_index('ix_email_action_tokens_user_id',
                    'email_action_tokens', ['user_id'])
    op.create_index('ix_email_action_tokens_status',
                    'email_action_tokens', ['status'])


def downgrade():
    # Dropping the table drops its indexes with it. Dropping them one by
    # one first fails on MySQL ("needed in a foreign key constraint") for
    # the indexes InnoDB uses to back the FKs.
    op.drop_table('email_action_tokens')
    with op.batch_alter_table('approval_actions') as batch:
        batch.drop_column('source')
