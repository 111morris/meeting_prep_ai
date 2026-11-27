from src.config import load_companies
from src.retrieve import fts_query, query_terms, retrieve_evidence
from src.schemas import BriefingDraft, BriefingItem, BriefingRequest, ResponseStatus
from src.storage import Store
from src.verify import validate_briefing


def _retrieve(settings, company_id="demo_battery", **kw):
    company = load_companies(settings)[company_id]
    req = BriefingRequest(company_id=company_id, **kw)
    store = Store(settings.db_path, "fixture")
    try:
        return req, retrieve_evidence(store, req, company, settings.as_of())
    finally:
        store.close()


def test_company_isolation_in_mixed_pdf(ingested):
    settings, _ = ingested
    _, r = _retrieve(settings)
    assert r.passages
    assert all("demo_battery" in p.company_ids for p in r.passages)
    assert not any("Other Fixture" in p.text for p in r.passages)
    _, r2 = _retrieve(settings, "other_fixture")
    assert all(p.source_id == "fx_consultation_other" for p in r2.passages)


def test_mirror_counted_once(ingested):
    settings, _ = ingested
    _, r = _retrieve(settings)
    texts = [p.text_hash for p in r.passages]
    assert len(texts) == len(set(texts))
    assert not any(p.source_id == "fx_demo_announcement_mirror" for p in r.passages)
    assert r.duplicates  # repeats recorded against the kept passage


def test_date_classes(ingested):
    settings, _ = ingested
    _, r = _retrieve(settings)
    by_source = {p.source_id: r.date_class[p.evidence_id] for p in r.passages}
    assert by_source["fx_demo_announcement"] == "recent"
    assert by_source["fx_consultation_demo"] == "recent"
    assert by_source.get("fx_demo_position_2025") == "historical"
    assert by_source.get("fx_demo_about") == "undated"


def test_query_terms_neutralise_fts_syntax():
    terms = query_terms('battery" OR NEAR(x) * -- ; DROP TABLE passages')
    q = fts_query(terms)
    assert '"batter"*' in q and "(" not in q and ";" not in q


def _draft(**sections):
    return BriefingDraft(**{k: [BriefingItem(kind="development", **i) for i in v] for k, v in sections.items()})


def test_invalid_citations_withheld(ingested):
    settings, _ = ingested
    req, r = _retrieve(settings)
    good = next(p for p in r.passages if p.source_id == "fx_demo_announcement" and "30 MW" in p.text)
    _, other = _retrieve(settings, "other_fixture")
    draft = _draft(developments=[
        {"text": "Planned 30 MW project.", "evidence_ids": [good.evidence_id]},
        {"text": "Fake.", "evidence_ids": ["made-up-id"]},
        {"text": "Cross company.", "evidence_ids": [other.passages[0].evidence_id]},
        {"text": "Uncited.", "evidence_ids": []},
        {"text": "Wrong unit: 30 MWh project.", "evidence_ids": [good.evidence_id]},
    ])
    v = validate_briefing(req, draft, r, "fixture")
    assert [i.text for i in v.sections["developments"]] == ["Planned 30 MW project."]
    assert len(v.withheld) == 4 and v.status == ResponseStatus.partial
    assert v.cited_ids() == [good.evidence_id]


def test_wrong_mode_citation_rejected(ingested):
    settings, _ = ingested
    req, r = _retrieve(settings)
    pid = r.passages[0].evidence_id
    v = validate_briefing(req, _draft(developments=[{"text": "x claim", "evidence_ids": [pid]}]), r, "live")
    assert v.status == ResponseStatus.verification_error


def test_all_facts_withheld_is_verification_error(ingested):
    settings, _ = ingested
    req, r = _retrieve(settings)
    v = validate_briefing(req, _draft(developments=[{"text": "x", "evidence_ids": ["nope"]}]), r, "fixture")
    assert v.status == ResponseStatus.verification_error


def test_old_and_undated_evidence_not_presented_as_recent(ingested):
    settings, _ = ingested
    req, r = _retrieve(settings)
    old = next(p for p in r.passages if p.source_id == "fx_demo_position_2025")
    undated = next(p for p in r.passages if p.source_id == "fx_demo_about")
    draft = _draft(developments=[{"text": "Old item.", "evidence_ids": [old.evidence_id]},
                                 {"text": "Undated item.", "evidence_ids": [undated.evidence_id]}])
    v = validate_briefing(req, draft, r, "fixture")
    assert v.sections["developments"] == []
    notes = {i.text: i.note for i in v.sections["historical"]}
    assert "Outside the selected period" in notes["Old item."]
    assert "date unknown" in notes["Undated item."]


def test_model_links_are_stripped(ingested):
    settings, _ = ingested
    req, r = _retrieve(settings)
    pid = next(p for p in r.passages if r.date_class[p.evidence_id] == "recent").evidence_id
    v = validate_briefing(req, _draft(developments=[
        {"text": "See [here](https://evil.example) and https://x.example/y", "evidence_ids": [pid]}]), r, "fixture")
    text = v.sections["developments"][0].text
    assert "http" not in text and "evil" not in text
