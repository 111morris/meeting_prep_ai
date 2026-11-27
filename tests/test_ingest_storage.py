import shutil

import httpx
import pytest

from src.config import FIXTURE_SOURCE_DIR, Settings, load_registry
from src.ingest import allowed_hosts, fetch_live, refresh
from src.schemas import FetchStatus, SourceConfig
from src.storage import Store


def test_fixture_ingest_indexes_enabled_sources_only(ingested):
    settings, res = ingested
    assert res["fx_disabled_example"]["status"] == "disabled"
    assert all(r["status"] == "ok" for k, r in res.items() if k != "fx_disabled_example")


def test_refresh_is_idempotent(ingested):
    settings, _ = ingested
    again = {r["source_id"]: r["status"] for r in refresh(settings)}
    assert again["fx_demo_announcement"] == "unchanged"
    store = Store(settings.db_path, "fixture")
    try:
        assert store.version_count("fx_demo_announcement") == 1
        st = store.source_statuses()["fx_demo_announcement"]
        assert st.last_success_at is not None and st.status == "unchanged"
    finally:
        store.close()


def test_failed_reprocessing_keeps_last_usable_version(tmp_path, monkeypatch):
    # Copy fixtures so a "changed" source can be simulated without touching repo files.
    src_dir = tmp_path / "src"
    shutil.copytree(FIXTURE_SOURCE_DIR, src_dir)
    monkeypatch.setattr("src.ingest.FIXTURE_SOURCE_DIR", src_dir)
    settings = Settings(mode="fixture", data_dir=tmp_path / "data")
    refresh(settings, ["fx_demo_announcement"])
    store = Store(settings.db_path, "fixture")
    v1 = store.active_version("fx_demo_announcement")["version_id"]
    store.close()

    (src_dir / "demo_announcement.html").write_text("<html><body><article></article></body></html>")
    res = refresh(settings, ["fx_demo_announcement"])[0]
    assert res["status"] == "extraction_error"
    store = Store(settings.db_path, "fixture")
    try:
        assert store.active_version("fx_demo_announcement")["version_id"] == v1
        st = store.source_statuses()["fx_demo_announcement"]
        assert st.status == "extraction_error" and st.last_success_at is not None
    finally:
        store.close()

    (src_dir / "demo_announcement.html").write_text(
        (FIXTURE_SOURCE_DIR / "demo_announcement.html").read_text().replace("30 MW", "35 MW"))
    assert refresh(settings, ["fx_demo_announcement"])[0]["status"] == "ok"
    store = Store(settings.db_path, "fixture")
    try:
        assert store.active_version("fx_demo_announcement")["version_id"] != v1
        assert store.version_count("fx_demo_announcement") == 2
    finally:
        store.close()


def test_fixture_and_live_stores_cannot_be_mixed(tmp_path):
    Store(tmp_path / "x.db", "fixture").close()
    with pytest.raises(RuntimeError):
        Store(tmp_path / "x.db", "live")


def test_live_registry_rows_are_https_and_unverified_rows_disabled():
    rows = load_registry(Settings(mode="live"))
    assert all(r.url.startswith("https://") for r in rows)
    for r in rows:
        if r.enabled:
            assert r.approval_notes, f"{r.source_id} enabled without approval notes"


def _cfg(url):
    return SourceConfig(source_id="s", url=url, company_ids=["c"], publisher="p",
                        source_type="company_announcement", enabled=True)


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_live_fetch_blocks_redirect_to_unlisted_host():
    def handler(req):
        return httpx.Response(302, headers={"location": "https://evil.example/x"})
    cfg = _cfg("https://ok.example/a")
    r = fetch_live(cfg, allowed_hosts([cfg]), _client(handler), check_public=False)
    assert r.status == FetchStatus.blocked and "evil.example" in r.error


def test_live_fetch_reports_access_restriction_and_errors():
    cfg = _cfg("https://ok.example/a")
    hosts = allowed_hosts([cfg])
    r = fetch_live(cfg, hosts, _client(lambda req: httpx.Response(403)), check_public=False)
    assert r.status == FetchStatus.blocked
    r = fetch_live(cfg, hosts, _client(lambda req: httpx.Response(500)), check_public=False)
    assert r.status == FetchStatus.fetch_error
    def boom(req):
        raise httpx.ConnectTimeout("t")
    r = fetch_live(cfg, hosts, _client(boom), check_public=False)
    assert r.status == FetchStatus.fetch_error and r.error.startswith("network")


def test_live_fetch_rejects_non_https_and_unlisted():
    cfg = _cfg("http://ok.example/a")
    r = fetch_live(cfg, {"ok.example"}, _client(lambda req: httpx.Response(200)), check_public=False)
    assert r.status == FetchStatus.blocked


def test_live_fetch_ok_and_not_modified():
    cfg = _cfg("https://ok.example/a")
    hosts = allowed_hosts([cfg])
    ok = fetch_live(cfg, hosts, _client(lambda req: httpx.Response(
        200, headers={"content-type": "text/html", "etag": "W/1"}, content=b"<html></html>")), check_public=False)
    assert ok.status == FetchStatus.ok and ok.document.etag == "W/1"
    nm = fetch_live(cfg, hosts, _client(lambda req: httpx.Response(304)), etag="W/1", check_public=False)
    assert nm.status == FetchStatus.unchanged
