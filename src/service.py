"""Request orchestration. The UI calls only the public functions in this module."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .config import Settings, add_local_company, load_companies, load_registry, registry_path
from .generate import FixtureProvider, GenerationTask, OpenAIProvider, Provider, ProviderError
from .retrieve import Retrieval, find_mentions, retrieve_evidence
from .schemas import (BriefingItem, BriefingRequest, BriefingResponse, Company, Coverage,
                      ResponseStatus, SourceStatus)
from .storage import Store
from .verify import ORDER, validate_briefing

_PRIVATE_RE = re.compile(
    r"\b(private(ly)?|confidential(ly)?|internal(ly)?|secret(ly)?|off[- ]the[- ]record|behind closed doors|"
    r"personal (data|details|life)|e-?mail address(es)?|phone numbers?|home address|salar(y|ies))\b", re.I)


class UnknownCompany(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def list_companies(settings: Settings | None = None) -> list[Company]:
    settings = settings or Settings.from_env()
    return sorted(load_companies(settings).values(), key=lambda c: (c.user_added, c.display_name))


def add_company(display_name: str, aliases: list[str], settings: Settings | None = None) -> Company:
    """Register a company name locally. It has no sources until an operator approves some."""
    return add_local_company(settings or Settings.from_env(), display_name, aliases)


def source_status(settings: Settings | None = None) -> list[SourceStatus]:
    settings = settings or Settings.from_env()
    registry = load_registry(settings)
    if not settings.db_path.exists():
        stored = {}
    else:
        store = Store(settings.db_path, settings.mode)
        try:
            stored = store.source_statuses()
        finally:
            store.close()
    out = []
    for cfg in registry:
        s = stored.get(cfg.source_id) or SourceStatus(source_id=cfg.source_id, mode=settings.mode)
        out.append(s.model_copy(update={"enabled": cfg.enabled}))
    return out


def _provider_for(settings: Settings) -> Provider:
    if settings.mode == "fixture":
        return FixtureProvider()
    return OpenAIProvider(settings.llm_api_key, settings.llm_model, settings.llm_api_base)


def _coverage(settings: Settings, store: Store, company: Company, request: BriefingRequest,
              retrieval: Retrieval | None) -> Coverage:
    as_of = request.as_of
    rows = [r for r in load_registry(settings) if company.company_id in r.company_ids and r.enabled]
    statuses = store.source_statuses()
    usable = [r for r in rows if store.active_version(r.source_id) is not None]
    problems, last_success = [], None
    for r in rows:
        st = statuses.get(r.source_id)
        if st is None:
            problems.append(f"{r.source_id}: never refreshed")
            continue
        if st.last_success_at and (last_success is None or st.last_success_at > last_success):
            last_success = st.last_success_at
        if st.status not in ("ok", "unchanged"):
            kept = "last usable version kept" if store.active_version(r.source_id) else "no usable version"
            problems.append(f"{r.source_id}: last attempt {st.status} ({st.warning}); {kept}")
        elif settings.mode == "live" and st.last_success_at and \
                _now() - st.last_success_at > timedelta(hours=2 * r.refresh_hours):
            problems.append(f"{r.source_id}: stale, last successful refresh {st.last_success_at:%Y-%m-%d %H:%M} UTC")
    return Coverage(
        window_start=as_of - timedelta(days=request.lookback_days), window_end=as_of,
        sources_configured=len(rows), sources_usable=len(usable),
        passages_indexed=store.count_company_passages(company.company_id),
        passages_retrieved=len(retrieval.passages) if retrieval else 0,
        undated_retrieved=len(retrieval.ids("undated")) if retrieval else 0,
        last_success_at=last_success, stale_or_failed_sources=problems,
    )


def _gap(text: str) -> BriefingItem:
    return BriefingItem(kind="gap", text=text)


def prepare_briefing(request: BriefingRequest, settings: Settings | None = None,
                     provider: Provider | None = None) -> BriefingResponse:
    return _run(request, "briefing", settings, provider)


def answer_follow_up(request: BriefingRequest, settings: Settings | None = None,
                     provider: Provider | None = None) -> BriefingResponse:
    if not request.question:
        raise ValueError("A follow-up needs a question.")
    return _run(request, "follow_up", settings, provider)


def _run(request: BriefingRequest, kind: str, settings: Settings | None,
         provider: Provider | None) -> BriefingResponse:
    settings = settings or Settings.from_env()
    companies = load_companies(settings)
    company = companies.get(request.company_id)
    if company is None:
        raise UnknownCompany(f"Unknown company '{request.company_id}' for {settings.mode} mode.")
    request = request.model_copy(update={"as_of": settings.as_of()})
    store = Store(settings.db_path, settings.mode)
    try:
        return _run_inner(request, kind, settings, provider, company, companies, store)
    finally:
        store.close()


def _run_inner(request, kind, settings, provider, company, companies, store) -> BriefingResponse:
    resp = BriefingResponse(
        company_id=company.company_id, company_name=company.display_name, topic=request.topic,
        reader_focus=request.reader_focus, lookback_days=request.lookback_days,
        question=request.question if kind == "follow_up" else None, as_of=request.as_of,
        generated_at=_now(), mode=settings.mode, status=ResponseStatus.ok,
        coverage=_coverage(settings, store, company, request, None),
        sections={k: [] for k in ORDER},
    )
    gaps = resp.sections["information_gaps"]

    if kind == "follow_up":
        q = request.question or ""
        if _PRIVATE_RE.search(q):
            resp.status = ResponseStatus.no_evidence
            gaps.append(_gap("MeetingPrep only uses public, company-level sources. It cannot provide private, "
                             "confidential or personal information; ask the company directly in the meeting."))
            return resp
        others = [c.display_name for c in companies.values() if c.company_id != company.company_id
                  and any(re.search(rf"\b{re.escape(n.lower())}\b", q.lower()) for n in c.names())]
        if others:
            resp.status = ResponseStatus.no_evidence
            resp.warnings.append(f"Your question mentions {', '.join(others)}. Answers are limited to "
                                 f"{company.display_name}; switch company explicitly to ask about another one.")
            return resp

    if resp.coverage.passages_indexed == 0:
        resp.status = ResponseStatus.no_corpus
        resp.mentions = find_mentions(store, company)
        gaps.append(_gap(
            f"No usable {settings.mode} sources are loaded for {company.display_name}. An operator must add an "
            f"approved row to {registry_path(settings).name} with company_ids={company.company_id} and run "
            f"`python -m src.ingest --mode {settings.mode}`."))
        if resp.mentions:
            gaps.append(_gap("Passages below mention this company's name in other companies' sources. They are "
                             "shown for orientation only and are not attributed to this company."))
        return resp

    retrieval = retrieve_evidence(store, request, company, request.as_of,
                                  query_text=request.question if kind == "follow_up" else None)
    resp.coverage = _coverage(settings, store, company, request, retrieval)
    period = f"{resp.coverage.window_start} to {resp.coverage.window_end}"
    if not retrieval.passages:
        resp.status = ResponseStatus.no_evidence
        what = f"question '{request.question}'" if kind == "follow_up" else f"topic '{request.topic}'"
        gaps.append(_gap(f"No passages relevant to the {what} were found for {company.display_name} in "
                         f"{resp.coverage.passages_indexed} indexed passages from {resp.coverage.sources_usable} "
                         f"source(s). Try a narrower topic or different wording. This does not mean the "
                         f"company has no public position."))
        return resp

    provider = provider or _provider_for(settings)
    if settings.mode == "live" and isinstance(provider, FixtureProvider):
        raise RuntimeError("Fixture provider must never answer in live mode.")
    task = GenerationTask(kind=kind, request=request, company=company, passages=retrieval.passages,
                          date_class=retrieval.date_class, as_of=request.as_of)
    try:
        draft = provider.generate(task)
    except ProviderError as exc:
        resp.status = ResponseStatus.provider_error
        resp.warnings.append(f"Model provider unavailable ({exc}). No generated answer is shown; this is not "
                             f"the same as 'no evidence'.")
        resp.evidence_only = True
        resp.evidence = {p.evidence_id: p for p in retrieval.passages}
        return resp

    verified = validate_briefing(request, draft, retrieval, settings.mode)
    resp.status = verified.status
    resp.withheld = verified.withheld
    resp.warnings += verified.warnings
    resp.sections.update(verified.sections)
    gaps = resp.sections["information_gaps"]

    if verified.status == ResponseStatus.verification_error:
        for k in ORDER:
            if k != "information_gaps":
                resp.sections[k] = []
        resp.warnings.append("All generated factual statements failed citation checks and were withheld. "
                             "The retrieved evidence is listed without a generated summary.")
        resp.evidence_only = True
        resp.evidence = {p.evidence_id: p for p in retrieval.passages}
        return resp

    if kind == "briefing":
        if not resp.sections["developments"]:
            gaps.append(_gap(f"No development dated within {period} was found in the configured sources."))
        if not resp.sections["public_positions"]:
            gaps.append(_gap(f"No public position on '{request.topic}' dated within {period} was found in the "
                             f"sources searched. This does not mean the company has no position."))
    if resp.coverage.undated_retrieved:
        gaps.append(_gap(f"{resp.coverage.undated_retrieved} retrieved passage(s) have no known publication "
                         f"date; they are not treated as recent."))
    for p in resp.coverage.stale_or_failed_sources:
        gaps.append(_gap(f"Source issue: {p}"))
    # Evidence is resolved from the store, never from model output.
    resp.evidence = store.get_passages(verified.cited_ids())
    return resp
