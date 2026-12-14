"""Build county indexes and individual text records without changing source Parquet.

visibility: non-public:private
The data Worker exposes summary.json and one /rulings/<id>.json record.
The private source tables are never public routes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date, datetime
from pathlib import Path

import pyarrow.parquet as pq

from ingest.rulings_store import county_digest, read_county_table

ROOT = Path(__file__).resolve().parents[1]
VERSION = 5
ID = re.compile(r"^[0-9a-f]{32}$")
COUNTY = re.compile(r"^[a-z0-9-]+$")
TEXT_FIELDS = ("outcome_text", "body_text", "full_text")
SUMMARY_FIELDS = (
    "ruling_id", "county", "division", "dept", "judge", "judge_name",
    "hearing_date", "ruling_index", "case_number", "case_title", "motion_type",
    "outcome", "conditional", "continued_to", "page_start", "page_end",
    "source_url", "ingest_ts", "status", "previous_version_id",
)
PENDING = re.compile(r"calendar\s+notes\s+are\s+not\s+yet\s+available[\s\S]*check\s+back\s+for\s+updated\s+notes", re.I)
# Limit this label to the opening disposition. General directions such as
# "if no tentative ruling is posted" also occur above actual decisions.
NO_TENTATIVE = re.compile(
    r"^[\s*•:–—-]*(?:(?:adjudication|hearing required|mandatory settlement conference)"
    r"[\s.:–—-]+)?(?:(?:there (?:is|are)|the court has)\s+)?"
    r"no\s+(?:written\s+)?tentative(?:\s+(?:rulings?|decisions?|opinions?))?"
    r"(?=\s*(?:$|[.:;,!–—*-]|\b(?:(?:(?:will be|is) )?(?:issued|posted)|will issue|"
    r"at this time|on the merits|on (?:this matter|these matters))\b))",
    re.I,
)
LABEL_LIMITS = {"case_title": 512, "motion_type": 256}
# Amy, 2026-10-07: the index carries each ruling's disposition and its opening
# lines, so the list and search work without opening rulings; the complete
# text stays in the metered per-ruling record.
OUTCOME_EXCERPT = 600
OPENING_EXCERPT = 300


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"unsupported viewer value {type(value).__name__}")


def encode(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=json_default) + "\n").encode("utf-8")


def write(path: Path, value) -> dict:
    payload = encode(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_bytes() != payload:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_bytes(payload)
        temporary.replace(path)
    return {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


def clip(value, limit: int) -> str:
    """Whitespace collapsed, cut at a word boundary within limit, marked with an ellipsis."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    return text[: cut if cut > limit // 2 else limit].rstrip() + "\u2026"


def record_status(row: dict) -> str:
    """Distinguish a court's placeholder from a published ruling or note."""
    preview = next((str(row.get(key) or "") for key in TEXT_FIELDS if row.get(key)), "")
    if row.get("status") == "pending" or PENDING.search(preview):
        return "pending"
    opening = " ".join(preview[:320].split())
    if row.get("status") == "no_tentative" or NO_TENTATIVE.match(opening):
        return "no_tentative"
    return "published"


def summary_row(row: dict, county: str) -> dict:
    result = {key: row[key] for key in SUMMARY_FIELDS if key in row}
    result["county"] = county
    # Some legacy parsers put pages of ruling text in a title or motion field.
    # Do not leak that text through a metadata label, or publish a clipped
    # quotation as if it were a title. Detail records retain the originals.
    for key, maximum in LABEL_LIMITS.items():
        if isinstance(result.get(key), str) and len(result[key]) > maximum:
            result[key] = ""
    # Preserve the viewer's pending-note classification without releasing notes.
    result["status"] = record_status(row)
    if result["status"] != "pending":
        outcome = clip(row.get("outcome_text"), OUTCOME_EXCERPT)
        opening = clip(row.get("body_text") or row.get("full_text"), OPENING_EXCERPT)
        # The viewer's list and search already read these names; the detail
        # view replaces them with the complete record when a ruling opens.
        if outcome:
            result["outcome_text"] = outcome
        if opening:
            result["body_text"] = opening
    return result


CALENDAR_FILE = "_calendar.json"
LINK_FILE = "_former_links.json"


def link_digest(directory: Path) -> str | None:
    path = directory / LINK_FILE
    return digest(path) if path.is_file() else None


def link_fields(fields: dict, current: set[str]) -> dict:
    """Copy only public calendar references. A retired link may have several targets."""
    result = {}
    prior = []
    for entry in fields.get("former_links", []):
        old = entry["ruling_id"]
        dept = entry["dept"]
        index = entry["ruling_index"]
        day = entry["hearing_date"]
        if not ID.fullmatch(old) or old in current or type(index) is not int or index < 1:
            raise ValueError("invalid retired ruling link")
        if dept is not None and not re.fullmatch(r"[\w .-]{0,40}", dept):
            raise ValueError("invalid retired department")
        prior.append(dict(ruling_id=old, dept=dept, ruling_index=index,
                          hearing_date=date.fromisoformat(day).isoformat() if day else None))
    if prior:
        result["former_links"] = prior
    if "index_reference" in fields:
        ref = fields["index_reference"]
        if (ref["reason"] not in {"different", "index_only"}
                or not re.fullmatch(r"[A-Z0-9/ -]{4,90}", ref["case_number"])
                or type(ref["page"]) is not int or ref["page"] < 1):
            raise ValueError("invalid calendar index reference")
        result["index_reference"] = {k: ref[k] for k in ("case_number", "page", "reason")}
    return result


def calendar_digest(directory: Path) -> str | None:
    path = directory / CALENDAR_FILE
    return digest(path) if path.is_file() else None


def apply_calendar(result: dict, row: dict, calendars: dict) -> None:
    """Allow only the approved index fields, bound to both source and ruling."""
    source = str(row.get("source_sha256") or "")
    fields = calendars.get(source, {}).get(row["ruling_id"], {})
    if not fields:
        return
    if fields.get("judge") and not (result.get("judge") or result.get("judge_name")):
        judge = fields["judge"]
        basis = fields["judge_source"]
        if not (0 < len(judge) <= 80 and 0 < len(basis) <= 64) or "\n" in judge + basis:
            raise ValueError("invalid calendar officer")
        result.update(judge=judge, judge_source=basis)
    if "hearing_date" in fields:
        day = fields["hearing_date"]
        if day is not None:
            day = date.fromisoformat(day).isoformat()
        source_label = fields["date_source"]
        if source_label not in {"Calendar heading", "Undated calendar"}:
            raise ValueError("invalid calendar date source")
        if day != str(result.get("hearing_date")):
            result["original_hearing_date"] = result.get("hearing_date")
            result.update(hearing_date=day, date_source=source_label)
    if "dept" in fields and fields["dept"] != result.get("dept"):
        napa_letter = row.get("county") == "napa" and re.fullmatch(r"[A-Z]", fields["dept"])
        if not napa_letter and not re.fullmatch(r"(?:SM Dept )?\d{1,4}", fields["dept"]):
            raise ValueError("invalid calendar department")
        result["original_dept"] = result.get("dept")
        result["dept"] = fields["dept"]


def calendar_for_rows(directory: Path, rows: list[dict], *, refresh_calendar: bool = False) -> dict:
    """Share the same private observations between derived PDFs and the index."""
    calendar_path = directory / CALENDAR_FILE
    calendars = json.loads(calendar_path.read_bytes()) if calendar_path.exists() else {}
    archive = directory.parent.parent / "archive" / directory.name
    # Daily harvests have the county sources. The lightweight deploy only
    # has data/ and can rebuild against the same private observations.
    if archive.is_dir():
        from ingest.viewer_metadata import refresh

        calendars = refresh(archive, rows, calendars, force=refresh_calendar)
        if calendars or calendar_path.exists():
            write(calendar_path, calendars)
    return calendars


def ready(source: Path, *, verify_outputs: bool = True) -> bool:
    manifest_path = source.parent / "_viewer.json"
    if not manifest_path.exists():
        return False
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("version") != VERSION or manifest.get("source_sha256") != county_digest(source.parent):
        return False
    if manifest.get("calendar_sha256") != calendar_digest(source.parent):
        return False
    if manifest.get("links_sha256") != link_digest(source.parent):
        return False
    for relative, expected in manifest.get("outputs", {}).items():
        path = source.parent / relative
        if not path.is_file() or path.stat().st_size != expected["bytes"]:
            return False
        if verify_outputs and digest(path) != expected["sha256"]:
            return False
    return "summary.json" in manifest.get("outputs", {})


def build_county(source: Path, *, refresh_calendar: bool = False) -> int:
    county = source.parent.name
    if not COUNTY.fullmatch(county):
        raise ValueError(f"invalid county directory: {county}")
    if not refresh_calendar and ready(source):
        return 0
    rows = read_county_table(source.parent).to_pylist()
    calendars = calendar_for_rows(source.parent, rows, refresh_calendar=refresh_calendar)
    calendar_path = source.parent / CALENDAR_FILE
    link_path = source.parent / LINK_FILE
    links = {}
    if link_path.exists():
        entries = json.loads(link_path.read_bytes())
        current = {r["ruling_id"] for r in rows}
        if not entries.keys() <= current:
            raise ValueError(f"missing target of a former link in {county}")
        links = {key: link_fields(value, current) for key, value in entries.items()}
    summaries = []
    records: dict[str, dict] = {}
    for row in rows:
        ruling_id = str(row.get("ruling_id") or "")
        if not ID.fullmatch(ruling_id):
            raise ValueError(f"invalid ruling_id in {county}")
        summary = summary_row(row, county)
        apply_calendar(summary, row, calendars)
        if ruling_id in links:
            summary.update(links[ruling_id])
        summaries.append(summary)
        record = {
            "ruling_id": ruling_id, "county": county,
            "case_title": row.get("case_title") or "", "motion_type": row.get("motion_type") or "",
            **{key: row.get(key) or "" for key in TEXT_FIELDS},
        }
        # The existing corpus has a recapture with identical text and distinct
        # page/timestamp metadata. Preserve both summary rows, and share text.
        if ruling_id in records and records[ruling_id] != record:
            raise ValueError(f"conflicting text for duplicate ruling_id in {county}")
        records[ruling_id] = record
    outputs = {}
    for ruling_id, row in sorted(records.items()):
        relative = f"ruling-text/{ruling_id[:2]}/{ruling_id}.json"
        outputs[relative] = write(source.parent / relative, row)
    # Publish the index last. Existing indexes and all source files stay intact
    # if any earlier write fails; Git commits expose a complete snapshot.
    outputs["summary.json"] = write(source.parent / "summary.json", summaries)
    write(source.parent / "_viewer.json", {
        "version": VERSION, "visibility": "non-public:private",
        "source_sha256": county_digest(source.parent), "rows": len(summaries), "outputs": outputs,
        **({"calendar_sha256": calendar_digest(source.parent)} if calendar_path.exists() else {}),
        **({"links_sha256": link_digest(source.parent)} if link_path.exists() else {}),
    })
    return len(summaries)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--county")
    parser.add_argument("--check", action="store_true", help="Verify every source has matching, complete viewer outputs")
    parser.add_argument("--refresh-calendar", action="store_true", help="Recheck materialized source headings")
    args = parser.parse_args(argv)
    if args.check and args.refresh_calendar:
        parser.error("--check cannot update calendars")
    if args.county and not COUNTY.fullmatch(args.county):
        parser.error("invalid county slug")
    sources = sorted(args.data_dir.glob(f"{args.county or '*'}/rulings.parquet"))
    if not sources:
        parser.error("no source Parquet files found")
    for source in sources:
        if args.check:
            if not ready(source):
                raise RuntimeError(f"missing or stale viewer data for {source.parent.name}")
        else:
            count = build_county(source, refresh_calendar=args.refresh_calendar)
            print(f"{source.parent.name}: {count} viewer records refreshed" if count else f"{source.parent.name}: viewer data current")
    print(f"Verified viewer data for {len(sources)} counties")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
