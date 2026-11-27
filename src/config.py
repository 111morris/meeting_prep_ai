"""Settings, company config and approved source registry."""
from __future__ import annotations

import csv
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from .schemas import Company, Mode, SourceConfig

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
FIXTURE_SOURCE_DIR = ROOT / "tests" / "fixtures" / "sources"
# Fixed reference date so synthetic fixtures always fall inside their window.
FIXTURE_AS_OF = date(2026, 11, 22)


@dataclass
class Settings:
    mode: Mode = "fixture"
    data_dir: Path = ROOT / "data"
    config_dir: Path = CONFIG_DIR
    as_of_override: date | None = None
    llm_model: str | None = None
    llm_api_base: str = "https://api.openai.com/v1"
    llm_api_key: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        mode = os.getenv("MEETINGPREP_MODE", "fixture").strip().lower()
        if mode not in ("fixture", "live"):
            raise ValueError("MEETINGPREP_MODE must be 'fixture' or 'live'")
        return cls(
            mode=mode,  # type: ignore[arg-type]
            data_dir=Path(os.getenv("MEETINGPREP_DATA_DIR") or ROOT / "data"),
            llm_model=os.getenv("LLM_MODEL") or None,
            llm_api_base=os.getenv("LLM_API_BASE") or "https://api.openai.com/v1",
            llm_api_key=os.getenv("OPENAI_API_KEY") or None,
        )

    @property
    def db_path(self) -> Path:
        return self.data_dir / f"{self.mode}.db"

    def as_of(self) -> date:
        if self.as_of_override:
            return self.as_of_override
        if self.mode == "fixture":
            return FIXTURE_AS_OF
        return datetime.now(timezone.utc).date()


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Minimal .env loader (KEY=VALUE lines); never logs values."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ---------------------------------------------------------------- companies

def _local_companies_path(settings: Settings) -> Path:
    return settings.data_dir / "companies_local.yaml"


def load_companies(settings: Settings) -> dict[str, Company]:
    """Reviewed companies for the current mode plus locally added ones."""
    raw = yaml.safe_load((settings.config_dir / "companies.yaml").read_text(encoding="utf-8")) or {}
    companies = {c["company_id"]: Company(**c) for c in raw.get(settings.mode, [])}
    local = _local_companies_path(settings)
    if local.exists():
        for c in (yaml.safe_load(local.read_text(encoding="utf-8")) or {}).get(settings.mode, []):
            companies.setdefault(c["company_id"], Company(**c, user_added=True))
    return companies


_NAME_RE = re.compile(r"^[\w .,&'()-]{2,80}$", re.UNICODE)


def add_local_company(settings: Settings, display_name: str, aliases: list[str]) -> Company:
    """Add a company name for this mode. It gets no sources until an operator approves some."""
    display_name = " ".join(display_name.split())
    aliases = [" ".join(a.split()) for a in aliases if a.strip()]
    for name in [display_name, *aliases]:
        if not _NAME_RE.match(name):
            raise ValueError(f"Invalid company name or alias: {name!r}")
    company_id = re.sub(r"[^a-z0-9]+", "_", display_name.lower()).strip("_")
    existing = load_companies(settings)
    for c in existing.values():
        if c.company_id == company_id or display_name.lower() in (n.lower() for n in c.names()):
            return c
    path = _local_companies_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
    entry = {"company_id": company_id, "display_name": display_name, "aliases": aliases}
    data.setdefault(settings.mode, []).append(entry)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return Company(**entry, user_added=True)


# ----------------------------------------------------------------- registry

def registry_path(settings: Settings) -> Path:
    name = "sources.fixture.csv" if settings.mode == "fixture" else "sources.csv"
    return settings.config_dir / name


def load_registry(settings: Settings) -> list[SourceConfig]:
    rows: list[SourceConfig] = []
    with registry_path(settings).open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if not row.get("source_id") or row["source_id"].startswith("#"):
                continue
            rows.append(SourceConfig(
                source_id=row["source_id"].strip(),
                url=row["url"].strip(),
                company_ids=[c.strip() for c in row["company_ids"].split("|") if c.strip()],
                publisher=row["publisher"].strip(),
                source_type=row["source_type"].strip(),
                market=(row.get("market") or "BE").strip(),
                language=(row.get("language") or "").strip() or None,
                date_hint=(row.get("date_hint") or "").strip() or None,
                approved_scope=(row.get("approved_scope") or "").strip() or None,
                origin_group=(row.get("origin_group") or "").strip() or None,
                attributed_org=(row.get("attributed_org") or "").strip() or None,
                refresh_hours=int((row.get("refresh_hours") or "24").strip()),
                enabled=(row.get("enabled") or "").strip().lower() in ("1", "true", "yes"),
                approval_notes=(row.get("approval_notes") or "").strip(),
            ))
    ids = [r.source_id for r in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate source_id in registry")
    if settings.mode == "fixture":
        bad = [r.source_id for r in rows if not r.url.startswith("fixture://")]
    else:
        bad = [r.source_id for r in rows if not r.url.startswith("https://")]
    if bad:
        raise ValueError(f"Registry rows with a URL scheme not allowed in {settings.mode} mode: {bad}")
    return rows
