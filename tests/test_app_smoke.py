from pathlib import Path

from streamlit.testing.v1 import AppTest

APP = str(Path(__file__).resolve().parent.parent / "app.py")


def _click(at, label):
    next(b for b in at.button if b.label == label).click().run()


def _app(monkeypatch, data_dir):
    monkeypatch.setenv("MEETINGPREP_MODE", "fixture")
    monkeypatch.setenv("MEETINGPREP_DATA_DIR", str(data_dir))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    return at


def test_fixture_banner_brief_evidence_and_follow_up(monkeypatch, ingested):
    settings, _ = ingested
    at = _app(monkeypatch, settings.data_dir)
    assert not at.exception
    assert "SYNTHETIC FIXTURE MODE" in at.warning[0].value
    _click(at, "Prepare briefing")
    assert not at.exception
    md = " ".join(m.value for m in at.markdown)
    assert "30 MW" in md and "Internal fixture reference" in " ".join(c.value for c in at.caption)
    assert any("Recent developments" in h.value for h in at.subheader)
    next(t for t in at.text_input if t.label == "Question").input("What was its position on smaller assets?")
    _click(at, "Ask")
    assert not at.exception
    assert "smaller assets" in " ".join(m.value for m in at.markdown)


def test_empty_store_shows_no_corpus(monkeypatch, tmp_path):
    at = _app(monkeypatch, tmp_path)
    _click(at, "Prepare briefing")
    assert not at.exception
    assert any("no_corpus" in w.value for w in at.warning)
