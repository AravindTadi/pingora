"""clover pos integration

Seven new tables and nothing else: no existing table or column changes, so an application
that has not been upgraded yet keeps working against a migrated database, and downgrading
only removes the Clover data (connections, menu id mapping, order links, operations, audit).
Tokens are not in the database; a downgrade leaves the stored secrets in the secret store.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-18 00:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.config import get_settings

revision: str = '0004'
down_revision: str | None = '0003'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# pos_connection is a routing table like channel_account: a Clover webhook names a merchant
# before any tenant is known, so it stays outside row-level security. The partial unique
# index on (provider, environment, merchant_id) keeps a merchant on one restaurant.
RLS_TABLES = (
    "pos_oauth_attempt",
    "pos_catalog_snapshot",
    "pos_menu_link",
    "pos_order_link",
    "pos_operation",
    "pos_audit_log",
)
ALL_TABLES = ("pos_connection", *RLS_TABLES)


def upgrade() -> None:
    op.create_table('pos_connection',
    sa.Column('restaurant_id', sa.Uuid(), nullable=False),
    sa.Column('provider', sa.String(length=20), nullable=False),
    sa.Column('environment', sa.String(length=20), nullable=False),
    sa.Column('merchant_id', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('credentials_secret_ref', sa.String(length=2048), nullable=True),
    sa.Column('access_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('refresh_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('token_version', sa.Integer(), nullable=False),
    sa.Column('merchant_name', sa.String(length=200), nullable=True),
    sa.Column('currency', sa.String(length=3), nullable=True),
    sa.Column('order_type_id', sa.String(length=64), nullable=True),
    sa.Column('order_type_label', sa.String(length=200), nullable=True),
    sa.Column('settings', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('active_snapshot_version', sa.Integer(), nullable=True),
    sa.Column('menu_sync_status', sa.String(length=20), nullable=False),
    sa.Column('last_menu_sync_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('menu_sync_requested_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('verify_requested_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error_code', sa.String(length=64), nullable=True),
    sa.Column('authorized_by', sa.String(length=200), nullable=True),
    sa.Column('connected_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('disconnected_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurant.id'], name=op.f('fk_pos_connection_restaurant_id_restaurant'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_pos_connection_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_pos_connection')),
    sa.UniqueConstraint('restaurant_id', 'provider', name=op.f('uq_pos_connection_restaurant_id_provider'))
    )
    op.create_index(op.f('ix_pos_connection_restaurant_id'), 'pos_connection', ['restaurant_id'], unique=False)
    op.create_index(op.f('ix_pos_connection_tenant_id'), 'pos_connection', ['tenant_id'], unique=False)
    op.create_index('uq_pos_connection_merchant', 'pos_connection', ['provider', 'environment', 'merchant_id'], unique=True, postgresql_where=sa.text("status <> 'disconnected'"))
    op.create_table('pos_oauth_attempt',
    sa.Column('restaurant_id', sa.Uuid(), nullable=False),
    sa.Column('provider', sa.String(length=20), nullable=False),
    sa.Column('environment', sa.String(length=20), nullable=False),
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('expected_merchant_id', sa.String(length=64), nullable=True),
    sa.Column('actor', sa.String(length=200), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('consumed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurant.id'], name=op.f('fk_pos_oauth_attempt_restaurant_id_restaurant'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_pos_oauth_attempt_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_pos_oauth_attempt')),
    sa.UniqueConstraint('token_hash', name=op.f('uq_pos_oauth_attempt_token_hash'))
    )
    op.create_index(op.f('ix_pos_oauth_attempt_tenant_id'), 'pos_oauth_attempt', ['tenant_id'], unique=False)
    op.create_table('pos_audit_log',
    sa.Column('connection_id', sa.Uuid(), nullable=True),
    sa.Column('order_id', sa.Uuid(), nullable=True),
    sa.Column('actor', sa.String(length=200), nullable=False),
    sa.Column('action', sa.String(length=60), nullable=False),
    sa.Column('detail', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['connection_id'], ['pos_connection.id'], name=op.f('fk_pos_audit_log_connection_id_pos_connection'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_pos_audit_log_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_pos_audit_log'))
    )
    op.create_index(op.f('ix_pos_audit_log_tenant_id'), 'pos_audit_log', ['tenant_id'], unique=False)
    op.create_table('pos_catalog_snapshot',
    sa.Column('connection_id', sa.Uuid(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('checksum', sa.String(length=64), nullable=False),
    sa.Column('item_count', sa.Integer(), nullable=False),
    sa.Column('issues', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('data', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('fetched_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['connection_id'], ['pos_connection.id'], name=op.f('fk_pos_catalog_snapshot_connection_id_pos_connection'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_pos_catalog_snapshot_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_pos_catalog_snapshot')),
    sa.UniqueConstraint('connection_id', 'version', name=op.f('uq_pos_catalog_snapshot_connection_id_version'))
    )
    op.create_index(op.f('ix_pos_catalog_snapshot_connection_id'), 'pos_catalog_snapshot', ['connection_id'], unique=False)
    op.create_index(op.f('ix_pos_catalog_snapshot_tenant_id'), 'pos_catalog_snapshot', ['tenant_id'], unique=False)
    op.create_table('pos_menu_link',
    sa.Column('connection_id', sa.Uuid(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('local_id', sa.Uuid(), nullable=False),
    sa.Column('pos_id', sa.String(length=64), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['connection_id'], ['pos_connection.id'], name=op.f('fk_pos_menu_link_connection_id_pos_connection'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_pos_menu_link_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_pos_menu_link')),
    sa.UniqueConstraint('connection_id', 'kind', 'local_id', name=op.f('uq_pos_menu_link_connection_id_kind_local_id'))
    )
    op.create_index('ix_pos_menu_link_pos', 'pos_menu_link', ['connection_id', 'kind', 'pos_id'], unique=False)
    op.create_index(op.f('ix_pos_menu_link_tenant_id'), 'pos_menu_link', ['tenant_id'], unique=False)
    op.create_table('pos_order_link',
    sa.Column('connection_id', sa.Uuid(), nullable=False),
    sa.Column('restaurant_id', sa.Uuid(), nullable=False),
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('correlation_key', sa.String(length=64), nullable=False),
    sa.Column('provider_order_id', sa.String(length=64), nullable=True),
    sa.Column('status', sa.String(length=30), nullable=False),
    sa.Column('print_status', sa.String(length=30), nullable=False),
    sa.Column('action_required_reason', sa.String(length=64), nullable=True),
    sa.Column('request', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('payload_hash', sa.String(length=64), nullable=False),
    sa.Column('expected_total_minor', sa.Integer(), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('provider_total_minor', sa.Integer(), nullable=True),
    sa.Column('provider_state', sa.String(length=40), nullable=True),
    sa.Column('provider_payment_state', sa.String(length=40), nullable=True),
    sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('print_requested_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('print_confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('next_reconcile_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('reconcile_attempts', sa.Integer(), nullable=False),
    sa.Column('last_reconciled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['connection_id'], ['pos_connection.id'], name=op.f('fk_pos_order_link_connection_id_pos_connection'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['order_id'], ['order.id'], name=op.f('fk_pos_order_link_order_id_order'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurant.id'], name=op.f('fk_pos_order_link_restaurant_id_restaurant'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_pos_order_link_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_pos_order_link')),
    sa.UniqueConstraint('tenant_id', 'order_id', name=op.f('uq_pos_order_link_tenant_id_order_id'))
    )
    op.create_index(op.f('ix_pos_order_link_order_id'), 'pos_order_link', ['order_id'], unique=False)
    op.create_index('ix_pos_order_link_reconcile', 'pos_order_link', ['connection_id', 'next_reconcile_at'], unique=False)
    op.create_index(op.f('ix_pos_order_link_tenant_id'), 'pos_order_link', ['tenant_id'], unique=False)
    op.create_index('uq_pos_order_link_provider_order', 'pos_order_link', ['connection_id', 'provider_order_id'], unique=True, postgresql_where=sa.text('provider_order_id IS NOT NULL'))
    op.create_table('pos_operation',
    sa.Column('connection_id', sa.Uuid(), nullable=False),
    sa.Column('order_link_id', sa.Uuid(), nullable=False),
    sa.Column('operation_type', sa.String(length=20), nullable=False),
    sa.Column('kind', sa.String(length=10), nullable=False),
    sa.Column('dedupe_key', sa.String(length=200), nullable=False),
    sa.Column('status', sa.String(length=30), nullable=False),
    sa.Column('attempt_count', sa.Integer(), nullable=False),
    sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('provider_id', sa.String(length=64), nullable=True),
    sa.Column('last_http_status', sa.Integer(), nullable=True),
    sa.Column('last_error_code', sa.String(length=64), nullable=True),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('actor', sa.String(length=200), nullable=True),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['connection_id'], ['pos_connection.id'], name=op.f('fk_pos_operation_connection_id_pos_connection'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['order_link_id'], ['pos_order_link.id'], name=op.f('fk_pos_operation_order_link_id_pos_order_link'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_pos_operation_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_pos_operation')),
    sa.UniqueConstraint('connection_id', 'operation_type', 'dedupe_key', name=op.f('uq_pos_operation_connection_id_operation_type_dedupe_key'))
    )
    op.create_index('ix_pos_operation_due', 'pos_operation', ['connection_id', 'status', 'next_attempt_at'], unique=False)
    op.create_index(op.f('ix_pos_operation_order_link_id'), 'pos_operation', ['order_link_id'], unique=False)
    op.create_index(op.f('ix_pos_operation_tenant_id'), 'pos_operation', ['tenant_id'], unique=False)

    _enable_row_level_security()
    _grant_app_role()


def downgrade() -> None:
    for table in RLS_TABLES:
        op.execute(f'DROP POLICY IF EXISTS tenant_isolation ON "{table}"')
    op.drop_index(op.f('ix_pos_operation_tenant_id'), table_name='pos_operation')
    op.drop_index(op.f('ix_pos_operation_order_link_id'), table_name='pos_operation')
    op.drop_index('ix_pos_operation_due', table_name='pos_operation')
    op.drop_table('pos_operation')
    op.drop_index('uq_pos_order_link_provider_order', table_name='pos_order_link', postgresql_where=sa.text('provider_order_id IS NOT NULL'))
    op.drop_index(op.f('ix_pos_order_link_tenant_id'), table_name='pos_order_link')
    op.drop_index('ix_pos_order_link_reconcile', table_name='pos_order_link')
    op.drop_index(op.f('ix_pos_order_link_order_id'), table_name='pos_order_link')
    op.drop_table('pos_order_link')
    op.drop_index(op.f('ix_pos_menu_link_tenant_id'), table_name='pos_menu_link')
    op.drop_index('ix_pos_menu_link_pos', table_name='pos_menu_link')
    op.drop_table('pos_menu_link')
    op.drop_index(op.f('ix_pos_catalog_snapshot_tenant_id'), table_name='pos_catalog_snapshot')
    op.drop_index(op.f('ix_pos_catalog_snapshot_connection_id'), table_name='pos_catalog_snapshot')
    op.drop_table('pos_catalog_snapshot')
    op.drop_index(op.f('ix_pos_audit_log_tenant_id'), table_name='pos_audit_log')
    op.drop_table('pos_audit_log')
    op.drop_index(op.f('ix_pos_oauth_attempt_tenant_id'), table_name='pos_oauth_attempt')
    op.drop_table('pos_oauth_attempt')
    op.drop_index('uq_pos_connection_merchant', table_name='pos_connection', postgresql_where=sa.text("status <> 'disconnected'"))
    op.drop_index(op.f('ix_pos_connection_tenant_id'), table_name='pos_connection')
    op.drop_index(op.f('ix_pos_connection_restaurant_id'), table_name='pos_connection')
    op.drop_table('pos_connection')


# Same policy as 0001: tenant_id must equal the per-transaction setting app.tenant_id.

def _enable_row_level_security() -> None:
    tenant_expr = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    for table in RLS_TABLES:
        op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
        op.execute(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
        op.execute(
            f'CREATE POLICY tenant_isolation ON "{table}" USING ({tenant_expr}) WITH CHECK ({tenant_expr})'
        )


def _grant_app_role() -> None:
    """Tables created after 0001 are not covered by its GRANT ... ON ALL TABLES."""
    role = get_settings().database_app_role
    tables = ", ".join(f'"{table}"' for table in ALL_TABLES)
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON {tables} TO "{role}";
            END IF;
        END $$;
        """
    )
