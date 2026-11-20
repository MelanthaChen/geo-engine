"""Observational GEO collections, separate from immutable teacher experiments.

Revision ID: 20261120_0030
Revises: 20260927_0028
"""
from alembic import op
import sqlalchemy as sa
revision = "20261120_0030"
down_revision = "20260927_0028"
branch_labels = None
depends_on = None


def upgrade():
    # Historical revision 0001 imports current metadata and may create these
    # tables during clean replay. Inspect rather than editing that revision.
    def create_table(name, *elements):
        inspector = sa.inspect(op.get_bind())
        if not inspector.has_table(name):
            return op.create_table(name, *elements)
        actual = {column["name"] for column in inspector.get_columns(name)}
        expected = {column.name for column in elements if isinstance(column, sa.Column)}
        if not expected <= actual:
            raise RuntimeError(f"Existing {name} has an incompatible partial schema")

    def create_index(name, table, columns, unique=False):
        existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
        if name not in existing:
            op.create_index(name, table, columns, unique=unique)

    create_table('geo_collection_jobs',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('fingerprint', sa.String(length=64), nullable=False),
    sa.Column('config', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('calls_used', sa.Integer(), nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('fingerprint')
    )
    create_index(op.f('ix_geo_collection_jobs_status'), 'geo_collection_jobs', ['status'], unique=False)
    create_table('geo_collection_questions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('job_id', sa.String(length=36), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('fingerprint', sa.String(length=64), nullable=False),
    sa.Column('generation', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('dispatched_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('collected_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['job_id'], ['geo_collection_jobs.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('job_id', 'fingerprint', name='uq_geo_question')
    )
    create_index(op.f('ix_geo_collection_questions_job_id'), 'geo_collection_questions', ['job_id'], unique=False)
    create_index(op.f('ix_geo_collection_questions_status'), 'geo_collection_questions', ['status'], unique=False)
    create_table('geo_collection_snapshots',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('job_id', sa.String(length=36), nullable=False),
    sa.Column('url_hash', sa.String(length=64), nullable=False),
    sa.Column('url', sa.Text(), nullable=False),
    sa.Column('evidence', sa.JSON(), nullable=False),
    sa.Column('content_hash', sa.String(length=64), nullable=False),
    sa.ForeignKeyConstraint(['job_id'], ['geo_collection_jobs.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('job_id', 'url_hash', name='uq_geo_snapshot_url')
    )
    create_index(op.f('ix_geo_collection_snapshots_content_hash'), 'geo_collection_snapshots', ['content_hash'], unique=False)
    create_index(op.f('ix_geo_collection_snapshots_job_id'), 'geo_collection_snapshots', ['job_id'], unique=False)
    create_table('geo_collection_versions',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('job_id', sa.String(length=36), nullable=False),
    sa.Column('fingerprint', sa.String(length=64), nullable=False),
    sa.Column('max_record_id', sa.Integer(), nullable=False),
    sa.Column('manifest', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['job_id'], ['geo_collection_jobs.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('fingerprint')
    )
    create_index(op.f('ix_geo_collection_versions_job_id'), 'geo_collection_versions', ['job_id'], unique=False)
    create_table('geo_collection_results',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('job_id', sa.String(length=36), nullable=False),
    sa.Column('question_id', sa.Integer(), nullable=False),
    sa.Column('rank', sa.Integer(), nullable=False),
    sa.Column('url', sa.Text(), nullable=False),
    sa.Column('url_hash', sa.String(length=64), nullable=False),
    sa.Column('evidence', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['job_id'], ['geo_collection_jobs.id'], ),
    sa.ForeignKeyConstraint(['question_id'], ['geo_collection_questions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('question_id', 'rank', name='uq_geo_result_rank')
    )
    create_index(op.f('ix_geo_collection_results_job_id'), 'geo_collection_results', ['job_id'], unique=False)
    create_index(op.f('ix_geo_collection_results_question_id'), 'geo_collection_results', ['question_id'], unique=False)
    create_index(op.f('ix_geo_collection_results_url_hash'), 'geo_collection_results', ['url_hash'], unique=False)
    create_table('geo_collection_records',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('job_id', sa.String(length=36), nullable=False),
    sa.Column('result_id', sa.Integer(), nullable=False),
    sa.Column('snapshot_id', sa.String(length=36), nullable=False),
    sa.Column('analysis', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['job_id'], ['geo_collection_jobs.id'], ),
    sa.ForeignKeyConstraint(['result_id'], ['geo_collection_results.id'], ),
    sa.ForeignKeyConstraint(['snapshot_id'], ['geo_collection_snapshots.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('result_id')
    )
    create_index(op.f('ix_geo_collection_records_job_id'), 'geo_collection_records', ['job_id'], unique=False)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""CREATE FUNCTION geo_collection_preserve_evidence() RETURNS trigger AS $$
        BEGIN
          RAISE EXCEPTION 'GEO collection evidence is immutable';
        END; $$ LANGUAGE plpgsql""")
        for table in ("geo_collection_results", "geo_collection_snapshots", "geo_collection_records", "geo_collection_versions"):
            op.execute(f"CREATE TRIGGER preserve_evidence BEFORE UPDATE OR DELETE ON {table} "
                       "FOR EACH ROW EXECUTE FUNCTION geo_collection_preserve_evidence()")
        op.execute("""CREATE FUNCTION geo_collection_preserve_identity() RETURNS trigger AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'GEO collection identity is immutable';
          END IF;
          IF TG_TABLE_NAME = 'geo_collection_jobs' THEN
            IF NEW.config::text IS DISTINCT FROM OLD.config::text OR NEW.fingerprint IS DISTINCT FROM OLD.fingerprint
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
              RAISE EXCEPTION 'GEO collection configuration is immutable';
            END IF;
          ELSE
            IF NEW.text IS DISTINCT FROM OLD.text OR NEW.generation::text IS DISTINCT FROM OLD.generation::text
               OR NEW.job_id IS DISTINCT FROM OLD.job_id OR NEW.fingerprint IS DISTINCT FROM OLD.fingerprint THEN
              RAISE EXCEPTION 'GEO question identity is immutable';
            END IF;
          END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql""")
        for table in ("geo_collection_jobs", "geo_collection_questions"):
            op.execute(f"CREATE TRIGGER preserve_identity BEFORE UPDATE OR DELETE ON {table} "
                       "FOR EACH ROW EXECUTE FUNCTION geo_collection_preserve_identity()")

def downgrade():
    raise RuntimeError("Collection evidence is retained; destructive downgrade is not supported")
