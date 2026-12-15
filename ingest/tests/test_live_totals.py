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
    pending = dict(rec, full_text="Calendar notes are not yet available. Check back for updated notes.")
    pq.write_table(pa.Table.from_pylist([pending, pending]), data / "rulings.parquet")
    pq.write_table(pa.Table.from_pylist([
        dict(rec, ruling_id="b", hearing_date="2099-01-01", outcome_text="No tentative ruling."),
        dict(rec, ruling_id="c", hearing_date="2025-04-09", outcome_text="Motion granted."),
    ]), data / "rulings-002.parquet")
    calendar = {"source": {"a": {"hearing_date": "2025-04-03"}, "b": {"hearing_date": None}}}
    (data / "_calendar.json").write_text(json.dumps(calendar))
    coverage = {}
    stats = module.live_stats(coverage)
    assert stats["rulings"] == 3
    assert stats["pending"] == stats["no_tentative"] == stats["published"] == 1
    readme = "Intro\n## Parsed Date Coverage\n\n<details>stale</details>\n\n## End\nNotes."
    updated = module.with_coverage(readme, coverage)
    assert "Example - 1 rulings across 1 source hashes</summary>" in updated
    assert "| 2025-04-09 | 2025-04-09 | 1 |" in updated
    assert "stale" not in updated and updated.endswith("## End\nNotes.")
    assert module.with_coverage(updated, coverage) == updated
    assert module.with_coverage("Intro", coverage) == "Intro"
    assert module.coverage_cell("Civil | <test>") == "Civil &#124; &lt;test&gt;"
    rendered = module.render_live_table(stats)
    # amyc.us reads the figure by this exact label.
    assert "| Parsed rulings | 1 |" in rendered
    assert "| Explicit no-tentative notices | 1 |" in rendered
    assert "| Pending calendar notices | 1 |" in rendered
    assert "| Total viewer records | 3 |" in rendered
    assert stats["source_documents"] == 1 and stats["parsed_counties"] == 1
    assert stats["first_hearing_date"] == "2025-04-03"
    assert stats["latest_hearing_date"] == "2025-04-09"


def test_no_tentative_is_an_explicit_disposition():
    from ingest.build_viewer_data import record_status, summary_row

    for text in ("No tentative ruling. Appearances requested.",
                 "There is no written tentative ruling at this time.",
                 "Adjudication\nThere is no written tentative ruling.",
                 "NO TENTATIVE.", "No tentative ruling will issue."):
        item = summary_row({"outcome_text": text}, "example")
        assert item["status"] == "no_tentative" and item["outcome_text"] == " ".join(text.split())
    for text in ("If no tentative ruling is posted, appear.",
                 "No tentative ruling was posted last week. Motion granted.",
                 "The motion is denied. There is no tentative ruling on costs.",
                 "The court has no ruling on fees."):
        assert record_status({"outcome_text": text}) == "published"
