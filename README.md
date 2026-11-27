# MeetingPrep (hackathon prototype)

MeetingPrep is a company meeting-prep assistant for Belgium, focused on battery participation in balancing services. You pick a company, a topic and a lookback period. It returns a short briefing, split into:
- developments
- attributed public positions
- historical or undated evidence
- labelled assistant interpretation
- suggested questions
- information gaps

Each claim opens the exact stored passage that supports it. Follow-up questions re-retrieve evidence within the same company's scope.

This is an independent prototype, not an Elia product. The detailed product specification is maintained internally and is not published in this repository.

## Setup (Windows PowerShell)

Verified with Python 3.14.8. Python 3.11 was not available on the build machine.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pytest -q
```

## Fixture mode (offline, no key, synthetic data)

```powershell
$env:MEETINGPREP_MODE = "fixture"
python -m src.ingest --mode fixture
python -m streamlit run app.py
```

Fixture mode uses a fictional Demo Battery Company and an isolation twin (Other Fixture Co), with the date frozen at `as_of = 2026-11-22`. The banner always reads **SYNTHETIC FIXTURE MODE**, and fixture evidence shows `fixture://` references rather than public links. Answers come from a deterministic fixture generator, not a language model.

Two follow-ups to try:
- "What was its position on smaller assets?"
- "What did it say privately?" (declined, because only public sources are used)

## Live mode (approved public sources)

```powershell
$env:MEETINGPREP_MODE = "live"
python -m src.ingest --mode live          # repeatable refresh
python -m streamlit run app.py
```

Live generation is optional. It calls a paid API, so only run it with team approval:

```powershell
$env:LLM_MODEL = "<approved model id>"
$env:OPENAI_API_KEY = "<key>"             # or put both in .env (gitignored)
```

Without a key, live briefings return `provider_error` and list the retrieved live evidence without a summary. Live mode never falls back to fixture output, and `LLM_API_BASE` can point at another OpenAI-compatible endpoint.

## How it works

`src/ingest.py` runs this pipeline:
1. Approved registry (`config/sources.csv` for live, `config/sources.fixture.csv` for fixtures)
2. HTTPS-only fetch, restricted to registry hosts, with checked redirects, size and time limits, and ETag/304 support
3. `src/extract.py`: BeautifulSoup for HTML; pdfplumber for PDFs, with page numbers and optional `pages:`/`selector:` scope; dates with precision and provenance; email and phone redaction
4. `src/storage.py`: SQLite with FTS5, immutable versions published in one transaction; a failed refresh keeps the last usable version

`src/service.py` then handles each request:
1. `src/retrieve.py`: company-scoped search with a small glossary, removal of exact repeats and known common-origin copies, and sorting into recent, historical, undated or uncertain
2. `src/generate.py`: the fixture generator or an OpenAI-compatible structured-output call, with one retry
3. `src/verify.py`: drops claims whose citation IDs are missing, fabricated, from another company or from the wrong mode; drops claims with a number or unit that doesn't appear in the cited text; strips links; moves undated or old evidence out of "recent"
4. Evidence is resolved from the store, never from model output

Response statuses are distinct: `ok`, `partial`, `no_corpus` (no sources loaded), `no_evidence` (sources loaded, nothing relevant), `provider_error`, `verification_error`.

**Adding a company** in the UI only records the name. The company has no sources until an operator adds an approved registry row with its `company_id` and runs refresh. Until then its briefings say so, and they can list unattributed mentions from other sources, clearly labelled.

**Refresh schedule:** no schedule is configured or tested. To schedule a refresh, register `python -m src.ingest --mode live` with Windows Task Scheduler or cron. The sidebar shows the last attempt and last successful refresh for each source.

## Verified results (2026-11-22)

- `python -m pytest -q`: **48 passed**. Coverage includes:
  - extraction and units
  - PDF page scope
  - unknown dates
  - redaction
  - idempotent refresh, failure keeping the last version, and a new version on change
  - live-fetch policy, tested against mocked HTTP
  - company isolation in a mixed PDF
  - mirror de-duplication
  - invalid, cross-company and wrong-mode citations, and unit mismatches
  - each status kept distinct
  - follow-ups
  - the provider adapter, including retry and a missing key
  - a Streamlit `AppTest` smoke test
- `python -m streamlit run app.py` booted headless and its health check returned `ok`.
- **Live data (real network, free public GET):** the Bnewable Port of Antwerp press release was ingested as 13 passages.
  - Publication date 2026-11-12, taken from the visible dateline and recorded in the registry as a reviewed `date_hint`. The page has no machine-readable date.
  - A repeat refresh returned HTTP 304 `unchanged`.
  - A live Bnewable briefing retrieved the real passages and returned `provider_error`, listing the evidence without a summary because no key was set.
- **Not verified:** live model generation (no approved key, no paid calls made) and any scheduled refresh.

## Known limitations and blockers

- **Elia FCR consultation report PDF**: returns HTTP 403 to the automated client. It is left disabled and was not bypassed. As a result, Bnewable currently has no attributed public position in live mode. Enabling it needs:
  1. a permitted access route
  2. review of the pages holding Bnewable's reply, then setting `approved_scope=pages:X-Y`
- Yuso and Flexcity rows are disabled because they haven't been reviewed, so both companies return `no_corpus`.
- Bnewable's terms and redistribution review is still pending. That is a team task.
- Named spokespeople inside quotes are not stripped; only emails and phone numbers are redacted.
- Retrieval is lexical with an English-centred glossary. NL, FR and DE retrieval is untested.
- The number/unit check only catches some mismatches. Citations prove that a reference resolves, not that the claim is true; human review is still the release control.
- Organizer checks are still open: which brief governs, eligibility of a six-person team, pre-kickoff code rules, and third-party reuse. The reference repo `company-research-agent` (Apache-2.0) was reviewed, and no code was copied from it.
