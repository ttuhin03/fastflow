"""Add secret_env_keys to pipeline_runs

Revision ID: 042_add_run_secret_env_keys
Revises: 041_align_schema_with_models
Create Date: 2026-12-21

Bestehende Runs behalten NULL. Die API maskiert bei ihnen weiterhin alle Werte, weil
sich nicht mehr feststellen lässt, welche davon Secrets waren.
"""
from alembic import op
import sqlalchemy as sa

revision = "042_add_run_secret_env_keys"
down_revision = "041_align_schema_with_models"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pipeline_runs",
        sa.Column("secret_env_keys", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("pipeline_runs", "secret_env_keys")
