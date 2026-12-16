"""twilio subaccounts on channel_account, and tenant api keys

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-15 00:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.config import get_settings

revision: str = '0003'
down_revision: str | None = '0002'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RLS_TABLES = ("api_key",)


def upgrade() -> None:
    # --- channel_account: the Twilio (sub)account that owns each sender --------------
    # Existing rows keep provider_account_sid NULL: they stay on the platform's own Twilio
    # account from the environment (the Sandbox), exactly as before this migration.
    op.add_column('channel_account', sa.Column('provider_account_sid', sa.String(length=34), nullable=True))
    op.add_column(
        'channel_account',
        sa.Column(
            'provider_metadata',
            postgresql.JSONB(astext_type=sa.Text()),
            server_default='{}',
            nullable=False,
        ),
    )
    op.create_index(
        op.f('ix_channel_account_provider_account_sid'), 'channel_account', ['provider_account_sid'], unique=False
    )
    op.create_check_constraint(
        op.f('ck_channel_account_provider_account_sid_format'),
        'channel_account',
        "provider_account_sid IS NULL OR provider_account_sid ~ '^AC[0-9a-fA-F]{32}$'",
    )
    op.create_check_constraint(
        op.f('ck_channel_account_subaccount_has_credentials'),
        'channel_account',
        "provider_account_sid IS NULL OR credentials_secret_arn IS NOT NULL",
    )
    _create_single_tenant_trigger()

    # --- api_key: per-tenant credentials with a role ---------------------------------
    op.create_table('api_key',
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('restaurant_id', sa.Uuid(), nullable=True),
    sa.Column('key_hash', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("role IN ('owner', 'manager', 'staff')", name=op.f('ck_api_key_role_allowed')),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurant.id'], name=op.f('fk_api_key_restaurant_id_restaurant'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_api_key_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_api_key')),
    sa.UniqueConstraint('key_hash', name=op.f('uq_api_key_key_hash'))
    )
    op.create_index(op.f('ix_api_key_tenant_id'), 'api_key', ['tenant_id'], unique=False)

    _enable_row_level_security()
    _grant_app_role()


def downgrade() -> None:
    for table in RLS_TABLES:
        op.execute(f'DROP POLICY IF EXISTS tenant_isolation ON "{table}"')
    op.drop_index(op.f('ix_api_key_tenant_id'), table_name='api_key')
    op.drop_table('api_key')

    op.execute('DROP TRIGGER IF EXISTS channel_account_single_tenant ON "channel_account"')
    op.execute('DROP FUNCTION IF EXISTS channel_account_single_tenant()')
    op.drop_constraint(op.f('ck_channel_account_subaccount_has_credentials'), 'channel_account', type_='check')
    op.drop_constraint(op.f('ck_channel_account_provider_account_sid_format'), 'channel_account', type_='check')
    op.drop_index(op.f('ix_channel_account_provider_account_sid'), table_name='channel_account')
    op.drop_column('channel_account', 'provider_metadata')
    op.drop_column('channel_account', 'provider_account_sid')


# channel_account is a routing table outside row-level security, so the rule that one
# Twilio subaccount (and one set of stored credentials) serves exactly one tenant is
# enforced here, in the database. The advisory locks make two concurrent inserts of the
# same subaccount wait for each other instead of both passing the check.

def _create_single_tenant_trigger() -> None:
    op.execute(
        """
        CREATE FUNCTION channel_account_single_tenant() RETURNS trigger AS $$
        BEGIN
            IF NEW.provider_account_sid IS NOT NULL THEN
                PERFORM pg_advisory_xact_lock(hashtextextended('channel_account:' || NEW.provider_account_sid, 0));
            END IF;
            IF NEW.credentials_secret_arn IS NOT NULL THEN
                PERFORM pg_advisory_xact_lock(hashtextextended('channel_account:' || NEW.credentials_secret_arn, 0));
            END IF;
            IF EXISTS (
                SELECT 1 FROM channel_account other
                WHERE other.tenant_id <> NEW.tenant_id
                  AND other.id <> NEW.id
                  AND (
                      (NEW.provider_account_sid IS NOT NULL
                          AND other.provider_account_sid = NEW.provider_account_sid)
                      OR (NEW.credentials_secret_arn IS NOT NULL
                          AND other.credentials_secret_arn = NEW.credentials_secret_arn)
                  )
            ) THEN
                RAISE EXCEPTION 'provider account or credentials already belong to another tenant'
                    USING ERRCODE = 'unique_violation', CONSTRAINT = 'channel_account_single_tenant';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER channel_account_single_tenant
        BEFORE INSERT OR UPDATE OF tenant_id, provider_account_sid, credentials_secret_arn
        ON "channel_account"
        FOR EACH ROW EXECUTE FUNCTION channel_account_single_tenant();
        """
    )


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
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON "api_key" TO "{role}";
            END IF;
        END $$;
        """
    )
