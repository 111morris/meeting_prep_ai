"""MeetingPrep Streamlit UI (deliberately minimal; calls only src.service)."""
from __future__ import annotations

import re

import streamlit as st

from src.config import Settings, load_dotenv
from src.schemas import BriefingRequest, BriefingResponse, ResponseStatus
from src.service import UnknownCompany, add_company, answer_follow_up, list_companies, prepare_briefing, source_status

load_dotenv()
settings = Settings.from_env()

SECTION_TITLES = {
    "context": "Company context",
    "developments": "Recent developments",
    "public_positions": "Public positions (attributed)",
    "historical": "Historical, undated or uncertain-date evidence",
    "interpretations": "Assistant interpretation (not a company statement)",
    "suggested_questions": "Suggested questions (generated)",
    "follow_up_items": "Answer",
    "information_gaps": "Information gaps and coverage",
}
STATUS_TEXT = {
    ResponseStatus.ok: "Briefing verified against stored evidence.",
    ResponseStatus.partial: "Partial: some generated statements failed citation checks and were withheld.",
    ResponseStatus.no_corpus: "No usable sources are loaded for this company.",
    ResponseStatus.no_evidence: "Sources are loaded, but no relevant evidence was found.",
    ResponseStatus.provider_error: "Model provider unavailable. Evidence is listed without a generated answer.",
    ResponseStatus.verification_error: "Generated statements failed verification and were withheld.",
}


def esc(text: str) -> str:
    """Escape untrusted text for Markdown (no links, images, HTML or formatting)."""
    return re.sub(r"([\\`*_{}\[\]()<>#+\-.!|~$])", r"\\\1", text)


st.set_page_config(page_title="MeetingPrep", layout="centered")
if settings.mode == "fixture":
    st.warning("SYNTHETIC FIXTURE MODE: fictional companies and documents. Nothing here is live public data.")
else:
    st.success("LIVE PUBLIC SOURCES: approved public HTML/PDF only. Market: Belgium.")
st.title("MeetingPrep")
st.caption("Company-level public evidence for meeting preparation. Do not enter names, private notes "
           "or confidential meeting details.")

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.subheader("Source status")
    try:
        statuses = source_status(settings)
    except Exception as exc:  # config problems are shown, not hidden
        st.error(f"Could not read source registry: {exc}")
        statuses = []
    for s in statuses:
        last_ok = s.last_success_at.strftime("%Y-%m-%d %H:%M UTC") if s.last_success_at else "never"
        last_try = s.last_attempt_at.strftime("%Y-%m-%d %H:%M UTC") if s.last_attempt_at else "never"
        state = "disabled" if not s.enabled else s.status
        st.markdown(f"**{esc(s.source_id)}**: {esc(state)}  \nlast success: {esc(last_ok)}  \n"
                    f"last attempt: {esc(last_try)}" + (f"  \nwarning: {esc(s.warning)}" if s.warning else ""))
    st.caption(f"Refresh: `python -m src.ingest --mode {settings.mode}`. No automatic schedule is configured "
               "by this app.")

    st.subheader("Add a company")
    with st.form("add_company_form"):
        new_name = st.text_input("Company name")
        new_aliases = st.text_input("Aliases (comma-separated, optional)")
        if st.form_submit_button("Add"):
            try:
                c = add_company(new_name, new_aliases.split(","), settings)
                st.success(f"Added {c.display_name}. It has no approved sources yet; briefings will say so "
                           "until an operator adds a registry row and runs refresh.")
            except ValueError as exc:
                st.error(str(exc))

# ------------------------------------------------------------------ form
companies = list_companies(settings)
if not companies:
    st.error("No companies configured for this mode.")
    st.stop()
labels = {c.company_id: c.display_name + (" (added, unreviewed)" if c.user_added else "") for c in companies}
with st.form("brief_form"):
    company_id = st.selectbox("Company", list(labels), format_func=labels.get)
    topic = st.text_input("Meeting topic", "Battery participation in balancing services", max_chars=200)
    focus = st.text_input("Reader focus", "Market rules and participation", max_chars=200)
    lookback = st.selectbox("Lookback", [90, 180, 365], index=1, format_func=lambda d: f"{d} days")
    submitted = st.form_submit_button("Prepare briefing")

if st.session_state.get("company_id") != company_id:
    st.session_state.pop("brief", None)
    st.session_state["followups"] = []
    st.session_state["company_id"] = company_id


def render(resp: BriefingResponse) -> None:
    label = "SYNTHETIC FIXTURE" if resp.mode == "fixture" else "LIVE"
    st.markdown(f"**{esc(resp.company_name)}** · {esc(resp.topic)} · {resp.coverage.window_start} to "
                f"{resp.coverage.window_end} · mode: {label}")
    st.caption(f"Prepared {resp.generated_at:%Y-%m-%d %H:%M UTC} · sources usable "
               f"{resp.coverage.sources_usable}/{resp.coverage.sources_configured} · passages retrieved "
               f"{resp.coverage.passages_retrieved} · last successful refresh "
               f"{resp.coverage.last_success_at:%Y-%m-%d %H:%M UTC}" if resp.coverage.last_success_at else
               f"Prepared {resp.generated_at:%Y-%m-%d %H:%M UTC} · no successful refresh yet")
    msg = STATUS_TEXT[resp.status]
    (st.info if resp.status in (ResponseStatus.ok,) else st.warning)(f"Status: {resp.status.value}. {msg}")
    for w in resp.warnings:
        st.warning(w)
    for key, title in SECTION_TITLES.items():
        items = resp.sections.get(key) or []
        if not items:
            continue
        st.subheader(title)
        for i, item in enumerate(items):
            st.markdown(f"- {esc(item.text)}")
            if item.note:
                st.caption(item.note)
            if item.evidence_ids:
                with st.expander(f"View evidence ({len(item.evidence_ids)})"):
                    for eid in item.evidence_ids:
                        show_evidence(resp, eid)
    if resp.evidence_only and resp.evidence:
        st.subheader("Retrieved evidence (not summarised)")
        for eid in resp.evidence:
            show_evidence(resp, eid)
    if resp.mentions:
        st.subheader("Mentions in other sources (NOT attributed to this company)")
        for p in resp.mentions:
            st.markdown(f"> {esc(p.text[:400])}")
            st.caption(f"{p.publisher} · {p.title} · {p.source_url}")
    if resp.withheld:
        with st.expander(f"Withheld statements ({len(resp.withheld)})"):
            for w in resp.withheld:
                st.caption(w)


def show_evidence(resp: BriefingResponse, eid: str) -> None:
    p = resp.evidence.get(eid)
    if p is None:
        st.error(f"Evidence {eid} could not be resolved.")
        return
    st.markdown(f"> {esc(p.text)}")
    date = p.published_date or "Unknown"
    loc = f"page {p.page}" if p.page else (f"section '{p.section}'" if p.section else "")
    st.caption(" · ".join(x for x in [
        p.publisher, p.title, f"published {date} ({p.date_source})", p.source_type, loc,
        f"language {p.language}", f"retrieved {p.retrieved_at:%Y-%m-%d %H:%M UTC}",
        f"speaker {p.attributed_org}" if p.attributed_org else "", f"id {p.evidence_id}"] if x))
    if p.source_url.startswith("https://"):
        st.markdown(f"[Open original source]({p.source_url})")
    else:
        st.caption(f"Internal fixture reference: {p.source_url} (not a public link)")


if submitted:
    try:
        req = BriefingRequest(company_id=company_id, topic=topic, reader_focus=focus, lookback_days=lookback)
    except ValueError as exc:
        st.error(f"Please check the inputs: {exc}")
    else:
        with st.spinner("Retrieving evidence and preparing briefing..."):
            try:
                st.session_state["brief"] = prepare_briefing(req, settings)
                st.session_state["followups"] = []
            except UnknownCompany as exc:
                st.error(str(exc))

if "brief" in st.session_state:
    render(st.session_state["brief"])
    st.divider()
    st.subheader("Ask a follow-up about the selected company")
    with st.form("followup_form", clear_on_submit=True):
        q = st.text_input("Question", max_chars=500)
        ask = st.form_submit_button("Ask")
    if ask and q.strip():
        b = st.session_state["brief"]
        req = BriefingRequest(company_id=b.company_id, topic=b.topic, reader_focus=b.reader_focus,
                              lookback_days=b.lookback_days, question=q)
        with st.spinner("Searching evidence..."):
            st.session_state["followups"].append(answer_follow_up(req, settings))
    for fu in reversed(st.session_state.get("followups", [])):
        st.markdown(f"**Q: {esc(fu.question or '')}**")
        render(fu)
