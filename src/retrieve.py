"""Company-scoped lexical retrieval with date classification and exact-repeat removal."""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from .schemas import BriefingRequest, Company, EvidencePassage
from .storage import Store

MAX_PASSAGES = 8
MAX_PER_DOCUMENT = 3

STOPWORDS = set("""
a an and are as at be by can could did do does for from has have how i in is it its of on or our
should that the their them they this to was what when where which who why will with would about
company companies say said tell me any there were been than into more most also we you your
""".split())

# Small reviewed glossary: topic word -> extra search terms (EN/NL/FR/DE where known).
GLOSSARY: dict[str, list[str]] = {
    "battery": ["batteries", "bess", "storage", "batterij", "batterie", "speicher"],
    "batteries": ["battery", "bess", "storage"],
    "storage": ["battery", "bess", "opslag", "stockage", "speicher"],
    "balancing": ["fcr", "afrr", "mfrr", "bsp", "reserve", "frequency", "evenwicht", "equilibrage"],
    "participation": ["participate", "prequalification", "bsp"],
    "position": ["requests", "supports", "opposes", "proposal", "consultation", "view"],
    "rules": ["requirements", "conditions", "rule"],
    "smaller": ["small", "smaller"],
}

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _stem(t: str) -> str:
    if len(t) > 5 and t.endswith("ies"):
        return t[:-3]
    if len(t) > 4 and t.endswith("y"):
        return t[:-1]
    if len(t) > 4 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


def query_terms(text: str, exclude: list[str] | None = None, expand: bool = True) -> list[str]:
    """Normalize user text into safe search tokens. Raw FTS syntax is never passed through."""
    text = text.lower()[:500]
    # Drop whole company-name phrases (all retrieved passages are already company-scoped),
    # but keep topic words that merely appear inside a name, e.g. "battery".
    for name in sorted(exclude or [], key=len, reverse=True):
        text = re.sub(rf"{re.escape(name.lower())}", " ", text)
    words = [w for w in _TOKEN_RE.findall(text) if len(w) > 1]
    terms: list[str] = []
    for w in words:
        if w in STOPWORDS:
            continue
        for t in [w, *(GLOSSARY.get(w, []) if expand else [])]:
            if t not in terms:
                terms.append(t)
    return terms[:40]


def fts_query(terms: list[str]) -> str | None:
    parts: list[str] = []
    for t in terms:
        s = _stem(t)
        part = f'"{s}"*' if len(s) >= 4 else f'"{s}"'
        if s.isalnum() and part not in parts:
            parts.append(part)
    return " OR ".join(parts) or None


# ------------------------------------------------------------------ dates

def date_bounds(value: str | None, precision: str) -> tuple[date, date] | None:
    if not value:
        return None
    try:
        if precision == "day":
            d = date.fromisoformat(value)
            return d, d
        if precision == "month":
            y, m = int(value[:4]), int(value[5:7])
            return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        if precision == "year":
            y = int(value[:4])
            return date(y, 1, 1), date(y, 12, 31)
    except ValueError:
        return None
    return None


def classify_date(p: EvidencePassage, start: date, end: date) -> str:
    """recent | historical | future | uncertain | undated"""
    b = date_bounds(p.published_date, p.date_precision)
    if b is None:
        return "undated"
    lo, hi = b
    if lo > end:
        return "future"
    if hi < start:
        return "historical"
    if lo >= start and hi <= end:
        return "recent"
    return "uncertain"


@dataclass
class Retrieval:
    passages: list[EvidencePassage] = field(default_factory=list)
    date_class: dict[str, str] = field(default_factory=dict)
    duplicates: dict[str, list[str]] = field(default_factory=dict)  # kept id -> repeat ids
    window_start: date | None = None
    window_end: date | None = None

    def ids(self, cls: str) -> set[str]:
        return {k for k, v in self.date_class.items() if v == cls}


_SOURCE_PRIORITY = {
    "company_announcement": 0, "company_statement": 0, "consultation_submission": 0,
    "company_report": 1, "company_page": 1, "consultation_report": 1, "regulatory_decision": 2,
}


def retrieve_evidence(store: Store, request: BriefingRequest, company: Company, as_of: date,
                      query_text: str | None = None) -> Retrieval:
    start = as_of - timedelta(days=request.lookback_days)
    # Topic (or follow-up wording) drives retrieval; reader focus is only model context.
    text = query_text or request.topic
    terms = query_terms(text, exclude=company.names())
    result = Retrieval(window_start=start, window_end=as_of)
    if not terms:
        return result
    hits = store.search(fts_query(terms), [_stem(t) for t in terms], company.company_id)
    # Defence in depth: company + mode filter again in Python.
    hits = [(p, s) for p, s in hits if company.company_id in p.company_ids and p.mode == store.mode]

    # Known common-origin records (registry origin_group): keep only the preferred source.
    preferred: dict[str, tuple] = {}
    for p, _ in hits:
        if p.origin_group:
            key = (_SOURCE_PRIORITY.get(p.source_type, 3), p.published_date or "9999", p.source_id)
            if p.origin_group not in preferred or key < preferred[p.origin_group]:
                preferred[p.origin_group] = key
    mirrored: dict[str, list[str]] = {}
    kept_hits = []
    for p, s in hits:
        if p.origin_group and preferred[p.origin_group][2] != p.source_id:
            mirrored.setdefault(p.origin_group, []).append(p.evidence_id)
        else:
            kept_hits.append((p, s))
    hits = kept_hits

    # Exact repeats (same normalized text) collapse to one representative:
    # prefer the company's own source type, then the earliest publication date.
    groups: dict[str, list[tuple[EvidencePassage, float]]] = {}
    for p, s in hits:
        groups.setdefault(p.text_hash, []).append((p, s))

    def rep_key(item: tuple[EvidencePassage, float]):
        p, _ = item
        return (_SOURCE_PRIORITY.get(p.source_type, 3), p.published_date or "9999")

    ranked = []
    for members in groups.values():
        members.sort(key=rep_key)
        rep = members[0][0]
        best_score = min(s for _, s in members)
        ranked.append((best_score, rep_key(members[0]), rep, [m.evidence_id for m, _ in members[1:]]))
    ranked.sort(key=lambda x: (x[0], x[1]))

    per_doc: dict[str, int] = {}
    for _, _, p, repeats in ranked:
        if per_doc.get(p.document_id, 0) >= MAX_PER_DOCUMENT or len(result.passages) >= MAX_PASSAGES:
            continue
        per_doc[p.document_id] = per_doc.get(p.document_id, 0) + 1
        result.passages.append(p)
        result.date_class[p.evidence_id] = classify_date(p, start, as_of)
        if repeats:
            result.duplicates[p.evidence_id] = repeats
    # Record dropped common-origin copies against the first kept passage of the same group.
    for group, ids in mirrored.items():
        rep = next((p for p in result.passages if p.origin_group == group), None)
        if rep is not None:
            result.duplicates.setdefault(rep.evidence_id, []).extend(ids)
    return result


def find_mentions(store: Store, company: Company, limit: int = 5) -> list[EvidencePassage]:
    """Passages mentioning the company's names but NOT attributed to it (display-only)."""
    phrases = []
    for n in company.names():
        toks = _TOKEN_RE.findall(n.lower())
        if toks:
            phrases.append('"' + " ".join(toks) + '"')
    if not phrases:
        return []
    like = [n.lower() for n in company.names()]
    hits = store.search(" OR ".join(phrases), like, company_id=None, exclude_company=company.company_id,
                        limit=limit)
    return [p for p, _ in hits]
