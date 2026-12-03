"""Add experiment identity without depending on Outreach revisions.

Revision ID: 20261202_0032
Revises: 20261201_0031
Only the existing GEO Engine experiments table is altered. GEO collection
remains in its own geo_collection_* tables; no Outreach objects are referenced.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261202_0032"
down_revision = "20261201_0031"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    existing = {item["name"] for item in sa.inspect(bind).get_columns("experiments")}
    for name, column in (
        ("experiment_uid", sa.String(36)),
        ("deployment_environment", sa.String(80)),
        ("database_identity", sa.String(160)),
        ("query_set_sha256", sa.String(64)),
        ("evaluator_version", sa.String(80)),
        ("provenance_captured_at", sa.DateTime(timezone=True)),
    ):
        if name not in existing:
            op.add_column("experiments", sa.Column(name, column, nullable=True))
    index = "uq_experiments_experiment_uid"
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("experiments")}
    if index not in indexes:
        op.create_index(index, "experiments", ["experiment_uid"], unique=True)


def downgrade():
    raise RuntimeError("Experiment provenance is immutable; retain the additive columns")
