"""Shared MeetingPrep contracts (see docs/03-ARCHITECTURE-AND-CONTRACTS.md)."""
from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Mode = Literal["fixture", "live"]
DatePrecision = Literal["day", "month", "year", "unknown"]


class ResponseStatus(str, Enum):
    ok = "ok"
    partial = "partial"
    no_corpus = "no_corpus"
    no_evidence = "no_evidence"
    provider_error = "provider_error"
    verification_error = "verification_error"


class FetchStatus(str, Enum):
    ok = "ok"
    unchanged = "unchanged"
    fetch_error = "fetch_error"
    extraction_error = "extraction_error"
    blocked = "blocked"


class Company(BaseModel):
    company_id: str
    display_name: str
    aliases: list[str] = Field(default_factory=list)
    markets: list[str] = Field(default_factory=list)
    user_added: bool = False

    def names(self) -> list[str]:
        return [self.display_name, *self.aliases]


class SourceConfig(BaseModel):
    source_id: str
    url: str
    company_ids: list[str]
    publisher: str
    source_type: str
    market: str = "BE"
    language: str | None = None
    date_hint: str | None = None
    approved_scope: str | None = None  # "pages:2-3" or "selector:article"
    origin_group: str | None = None
    attributed_org: str | None = None
    refresh_hours: int = 24
    enabled: bool = False
    approval_notes: str = ""


class FetchedDocument(BaseModel):
    source_id: str
    requested_url: str
    final_url: str
    retrieved_at: datetime
    content_type: str
    content_hash: str
    content: bytes
    etag: str | None = None
    last_modified: str | None = None
    warnings: list[str] = Field(default_factory=list)


class FetchResult(BaseModel):
    source_id: str
    status: FetchStatus
    document: FetchedDocument | None = None
    error: str | None = None
    etag: str | None = None
    last_modified: str | None = None


class ExtractedSection(BaseModel):
    text: str
    page: int | None = None
    section: str | None = None


class ProcessedDocument(BaseModel):
    fetched: FetchedDocument
    config: SourceConfig
    title: str
    published_date: str | None = None
    date_precision: DatePrecision = "unknown"
    date_source: str = "none"
    language: str = "unknown"
    sections: list[ExtractedSection]
    warnings: list[str] = Field(default_factory=list)


class DocumentVersion(BaseModel):
    document_id: str
    version_id: str
    source_id: str
    source_url: str
    title: str
    publisher: str
    source_type: str
    published_date: str | None
    date_precision: DatePrecision
    date_source: str
    retrieved_at: datetime
    content_hash: str
    parser_warnings: list[str] = Field(default_factory=list)


class EvidencePassage(BaseModel):
    evidence_id: str
    document_id: str
    version_id: str
    source_id: str
    company_ids: list[str]
    mode: Mode
    title: str
    publisher: str
    source_type: str
    source_url: str
    published_date: str | None = None
    date_precision: DatePrecision = "unknown"
    date_source: str = "none"
    retrieved_at: datetime
    language: str = "unknown"
    text: str
    page: int | None = None
    section: str | None = None
    attributed_org: str | None = None
    origin_group: str | None = None
    text_hash: str = ""
    warnings: list[str] = Field(default_factory=list)


class BriefingRequest(BaseModel):
    company_id: str
    topic: str = "Battery participation in balancing services"
    reader_focus: str = "Market rules and participation"
    lookback_days: int = 180
    question: str | None = None
    as_of: date | None = None  # injected server-side

    @field_validator("topic", "reader_focus")
    @classmethod
    def _bounded_text(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("must not be empty")
        if len(v) > 200:
            raise ValueError("must be at most 200 characters")
        return v

    @field_validator("question")
    @classmethod
    def _bounded_question(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = " ".join(v.split())
        if len(v) > 500:
            raise ValueError("question must be at most 500 characters")
        return v or None

    @field_validator("lookback_days")
    @classmethod
    def _lookback(cls, v: int) -> int:
        if v not in (90, 180, 365):
            raise ValueError("lookback_days must be 90, 180 or 365")
        return v


ItemKind = Literal[
    "context", "development", "position", "historical",
    "interpretation", "question", "gap", "answer",
]

SECTION_KINDS: dict[str, ItemKind] = {
    "context": "context",
    "developments": "development",
    "public_positions": "position",
    "historical": "historical",
    "interpretations": "interpretation",
    "suggested_questions": "question",
    "information_gaps": "gap",
    "follow_up_items": "answer",
}


class BriefingItem(BaseModel):
    text: str
    kind: ItemKind
    evidence_ids: list[str] = Field(default_factory=list)
    event_date: str | None = None
    note: str | None = None  # server-added label, e.g. "date unknown"


class BriefingDraft(BaseModel):
    context: list[BriefingItem] = Field(default_factory=list)
    developments: list[BriefingItem] = Field(default_factory=list)
    public_positions: list[BriefingItem] = Field(default_factory=list)
    interpretations: list[BriefingItem] = Field(default_factory=list)
    suggested_questions: list[BriefingItem] = Field(default_factory=list)
    information_gaps: list[BriefingItem] = Field(default_factory=list)
    follow_up_items: list[BriefingItem] = Field(default_factory=list)


class Coverage(BaseModel):
    window_start: date
    window_end: date
    sources_configured: int = 0
    sources_usable: int = 0
    passages_indexed: int = 0
    passages_retrieved: int = 0
    undated_retrieved: int = 0
    last_success_at: datetime | None = None
    stale_or_failed_sources: list[str] = Field(default_factory=list)


class BriefingResponse(BaseModel):
    company_id: str
    company_name: str
    topic: str
    reader_focus: str
    lookback_days: int
    question: str | None = None
    as_of: date
    generated_at: datetime
    mode: Mode
    status: ResponseStatus
    sections: dict[str, list[BriefingItem]] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    withheld: list[str] = Field(default_factory=list)
    coverage: Coverage
    evidence: dict[str, EvidencePassage] = Field(default_factory=dict)
    evidence_only: bool = False  # True when evidence is listed without a generated answer
    mentions: list[EvidencePassage] = Field(default_factory=list)  # not attributed to company


class SourceStatus(BaseModel):
    source_id: str
    mode: Mode
    enabled: bool = True
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    status: str = "never_run"
    warning: str | None = None
    version_id: str | None = None
