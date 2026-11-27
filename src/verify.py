"""Deterministic checks on generated drafts. Proves references resolve, not that claims are true."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .retrieve import Retrieval
from .schemas import BriefingDraft, BriefingItem, BriefingRequest, Mode, ResponseStatus

FACT_SECTIONS = ("developments", "public_positions", "follow_up_items")
EVIDENCE_REQUIRED = FACT_SECTIONS + ("interpretations", "suggested_questions", "context")
LIMITS = {"context": 2, "developments": 3, "public_positions": 3, "historical": 4,
          "interpretations": 2, "suggested_questions": 3, "information_gaps": 6, "follow_up_items": 4}
ORDER = ["context", "developments", "public_positions", "historical", "interpretations",
         "suggested_questions", "follow_up_items", "information_gaps"]

_URL_RE = re.compile(r"(https?://|www\.)\S+", re.I)
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_NUM_UNIT_RE = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)?)\s*(GWh|MWh|kWh|GW|MW|kW|%)(?!\w)")

_DATE_NOTES = {
    "historical": "Outside the selected period (historical).",
    "undated": "Publication date unknown; not confirmed as recent.",
    "uncertain": "Date precision straddles the period start; timing uncertain.",
    "future": "Dated after the reference date; treat as announced/planned, not accomplished.",
}


@dataclass
class Verified:
    sections: dict[str, list[BriefingItem]] = field(default_factory=dict)
    withheld: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    status: ResponseStatus = ResponseStatus.ok

    def cited_ids(self) -> list[str]:
        seen: list[str] = []
        for items in self.sections.values():
            for it in items:
                for i in it.evidence_ids:
                    if i not in seen:
                        seen.append(i)
        return seen


def _sanitize(text: str) -> str:
    text = _MD_LINK_RE.sub(r"\1", text)
    return _URL_RE.sub("[link removed]", text).strip()


def _numbers_supported(text: str, cited_texts: list[str]) -> list[str]:
    """Return number+unit mentions in a claim that no cited passage contains with the same unit."""
    missing = []
    for num, unit in _NUM_UNIT_RE.findall(text):
        n = re.escape(num).replace(r"\.", "[.,]").replace(",", "[.,]")
        pat = re.compile(rf"(?<![\w.]){n}\s*{re.escape(unit)}(?!\w)")
        if not any(pat.search(t) for t in cited_texts):
            missing.append(f"{num} {unit}")
    return missing


def validate_briefing(request: BriefingRequest, draft: BriefingDraft, retrieval: Retrieval,
                      mode: Mode) -> Verified:
    allowed = {p.evidence_id: p for p in retrieval.passages
               if request.company_id in p.company_ids and p.mode == mode}
    out = Verified(sections={k: [] for k in ORDER})
    proposed_facts = 0

    for section in ("context", "developments", "public_positions", "interpretations",
                    "suggested_questions", "follow_up_items", "information_gaps"):
        for item in getattr(draft, section):
            if section in FACT_SECTIONS:
                proposed_facts += 1
            text = _sanitize(item.text)
            ids = list(dict.fromkeys(item.evidence_ids))
            label = f"{section}: {text[:80]}"
            if not text:
                continue
            if section in EVIDENCE_REQUIRED and not ids:
                out.withheld.append(f"{label} -- no supporting evidence ID")
                continue
            bad = [i for i in ids if i not in allowed]
            if bad:
                out.withheld.append(f"{label} -- citation(s) not in this request's company evidence: {bad}")
                continue
            if section in FACT_SECTIONS:
                missing = _numbers_supported(text, [allowed[i].text for i in ids])
                if missing:
                    out.withheld.append(f"{label} -- number/unit not found in cited evidence: {missing}")
                    continue
            new = item.model_copy(update={"text": text, "evidence_ids": ids})
            target = section
            if section in ("developments", "public_positions", "follow_up_items"):
                classes = {retrieval.date_class.get(i, "undated") for i in ids}
                if "recent" not in classes:
                    worst = next(c for c in ("uncertain", "future", "undated", "historical") if c in classes)
                    new.note = _DATE_NOTES[worst]
                    if section != "follow_up_items":
                        target = "historical"
            dups = [d for i in ids for d in retrieval.duplicates.get(i, [])]
            if dups:
                extra = f"Exact repeat also found in {len(dups)} other source(s); counted once."
                new.note = f"{new.note} {extra}".strip() if new.note else extra
            out.sections[target].append(new)

    for k, items in out.sections.items():
        if len(items) > LIMITS[k]:
            out.warnings.append(f"{k}: trimmed {len(items) - LIMITS[k]} item(s) over the display limit")
            out.sections[k] = items[: LIMITS[k]]

    kept_facts = sum(len(out.sections[s]) for s in ("developments", "public_positions", "historical",
                                                    "follow_up_items"))
    if proposed_facts and not kept_facts:
        out.status = ResponseStatus.verification_error
    elif out.withheld:
        out.status = ResponseStatus.partial
    return out
