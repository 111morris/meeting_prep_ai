from datetime import datetime, timezone

import pytest

from src.config import FIXTURE_SOURCE_DIR
from src.extract import ExtractionError, parse_date, process_document, redact_personal_data
from src.schemas import FetchedDocument, SourceConfig


def _doc(name, ctype):
    data = (FIXTURE_SOURCE_DIR / name).read_bytes()
    return FetchedDocument(source_id="s", requested_url=f"fixture://{name}", final_url=f"fixture://{name}",
                           retrieved_at=datetime(2026, 11, 1, tzinfo=timezone.utc), content_type=ctype,
                           content_hash="h", content=data)


def _cfg(**kw):
    base = dict(source_id="s", url="fixture://x", company_ids=["demo_battery"], publisher="P",
                source_type="company_announcement", enabled=True)
    base.update(kw)
    return SourceConfig(**base)


def test_html_body_extracted_without_boilerplate_and_units_preserved():
    d = process_document(_doc("demo_announcement.html", "text/html"), _cfg(approved_scope="selector:article"))
    text = " ".join(s.text for s in d.sections)
    assert "planned 30 MW / 60 MWh" in text
    assert "Navigation text" not in text and "Footer text" not in text
    assert d.published_date == "2026-10-10" and d.date_precision == "day"
    assert d.date_source.startswith("html_meta")
    assert any(s.section == "Balancing services" for s in d.sections)


def test_personal_contact_data_redacted():
    d = process_document(_doc("demo_announcement.html", "text/html"), _cfg(approved_scope="selector:article"))
    text = " ".join(s.text for s in d.sections)
    assert "jane.example@" not in text and "123 45 67" not in text
    assert "[redacted email]" in text and "personal_data_redacted" in d.warnings


def test_pdf_page_provenance_and_scope():
    d = process_document(_doc("demo_consultation.pdf", "application/pdf"),
                         _cfg(source_type="consultation_report", approved_scope="pages:2-2", date_hint="2026-07-14"))
    assert {s.page for s in d.sections} == {2}
    assert "smaller assets below 1 MW" in d.sections[0].text
    assert "Other Fixture" not in " ".join(s.text for s in d.sections)
    assert d.published_date == "2026-07-14" and "registry" in d.date_source


def test_undated_html_stays_unknown():
    d = process_document(_doc("demo_about.html", "text/html"), _cfg(approved_scope="selector:main"))
    assert d.published_date is None and d.date_precision == "unknown" and d.date_source == "none"


def test_not_a_pdf_is_rejected():
    with pytest.raises(ExtractionError):
        process_document(_doc("not_a_pdf.pdf", "application/pdf"), _cfg())


@pytest.mark.parametrize("raw,expected", [
    ("2026-10-10T09:00:00+02:00", ("2026-10-10", "day")),
    ("2026-07", ("2026-07", "month")),
    ("2025", ("2025", "year")),
    ("20250527", ("2025-05-27", "day")),
    ("last week", (None, "unknown")),
    (None, (None, "unknown")),
])
def test_parse_date_never_invents_precision(raw, expected):
    assert parse_date(raw) == expected


def test_redaction_keeps_dates_and_quantities():
    text, changed = redact_personal_data("On 2026-10-10 the 30 MW / 60 MWh site in 2025.")
    assert not changed and "2026-10-10" in text
