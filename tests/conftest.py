import pytest

from src.config import Settings
from src.ingest import refresh


@pytest.fixture
def settings(tmp_path):
    return Settings(mode="fixture", data_dir=tmp_path)


@pytest.fixture
def ingested(settings):
    results = refresh(settings)
    return settings, {r["source_id"]: r for r in results}
