from app.api.v1.integration_routes import _enrich_result_sources


class Query:
    def __init__(self, rows): self.rows=rows
    def filter(self, *args): return self
    def order_by(self, *args): return self
    def first(self): return self.rows[0] if self.rows else None
    def all(self): return self.rows


class DB:
    def __init__(self, rows): self.rows=rows
    def query(self, model): return Query(self.rows.get(model, []))


def test_legacy_numeric_id_is_quarantined_without_enriching_unrelated_sources():
    result={"record_id":"r","experiment_summary":{"experiment_id":8},
        "baseline":{"results":[{"strategy":"original","response":"Finding [1]."}]},
        "recommendations":[{"proposed_revision":"x"*1000,"original_quote":"q"*1000}],
        "observed_pages":[{"exact_quotes":["1 of 7 pages has no description"]}]}
    enriched=_enrich_result_sources(result,DB({}))
    assert enriched["provenance_validation"]["status"] == "QUARANTINED"
    assert "research_sources" not in enriched
    assert "metric_provenance" in enriched
    assert enriched["recommendations"][0]["proposed_revision"] is None
    assert enriched["recommendations"][0]["original_quote"] is None
    assert enriched["recommendations"][0]["supporting_evidence_ids"]==[]
    assert enriched["recommendations"][0]["candidate_revision"]=="x"*1000
    assert result["recommendations"][0]["original_quote"]=="q"*1000
    assert enriched['observed_pages'][0]['exact_quotes']==[]
    assert enriched['observed_pages'][0]['unverified_legacy_quotes']==result['observed_pages'][0]['exact_quotes']


def test_missing_provenance_does_not_resolve_by_numeric_id():
    result={"record_id":"r","experiment_summary":{"experiment_id":8},"baseline":{"results":[]}}
    enriched=_enrich_result_sources(result,DB({}))
    assert enriched["provenance_validation"]["status"] == "QUARANTINED"
    assert any("database-local" in reason for reason in enriched["provenance_validation"]["reasons"])
