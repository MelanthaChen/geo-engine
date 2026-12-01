"""Persist per-origin website capture cooldowns.

Revision ID: 20261201_0031
Revises: 20261120_0030
"""
from alembic import op
import sqlalchemy as sa

revision = "20261201_0031"
down_revision = "20261120_0030"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("geo_collection_origin_state"):
        op.create_table(
            "geo_collection_origin_state",
            sa.Column("origin", sa.String(length=512), primary_key=True),
            sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade():
    raise RuntimeError("Rate-limit provenance is retained; destructive downgrade is unsupported")
