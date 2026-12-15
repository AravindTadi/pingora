"""print stations and print jobs

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-14 00:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.config import get_settings

revision: str = '0002'
down_revision: str | None = '0001'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RLS_TABLES = ("print_station", "print_job")


def upgrade() -> None:
    op.create_table('print_station',
    sa.Column('restaurant_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('auto_print', sa.Boolean(), nullable=False),
    sa.Column('paper_width_mm', sa.Integer(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('paper_width_mm IN (58, 80)', name=op.f('ck_print_station_paper_width_allowed')),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurant.id'], name=op.f('fk_print_station_restaurant_id_restaurant'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_print_station_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_print_station'))
    )
    op.create_index(op.f('ix_print_station_restaurant_id'), 'print_station', ['restaurant_id'], unique=False)
    op.create_index(op.f('ix_print_station_tenant_id'), 'print_station', ['tenant_id'], unique=False)
    op.create_table('print_job',
    sa.Column('restaurant_id', sa.Uuid(), nullable=False),
    sa.Column('station_id', sa.Uuid(), nullable=False),
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('order_number', sa.Integer(), nullable=False),
    sa.Column('reason', sa.String(length=20), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('last_error', sa.String(length=500), nullable=True),
    sa.Column('dedupe_key', sa.String(length=200), nullable=False),
    sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('printed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['order_id'], ['order.id'], name=op.f('fk_print_job_order_id_order'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurant.id'], name=op.f('fk_print_job_restaurant_id_restaurant'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['station_id'], ['print_station.id'], name=op.f('fk_print_job_station_id_print_station'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], name=op.f('fk_print_job_tenant_id_tenant'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_print_job')),
    sa.UniqueConstraint('tenant_id', 'dedupe_key', name=op.f('uq_print_job_tenant_id_dedupe_key'))
    )
    op.create_index('ix_print_job_claim', 'print_job', ['station_id', 'status', 'created_at'], unique=False)
    op.create_index(op.f('ix_print_job_order_id'), 'print_job', ['order_id'], unique=False)
    op.create_index(op.f('ix_print_job_tenant_id'), 'print_job', ['tenant_id'], unique=False)

    _enable_row_level_security()
    _grant_app_role()


def downgrade() -> None:
    for table in RLS_TABLES:
        op.execute(f'DROP POLICY IF EXISTS tenant_isolation ON "{table}"')
    op.drop_index(op.f('ix_print_job_tenant_id'), table_name='print_job')
    op.drop_index(op.f('ix_print_job_order_id'), table_name='print_job')
    op.drop_index('ix_print_job_claim', table_name='print_job')
    op.drop_table('print_job')
    op.drop_index(op.f('ix_print_station_tenant_id'), table_name='print_station')
    op.drop_index(op.f('ix_print_station_restaurant_id'), table_name='print_station')
    op.drop_table('print_station')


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
                GRANT SELECT, INSERT, UPDATE, DELETE ON "print_station", "print_job" TO "{role}";
            END IF;
        END $$;
        """
    )
