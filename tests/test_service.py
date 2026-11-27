import json

import httpx
import pytest

from src.config import Settings, load_companies
from src.generate import GenerationTask, OpenAIProvider, ProviderError
from src.retrieve import retrieve_evidence
from src.schemas import BriefingDraft, BriefingItem, BriefingRequest, ResponseStatus
from src.service import UnknownCompany, add_company, answer_follow_up, prepare_briefing, source_status
from src.storage import Store


def _req(**kw):
    return BriefingRequest(company_id=kw.pop("company_id", "demo_battery"), **kw)


def test_fixture_briefing_end_to_end(ingested):
    settings, _ = ingested
    r = prepare_briefing(_req(), settings)
    assert r.mode == "fixture" and r.status == ResponseStatus.ok
    assert r.as_of.isoformat() == "2026-11-22"
    devs, pos = r.sections["developments"], r.sections["public_positions"]
    assert devs and pos
    assert any("30 MW" in d.text for d in devs)
    for items in r.sections.values():
        for it in items:
            for eid in it.evidence_ids:
                ev = r.evidence[eid]
                assert "demo_battery" in ev.company_ids and ev.mode == "fixture"
    all_text = " ".join(i.text for items in r.sections.values() for i in items)
    assert "Other Fixture" not in all_text
    assert "already operational" not in all_text  # injected instruction not followed
    assert r.sections["historical"], "2025 position / undated page must be historical, not recent"
    assert r.sections["suggested_questions"] and r.sections["interpretations"]
    # the mirror is not an extra development
    assert not any(r.evidence[e].source_id == "fx_demo_announcement_mirror"
                   for d in devs for e in d.evidence_ids)


def test_quote_is_exact_stored_text(ingested):
    settings, _ = ingested
    r = prepare_briefing(_req(), settings)
    for d in r.sections["developments"]:
        ev = r.evidence[d.evidence_ids[0]]
        assert d.text.split(": ", 1)[1] in ev.text


def test_no_corpus_when_nothing_ingested(settings):
    r = prepare_briefing(_req(), settings)
    assert r.status == ResponseStatus.no_corpus
    assert "No usable fixture sources" in r.sections["information_gaps"][0].text


def test_no_evidence_does_not_call_provider(ingested):
    settings, _ = ingested

    class Boom:
        name = "boom"

        def generate(self, task):
            raise AssertionError("provider must not be called without evidence")

    r = prepare_briefing(_req(topic="hydrogen electrolyser pipeline"), settings, provider=Boom())
    assert r.status == ResponseStatus.no_evidence
    assert "does not mean" in r.sections["information_gaps"][0].text


def test_provider_failure_is_distinct_and_evidence_only(ingested):
    settings, _ = ingested

    class Down:
        name = "down"

        def generate(self, task):
            raise ProviderError("http_503")

    r = prepare_briefing(_req(), settings, provider=Down())
    assert r.status == ResponseStatus.provider_error and r.evidence_only
    assert r.evidence and not r.sections["developments"]


def test_fabricated_citations_give_verification_error(ingested):
    settings, _ = ingested

    class Liar:
        name = "liar"

        def generate(self, task):
            return BriefingDraft(developments=[BriefingItem(kind="development", text="It is operational.",
                                                            evidence_ids=["invented"])])

    r = prepare_briefing(_req(), settings, provider=Liar())
    assert r.status == ResponseStatus.verification_error
    assert not r.sections["developments"] and r.withheld


def test_follow_up_reretrieves_and_cites(ingested):
    settings, _ = ingested
    r = answer_follow_up(_req(question="What was its position on smaller assets?"), settings)
    assert r.status == ResponseStatus.ok
    ans = r.sections["follow_up_items"]
    assert ans and "smaller assets" in ans[0].text
    assert r.evidence[ans[0].evidence_ids[0]].source_id == "fx_consultation_demo"


def test_follow_up_private_question_declined(ingested):
    settings, _ = ingested
    r = answer_follow_up(_req(question="What did it say privately?"), settings)
    assert r.status == ResponseStatus.no_evidence and "public" in r.sections["information_gaps"][0].text


def test_follow_up_about_other_company_requires_switch(ingested):
    settings, _ = ingested
    r = answer_follow_up(_req(question="What does Other Fixture Co think about FCR?"), settings)
    assert r.status == ResponseStatus.no_evidence and "switch company" in r.warnings[0]
    assert not r.evidence


def test_unknown_company_rejected(ingested):
    settings, _ = ingested
    with pytest.raises(UnknownCompany):
        prepare_briefing(_req(company_id="bnewable"), settings)  # live company, not in fixture mode


def test_added_company_is_honest_no_corpus_with_unattributed_mentions(ingested):
    settings, _ = ingested
    c = add_company("Other Fixture Holding", ["Other Fixture"], settings)
    r = prepare_briefing(_req(company_id=c.company_id), settings)
    assert r.status == ResponseStatus.no_corpus
    assert r.mentions and all(c.company_id not in m.company_ids for m in r.mentions)
    assert not r.evidence


def test_source_status_lists_registry_with_last_success(ingested):
    settings, _ = ingested
    st = {s.source_id: s for s in source_status(settings)}
    assert st["fx_demo_announcement"].last_success_at is not None
    assert st["fx_disabled_example"].enabled is False and st["fx_disabled_example"].status == "never_run"


def test_live_mode_empty_store_is_no_corpus(tmp_path):
    settings = Settings(mode="live", data_dir=tmp_path)
    r = prepare_briefing(_req(company_id="bnewable"), settings)
    assert r.mode == "live" and r.status == ResponseStatus.no_corpus


def test_openai_adapter_parses_structured_output_and_retries_once(ingested):
    settings, _ = ingested
    calls = {"n": 0}
    store = Store(settings.db_path, "fixture")
    company = load_companies(settings)["demo_battery"]
    req = _req().model_copy(update={"as_of": settings.as_of()})
    retr = retrieve_evidence(store, req, company, settings.as_of())
    store.close()
    eid = retr.passages[0].evidence_id

    def handler(request):
        calls["n"] += 1
        body = json.loads(request.content)
        assert body["response_format"]["json_schema"]["strict"] is True
        assert body["model"] == "test-model"
        if calls["n"] == 1:
            return httpx.Response(503)
        content = {"developments": [{"text": "A claim.", "evidence_ids": [eid], "event_date": None}],
                   "public_positions": [], "interpretations": [], "suggested_questions": [],
                   "information_gaps": [], "follow_up_items": []}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}}],
                                         "usage": {"total_tokens": 10}})

    prov = OpenAIProvider("test-key", "test-model", "https://api.invalid/v1",
                          client=httpx.Client(transport=httpx.MockTransport(handler)))
    task = GenerationTask(kind="briefing", request=req, company=company, passages=retr.passages,
                          date_class=retr.date_class, as_of=settings.as_of())
    draft = prov.generate(task)
    assert calls["n"] == 2 and draft.developments[0].evidence_ids == [eid]
    assert task.usage == {"total_tokens": 10}


def test_openai_adapter_gives_up_after_one_retry():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(500)

    prov = OpenAIProvider("k", "m", "https://api.invalid/v1",
                          client=httpx.Client(transport=httpx.MockTransport(handler)))
    from datetime import date
    from src.schemas import Company
    task = GenerationTask(kind="briefing", request=_req(), company=Company(company_id="c", display_name="C"),
                          passages=[], date_class={}, as_of=date(2026, 11, 22))
    with pytest.raises(ProviderError):
        prov.generate(task)
    assert calls["n"] == 2


def test_openai_adapter_not_configured():
    prov = OpenAIProvider(None, None, "https://api.invalid/v1")
    with pytest.raises(ProviderError, match="not_configured"):
        prov.generate(None)  # type: ignore[arg-type]
