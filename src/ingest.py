"""Approved-registry acquisition and refresh command.

Usage:  python -m src.ingest --mode fixture|live [--source SOURCE_ID ...]
Only enabled rows in the mode's registry are fetched. No arbitrary URLs.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import socket
import sys
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import httpx

from .config import FIXTURE_SOURCE_DIR, Settings, load_dotenv, load_registry
from .extract import ExtractionError, process_document
from .schemas import FetchedDocument, FetchResult, FetchStatus, SourceConfig
from .storage import Store, version_key

USER_AGENT = "MeetingPrep-prototype/0.1 (public-source meeting briefing research)"
MAX_BYTES = 20 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
ALLOWED_TYPES = ("text/html", "application/xhtml+xml", "application/pdf")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def allowed_hosts(registry: list[SourceConfig]) -> set[str]:
    """Host allowlist = hosts of enabled, reviewed registry rows."""
    return {urlparse(r.url).hostname or "" for r in registry if r.enabled} - {""}


def _is_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def _check_url(url: str, hosts: set[str]) -> str | None:
    p = urlparse(url)
    if p.scheme != "https":
        return "non_https_url"
    if (p.hostname or "") not in hosts:
        return f"host_not_allowlisted:{p.hostname}"
    if p.username or p.password:
        return "credentials_in_url"
    return None


# ------------------------------------------------------------------ fetchers

def fetch_fixture(config: SourceConfig) -> FetchResult:
    name = config.url.removeprefix("fixture://")
    path = (FIXTURE_SOURCE_DIR / name).resolve()
    if FIXTURE_SOURCE_DIR.resolve() not in path.parents:
        return FetchResult(source_id=config.source_id, status=FetchStatus.blocked, error="fixture_path_outside_dir")
    if not path.exists():
        return FetchResult(source_id=config.source_id, status=FetchStatus.fetch_error, error="fixture_not_found")
    data = path.read_bytes()
    ctype = "application/pdf" if name.endswith(".pdf") else "text/html"
    doc = FetchedDocument(
        source_id=config.source_id, requested_url=config.url, final_url=config.url,
        retrieved_at=_utcnow(), content_type=ctype,
        content_hash=hashlib.sha256(data).hexdigest(), content=data,
    )
    return FetchResult(source_id=config.source_id, status=FetchStatus.ok, document=doc)


def fetch_live(config: SourceConfig, hosts: set[str], client: httpx.Client,
               etag: str | None = None, last_modified: str | None = None,
               check_public: bool = True) -> FetchResult:
    sid = config.source_id
    url = config.url
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/pdf;q=0.9"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    for _ in range(MAX_REDIRECTS + 1):
        if err := _check_url(url, hosts):
            return FetchResult(source_id=sid, status=FetchStatus.blocked, error=err)
        if check_public and not _is_public_host(urlparse(url).hostname or ""):
            return FetchResult(source_id=sid, status=FetchStatus.blocked, error="host_not_public_or_unresolvable")
        try:
            with client.stream("GET", url, headers=headers, follow_redirects=False, timeout=TIMEOUT) as resp:
                if resp.status_code == 304:
                    return FetchResult(source_id=sid, status=FetchStatus.unchanged, etag=etag,
                                       last_modified=last_modified)
                if resp.status_code in (301, 302, 303, 307, 308):
                    if not resp.headers.get("location"):
                        return FetchResult(source_id=sid, status=FetchStatus.fetch_error,
                                           error="redirect_without_location")
                    url = urljoin(url, resp.headers["location"])
                    continue
                if resp.status_code in (401, 402, 403, 451):
                    return FetchResult(source_id=sid, status=FetchStatus.blocked,
                                       error=f"access_restricted_http_{resp.status_code}")
                if resp.status_code != 200:
                    return FetchResult(source_id=sid, status=FetchStatus.fetch_error,
                                       error=f"http_{resp.status_code}")
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype not in ALLOWED_TYPES and not url.lower().endswith(".pdf"):
                    return FetchResult(source_id=sid, status=FetchStatus.fetch_error,
                                       error=f"unsupported_content_type:{ctype}")
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf += chunk
                    if len(buf) > MAX_BYTES:
                        return FetchResult(source_id=sid, status=FetchStatus.fetch_error, error="too_large")
                data = bytes(buf)
                doc = FetchedDocument(
                    source_id=sid, requested_url=config.url, final_url=url, retrieved_at=_utcnow(),
                    content_type=ctype or "application/octet-stream",
                    content_hash=hashlib.sha256(data).hexdigest(), content=data,
                    etag=resp.headers.get("etag"), last_modified=resp.headers.get("last-modified"),
                )
                return FetchResult(source_id=sid, status=FetchStatus.ok, document=doc,
                                   etag=doc.etag, last_modified=doc.last_modified)
        except httpx.HTTPError as exc:
            return FetchResult(source_id=sid, status=FetchStatus.fetch_error, error=f"network:{type(exc).__name__}")
    return FetchResult(source_id=sid, status=FetchStatus.fetch_error, error="too_many_redirects")


# ------------------------------------------------------------------ refresh

def refresh(settings: Settings, source_ids: list[str] | None = None,
            client: httpx.Client | None = None, check_public: bool = True) -> list[dict]:
    registry = load_registry(settings)
    hosts = allowed_hosts(registry)
    store = Store(settings.db_path, settings.mode)
    own_client = client is None and settings.mode == "live"
    if own_client:
        client = httpx.Client()
    results = []
    try:
        for cfg in registry:
            if source_ids and cfg.source_id not in source_ids:
                continue
            if not cfg.enabled:
                results.append({"source_id": cfg.source_id, "status": "disabled", "detail": cfg.approval_notes})
                continue
            if settings.mode == "fixture":
                fr = fetch_fixture(cfg)
            else:
                etag, lm = store.validators(cfg.source_id)
                active = store.active_version(cfg.source_id)
                if active is None or active["version_id"] != \
                        f"{cfg.source_id}@{version_key(cfg, active['content_hash'])[:12]}":
                    etag = lm = None  # nothing usable stored, or reviewed config changed: full fetch
                fr = fetch_live(cfg, hosts, client, etag, lm, check_public=check_public)  # type: ignore[arg-type]
            results.append(_apply(store, cfg, fr))
    finally:
        if own_client and client is not None:
            client.close()
        store.close()
    return results


def _apply(store: Store, cfg: SourceConfig, fr: FetchResult) -> dict:
    sid = cfg.source_id
    if fr.status == FetchStatus.unchanged:
        store.record_status(sid, "unchanged", success=True, etag=fr.etag, last_modified=fr.last_modified)
        return {"source_id": sid, "status": "unchanged", "detail": "HTTP 304 not modified"}
    if fr.status != FetchStatus.ok or fr.document is None:
        store.record_status(sid, fr.status.value, success=False, warning=fr.error)
        return {"source_id": sid, "status": fr.status.value, "detail": fr.error}
    current = store.active_version(sid)
    expected_version = f"{sid}@{version_key(cfg, fr.document.content_hash)[:12]}"
    if current is not None and current["version_id"] == expected_version:
        store.record_status(sid, "unchanged", success=True, version_id=current["version_id"],
                            etag=fr.etag, last_modified=fr.last_modified)
        return {"source_id": sid, "status": "unchanged", "detail": "same content hash"}
    try:
        processed = process_document(fr.document, cfg)
    except ExtractionError as exc:
        # The last accepted version (if any) stays active.
        store.record_status(sid, "extraction_error", success=False, warning=str(exc))
        return {"source_id": sid, "status": "extraction_error", "detail": str(exc)}
    version_id, _ = store.commit_processed_document(processed)
    store.record_status(sid, "ok", success=True, version_id=version_id,
                        warning=",".join(processed.warnings) or None,
                        etag=fr.etag, last_modified=fr.last_modified)
    return {"source_id": sid, "status": "ok",
            "detail": f"{len(processed.sections)} passages, date={processed.published_date or 'Unknown'}"
                      f" ({processed.date_source}), version={version_id}"}


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(description="Refresh approved MeetingPrep sources.")
    ap.add_argument("--mode", choices=["fixture", "live"], required=True)
    ap.add_argument("--source", action="append", help="limit to source_id (repeatable)")
    args = ap.parse_args(argv)
    settings = Settings.from_env()
    settings.mode = args.mode
    results = refresh(settings, args.source)
    print(f"MeetingPrep refresh ({settings.mode}) -> {settings.db_path}")
    for r in results:
        print(f"  {r['source_id']:<32} {r['status']:<17} {r['detail'] or ''}")
    attempted = [r for r in results if r["status"] != "disabled"]
    failed = [r for r in attempted if r["status"] not in ("ok", "unchanged")]
    return 1 if attempted and len(failed) == len(attempted) else 0


if __name__ == "__main__":
    sys.exit(main())
