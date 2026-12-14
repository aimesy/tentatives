"""The public archive counters and the viewer must describe the same records."""

import importlib.util
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq


def test_live_uses_calendar_days_and_distinct_permanent_ids(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("stats", Path(__file__).resolve().parents[2] / "update-readme.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(module, "archive_file_stats", lambda: (4, 6000))
    data = tmp_path / "example"
    data.mkdir()
    rec = {"ruling_id": "a", "source_sha256": "source", "hearing_date": "1990-01-01"}
    pq.write_table(pa.Table.from_pylist([rec, rec]), data / "rulings.parquet")
    pq.write_table(pa.Table.from_pylist([
        dict(rec, ruling_id="b", hearing_date="2099-01-01"),
        dict(rec, ruling_id="c", hearing_date="2025-04-09"),
    ]), data / "rulings-002.parquet")
    calendar = {"source": {"a": {"hearing_date": "2025-04-03"}, "b": {"hearing_date": None}}}
    (data / "_calendar.json").write_text(json.dumps(calendar))
    stats = module.live_stats()
    assert stats["rulings"] == 3
    assert stats["source_documents"] == 1 and stats["parsed_counties"] == 1
    assert stats["first_hearing_date"] == "2025-04-03"
    assert stats["latest_hearing_date"] == "2025-04-09"
