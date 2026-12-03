"""Persist answer contexts, candidate citation labels and append-only reviews.

Revision ID: 20261203_0033
Revises: 20261202_0032
GEO-only tables; no Outreach schema dependencies.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_0033"
down_revision = "20261202_0032"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()

    def create_or_validate_table(name, *elements):
        inspector = sa.inspect(bind)
        if not inspector.has_table(name):
            op.create_table(name, *elements)
            return
        expected = {item.name for item in elements if isinstance(item, sa.Column)}
        actual = {item["name"] for item in inspector.get_columns(name)}
        if not expected <= actual:
            raise RuntimeError(f"Existing {name} table is missing expected columns: {sorted(expected - actual)}")

    def create_index_if_missing(name, table, columns):
        indexes = {item["name"] for item in sa.inspect(bind).get_indexes(table)}
        if name not in indexes:
            op.create_index(name, table, columns)

    def create_unique_if_missing(name, table, columns):
        constraints = {item["name"] for item in sa.inspect(bind).get_unique_constraints(table)}
        if name not in constraints:
            op.create_unique_constraint(name, table, columns)

    def create_trigger_if_missing(name, table, function):
        found = bind.execute(sa.text(
            "SELECT 1 FROM pg_trigger WHERE tgname = :name AND tgrelid = to_regclass(:table) AND NOT tgisinternal"
        ), {"name": name, "table": table}).first()
        if not found:
            op.execute(f"CREATE TRIGGER {name} BEFORE UPDATE OR DELETE ON {table} "
                       f"FOR EACH ROW EXECUTE FUNCTION {function}()")

    create_or_validate_table(
        "geo_collection_answers",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("geo_collection_jobs.id"), nullable=False),
        sa.Column("question_id", sa.Integer(), sa.ForeignKey("geo_collection_questions.id"), nullable=False),
        sa.Column("engine", sa.String(80), nullable=False),
        sa.Column("model_version", sa.String(160), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("answer_text", sa.Text()),
        sa.Column("citations", sa.JSON(), nullable=False),
        sa.Column("source_context", sa.JSON(), nullable=False),
        sa.Column("prompt_version", sa.String(80), nullable=False),
        sa.Column("configuration", sa.JSON(), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True)),
        sa.Column("prompt_sha256", sa.String(64), nullable=False),
        sa.Column("answer_sha256", sa.String(64)),
        sa.Column("source_context_sha256", sa.String(64), nullable=False),
        sa.Column("provenance_sha256", sa.String(64)),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    create_index_if_missing("ix_geo_collection_answers_job_id", "geo_collection_answers", ["job_id"])
    create_index_if_missing("ix_geo_collection_answers_question_id", "geo_collection_answers", ["question_id"])
    create_index_if_missing("ix_geo_collection_answers_status", "geo_collection_answers", ["status"])
    create_unique_if_missing("uq_geo_answer_attempt", "geo_collection_answers",
        ["question_id", "engine", "model_version", "attempt_number"])
    create_or_validate_table(
        "geo_collection_candidate_labels",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("geo_collection_jobs.id"), nullable=False),
        sa.Column("answer_id", sa.String(36), sa.ForeignKey("geo_collection_answers.id"), nullable=False),
        sa.Column("result_id", sa.Integer(), sa.ForeignKey("geo_collection_results.id"), nullable=False),
        sa.Column("automatic_label", sa.String(24), nullable=False),
        sa.Column("attribution_status", sa.String(32), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("provenance_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("answer_id", "result_id", name="uq_geo_candidate_label"),
    )
    for name, column in (("job_id", "job_id"), ("answer_id", "answer_id"), ("result_id", "result_id")):
        create_index_if_missing(f"ix_geo_collection_candidate_labels_{name}", "geo_collection_candidate_labels", [column])
    create_unique_if_missing("uq_geo_candidate_label", "geo_collection_candidate_labels", ["answer_id", "result_id"])
    create_or_validate_table(
        "geo_collection_citations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("answer_id", sa.String(36), sa.ForeignKey("geo_collection_answers.id"), nullable=False),
        sa.Column("citation_index", sa.Integer(), nullable=False),
        sa.Column("reference_text", sa.Text(), nullable=False),
        sa.Column("reference_type", sa.String(24), nullable=False),
        sa.Column("matched_result_id", sa.Integer(), sa.ForeignKey("geo_collection_results.id")),
        sa.Column("match_status", sa.String(24), nullable=False),
        sa.Column("answer_span", sa.Text()),
        sa.Column("provenance_sha256", sa.String(64), nullable=False),
        sa.UniqueConstraint("answer_id", "citation_index", name="uq_geo_answer_citation"),
    )
    create_index_if_missing("ix_geo_collection_citations_answer_id", "geo_collection_citations", ["answer_id"])
    create_unique_if_missing("uq_geo_answer_citation", "geo_collection_citations", ["answer_id", "citation_index"])
    create_or_validate_table(
        "geo_collection_review_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("candidate_label_id", sa.String(36), sa.ForeignKey("geo_collection_candidate_labels.id"), nullable=False),
        sa.Column("reviewer_id", sa.String(200), nullable=False),
        sa.Column("label", sa.String(24), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("provenance_sha256", sa.String(64), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
    )
    create_index_if_missing("ix_geo_collection_review_events_candidate_label_id", "geo_collection_review_events", ["candidate_label_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""CREATE OR REPLACE FUNCTION geo_collection_research_immutable() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION 'GEO research answer, label and review evidence is immutable'; END;
        $$ LANGUAGE plpgsql""")
        for table in ("geo_collection_candidate_labels", "geo_collection_citations", "geo_collection_review_events"):
            create_trigger_if_missing("preserve_research_evidence", table, "geo_collection_research_immutable")
        op.execute("""CREATE OR REPLACE FUNCTION geo_collection_answer_evidence_immutable() RETURNS trigger AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'GEO answer evidence is immutable'; END IF;
          IF OLD.status = 'requesting' AND OLD.answer_text IS NULL AND NEW.status = 'complete'
             AND NEW.answer_text IS NOT NULL AND NEW.answer_sha256 IS NOT NULL THEN RETURN NEW; END IF;
          IF NEW.job_id IS DISTINCT FROM OLD.job_id OR NEW.question_id IS DISTINCT FROM OLD.question_id
             OR NEW.engine IS DISTINCT FROM OLD.engine OR NEW.model_version IS DISTINCT FROM OLD.model_version
             OR NEW.answer_text IS DISTINCT FROM OLD.answer_text OR NEW.citations::text IS DISTINCT FROM OLD.citations::text
             OR NEW.source_context::text IS DISTINCT FROM OLD.source_context::text
             OR NEW.prompt_version IS DISTINCT FROM OLD.prompt_version OR NEW.configuration::text IS DISTINCT FROM OLD.configuration::text
             OR NEW.generated_at IS DISTINCT FROM OLD.generated_at OR NEW.prompt_sha256 IS DISTINCT FROM OLD.prompt_sha256
             OR NEW.answer_sha256 IS DISTINCT FROM OLD.answer_sha256 OR NEW.source_context_sha256 IS DISTINCT FROM OLD.source_context_sha256
             OR NEW.provenance_sha256 IS DISTINCT FROM OLD.provenance_sha256 THEN
            RAISE EXCEPTION 'GEO answer evidence is immutable';
          END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql""")
        create_trigger_if_missing("preserve_answer_artifact", "geo_collection_answers",
            "geo_collection_answer_evidence_immutable")


def downgrade():
    raise RuntimeError("Citation and review evidence is immutable; destructive downgrade is unsupported")
