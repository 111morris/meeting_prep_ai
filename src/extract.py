"""HTML / text-PDF extraction with page, section and date provenance."""
from __future__ import annotations

import io
import json
import re
from datetime import date

import pdfplumber
from bs4 import BeautifulSoup

from .schemas import DatePrecision, ExtractedSection, FetchedDocument, ProcessedDocument, SourceConfig

MAX_PASSAGE_CHARS = 900
MIN_BLOCK_CHARS = 25
MAX_PDF_PAGES = 200

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d ()./-]{7,}\d(?!\w)")


class ExtractionError(Exception):
    pass


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def redact_personal_data(text: str) -> tuple[str, bool]:
    """Replace email addresses and phone-like numbers with a visible marker."""
    new = _EMAIL_RE.sub("[redacted email]", text)

    def _phone(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        # Avoid redacting dates/years/quantities: phone numbers have >= 9 digits.
        return "[redacted phone]" if len(digits) >= 9 else m.group(0)

    new = _PHONE_RE.sub(_phone, new)
    return new, new != text


# ------------------------------------------------------------------ dates

def parse_date(value: str | None) -> tuple[str | None, DatePrecision]:
    """Parse ISO-ish strings to (iso, precision). Never invents a day or month."""
    if not value:
        return None, "unknown"
    value = value.strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", value)
    if m:
        try:
            d = date(int(m[1]), int(m[2]), int(m[3]))
            return d.isoformat(), "day"
        except ValueError:
            return None, "unknown"
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", value)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat(), "day"
        except ValueError:
            return None, "unknown"
    m = re.match(r"^(\d{4})-(\d{2})$", value)
    if m and 1 <= int(m[2]) <= 12:
        return f"{m[1]}-{m[2]}", "month"
    m = re.match(r"^(\d{4})$", value)
    if m:
        return m[1], "year"
    return None, "unknown"


_META_DATE_KEYS = (
    ("property", "article:published_time"),
    ("property", "og:published_time"),
    ("name", "article:published_time"),
    ("itemprop", "datePublished"),
    ("name", "date"),
    ("name", "pubdate"),
    ("name", "publish-date"),
    ("name", "DC.date.issued"),
    ("name", "dcterms.date"),
)


def _html_date(soup: BeautifulSoup) -> tuple[str | None, str]:
    for attr, key in _META_DATE_KEYS:
        tag = soup.find("meta", attrs={attr: key})
        if tag and tag.get("content"):
            return tag["content"], f"html_meta:{key}"
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        for obj in data if isinstance(data, list) else [data]:
            if isinstance(obj, dict):
                graph = obj.get("@graph") if isinstance(obj.get("@graph"), list) else [obj]
                for node in graph:
                    if isinstance(node, dict) and node.get("datePublished"):
                        return str(node["datePublished"]), "json_ld:datePublished"
    t = soup.find("time", attrs={"datetime": True})
    if t:
        return t["datetime"], "html_time_element"
    return None, "none"


# ------------------------------------------------------------------ chunking

def _chunk(blocks: list[tuple[str, str | None]], page: int | None) -> list[ExtractedSection]:
    """Group (text, section) blocks into passages that never cross a section."""
    out: list[ExtractedSection] = []
    buf: list[str] = []
    cur_section: str | None = None

    def flush() -> None:
        if buf:
            out.append(ExtractedSection(text=" ".join(buf), page=page, section=cur_section))
            buf.clear()

    for text, section in blocks:
        if section != cur_section:
            flush()
            cur_section = section
        if buf and len(" ".join(buf)) + len(text) + 1 > MAX_PASSAGE_CHARS:
            flush()
        if len(text) > MAX_PASSAGE_CHARS:
            # split long blocks at sentence boundaries
            sentences = re.split(r"(?<=[.!?])\s+", text)
            for s in sentences:
                if buf and len(" ".join(buf)) + len(s) + 1 > MAX_PASSAGE_CHARS:
                    flush()
                buf.append(s)
        else:
            buf.append(text)
    flush()
    return out


# ------------------------------------------------------------------ HTML

_BOILERPLATE = ["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "iframe", "svg"]


def extract_html(raw: bytes, config: SourceConfig) -> tuple[str, list[ExtractedSection], str | None, str, list[str]]:
    warnings: list[str] = []
    soup = BeautifulSoup(raw, "html.parser")
    raw_date, date_source = _html_date(soup)
    title_tag = soup.find("meta", attrs={"property": "og:title"})
    title = normalize_ws(title_tag["content"]) if title_tag and title_tag.get("content") else ""
    if not title and soup.title:
        title = normalize_ws(soup.title.get_text())
    for tag in soup.find_all(_BOILERPLATE):
        tag.decompose()

    root = None
    scope = config.approved_scope or ""
    if scope.startswith("selector:"):
        root = soup.select_one(scope.split(":", 1)[1])
        if root is None:
            warnings.append("scope_selector_not_found")
    root = root or soup.find("article") or soup.find("main") or soup.body or soup
    h1 = root.find("h1")
    if h1 and not title:
        title = normalize_ws(h1.get_text())

    blocks: list[tuple[str, str | None]] = []
    section: str | None = None
    for el in root.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote", "td"]):
        if el.find_parent(["p", "li", "blockquote", "td"]) is not None:
            continue  # nested; parent already captured
        text = normalize_ws(el.get_text(" "))
        if not text:
            continue
        if el.name in ("h1", "h2", "h3", "h4"):
            section = text[:120]
            continue
        if len(text) < MIN_BLOCK_CHARS:
            continue
        blocks.append((text, section))
    return title or config.source_id, _chunk(blocks, page=None), raw_date, date_source, warnings


# ------------------------------------------------------------------ PDF

def _page_scope(scope: str | None, n_pages: int) -> range:
    if scope and scope.startswith("pages:"):
        a, _, b = scope.split(":", 1)[1].partition("-")
        start, end = int(a), int(b or a)
        if start < 1 or end < start:
            raise ExtractionError(f"invalid page scope {scope}")
        return range(start, min(end, n_pages) + 1)
    return range(1, n_pages + 1)


def extract_pdf(raw: bytes, config: SourceConfig) -> tuple[str, list[ExtractedSection], list[str]]:
    if not raw.startswith(b"%PDF"):
        raise ExtractionError("not_a_pdf")
    warnings: list[str] = []
    sections: list[ExtractedSection] = []
    try:
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            n = len(pdf.pages)
            if n > MAX_PDF_PAGES:
                raise ExtractionError(f"pdf_too_many_pages:{n}")
            title = normalize_ws((pdf.metadata or {}).get("Title") or "")
            pages = _page_scope(config.approved_scope, n)
            if config.approved_scope and pages.stop - 1 < pages.start:
                raise ExtractionError("page_scope_outside_document")
            for pno in pages:
                text = pdf.pages[pno - 1].extract_text() or ""
                if not text.strip():
                    warnings.append(f"page_{pno}_no_text_layer")
                    continue
                # Join wrapped lines into paragraphs; blank lines separate paragraphs.
                paras = [normalize_ws(p) for p in re.split(r"\n\s*\n", text)]
                lines_joined = [p for p in paras if len(p) >= MIN_BLOCK_CHARS]
                sections.extend(_chunk([(p, None) for p in lines_joined], page=pno))
    except ExtractionError:
        raise
    except Exception as exc:  # malformed PDF
        raise ExtractionError(f"pdf_parse_failed:{type(exc).__name__}") from exc
    if not title:
        first = sections[0].text if sections else ""
        title = first[:100] or config.source_id
    return title, sections, warnings


# ------------------------------------------------------------------ entry

def process_document(fetched: FetchedDocument, config: SourceConfig) -> ProcessedDocument:
    """Extract passages and provenance. Raises ExtractionError for unusable input."""
    ctype = fetched.content_type.lower()
    warnings = list(fetched.warnings)
    raw_date, date_source = None, "none"
    if "pdf" in ctype or fetched.content.startswith(b"%PDF") or fetched.final_url.lower().endswith(".pdf"):
        title, sections, w = extract_pdf(fetched.content, config)
    elif "html" in ctype or "xml" in ctype:
        title, sections, raw_date, date_source, w = extract_html(fetched.content, config)
    else:
        raise ExtractionError(f"unsupported_content_type:{ctype}")
    warnings += w

    published, precision = parse_date(raw_date)
    if published is None and config.date_hint:
        published, precision = parse_date(config.date_hint)
        date_source = "registry_date_hint (reviewed)" if published else "none"
    if published is None:
        date_source = "none"

    cleaned: list[ExtractedSection] = []
    redacted = False
    for s in sections:
        text, changed = redact_personal_data(s.text)
        redacted |= changed
        cleaned.append(s.model_copy(update={"text": text}))
    if redacted:
        warnings.append("personal_data_redacted")
    if not cleaned:
        raise ExtractionError("no_usable_text")
    return ProcessedDocument(
        fetched=fetched,
        config=config,
        title=redact_personal_data(title)[0],
        published_date=published,
        date_precision=precision,
        date_source=date_source,
        language=config.language or "unknown",
        sections=cleaned,
        warnings=warnings,
    )
