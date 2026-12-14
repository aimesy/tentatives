"""Stage the v1 → v2 Santa Clara migration, leaving the input checkout intact.

Run from the code repository with a materialized private data checkout:
    python -m ingest.repair_santa_clara SOURCE STAGING --workers 4

The output is an overlay of derived files. Review the diff and apply it
without deleting old extracts or slices. The original checkout's commit
retains all v1 extractions. No captures or court documents are rewritten.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import fields, replace
from datetime import date, datetime
import hashlib
import io
import logging
from pathlib import Path

import pyarrow as pa
import pypdf

from counties.santa_clara import scraper, sections
from ingest.build_viewer_data import build_county, ready, write
from ingest.orchestrate import captures_index
from ingest.rulings_store import read_county_table, write_county_table
from ingest.slice_rulings import slice_ruling
from ingest.viewer_metadata import refresh
from schema import Ruling

COUNTY = "santa-clara"


def typed(row):
    values = {f.name: row[f.name] for f in fields(Ruling)}
    for key in ("hearing_date", "continued_to", "ingest_ts"):
        if isinstance(values[key], str):
            cls = datetime if key == "ingest_ts" else date
            values[key] = cls.fromisoformat(values[key])
    return Ruling(**values)


def extract(task):
    source, capture, old = task
    sha = source.stem
    pdf = source.read_bytes()
    if hashlib.sha256(pdf).hexdigest() != sha:
        raise ValueError(f"source digest mismatch for {sha}")
    ocr = source.parents[1] / "ocr" / sha[:2] / source.name
    reader = pypdf.PdfReader(io.BytesIO(ocr.read_bytes() if ocr.exists() else pdf))
    raw, layout = scraper.extract_pages(reader)
    pages = scraper._strip_repeating_header(raw)
    notes = {}
    aliases = {}
    if old:
        records, aliases = sections.reconcile(
            pages, old, split=scraper._split_after_case, classify=scraper._classify,
            layout=layout, calendar_notes=notes,
        )
    else:
        records = scraper.parse_pages(
            raw, layout, capture["source_url"], sha, capture.get("dept_hint"),
            capture.get("division_hint"), calendar_notes=notes,
        )
        if records:
            when = datetime.fromisoformat(capture["fetched_at"])
            records = [replace(r, ingest_ts=when) for r in records]
    ids = {r.ruling_id for r in records}
    if len(ids) != len(records) or {r.ruling_id for r in old} - ids != aliases.keys():
        raise ValueError(f"unresolved historical link in {sha}")
    if any(not replacements or not set(replacements) <= ids for replacements in aliases.values()):
        raise ValueError(f"invalid link target in {sha}")
    for r in records:
        if not 1 <= r.page_start <= r.page_end <= len(pages):
            raise ValueError(f"page range for {r.ruling_id}")
        span = "\n\n".join(pages[r.page_start - 1:r.page_end])
        if not r.full_text or r.full_text not in span or r.outcome_text not in r.full_text:
            raise ValueError(f"non-verbatim ruling {r.ruling_id}")
        if r.source_sha256 != sha or r.county != COUNTY:
            raise ValueError(f"wrong source for {r.ruling_id}")
    return sha, len(pages), records, aliases, notes


def make_pdf(task):
    source, target, start, end = task
    return slice_ruling(source, target, start, end)


def identity(r):
    return (r.hearing_date, r.dept, r.case_number, "".join(r.full_text.split()))


def migrate(source, stage, workers):
    if source == stage or stage.is_relative_to(source) or (stage.exists() and any(stage.iterdir())):
        raise ValueError("Use a new staging directory outside the archive")
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    archive = source / "archive" / COUNTY
    old_table = read_county_table(source / "data" / COUNTY)
    old = [typed(row) for row in old_table.to_pylist()]
    if not old or any(r.parser_version != "santa-clara-v1" for r in old):
        raise ValueError("This one-time migration starts from the v1 snapshot")
    previous = {r.ruling_id: r for r in old}
    by_source = defaultdict(list)
    for r in old:
        by_source[r.source_sha256].append(r)
    captures = captures_index(archive)
    paths = {p.stem: p for p in archive.glob("??/*.pdf")}
    if by_source.keys() - paths.keys() or captures.keys() - paths.keys():
        raise ValueError("Materialize all Santa Clara PDFs first")
    tasks = [(paths[h], captures[h], by_source.get(h, []))
             for h in [*by_source, *sorted(paths.keys() - by_source.keys())]]
    counts, entries, known = Counter(), [], set()
    references = defaultdict(dict)
    slices = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for sha, n, records, aliases, notes in pool.map(extract, tasks):
            counts.update(sources=1, pages=n, old_links=len(aliases), indexed=int(bool(records)))
            if sha not in by_source:
                unique = [r for r in records if not r.hearing_date or identity(r) not in known]
                counts.update(repeated=len(records) - len(unique), recovered=len(unique))
                records = unique
            for r in records:
                rid = r.ruling_id
                if rid in notes:
                    references[rid]["index_reference"] = notes[rid]
                known.add(identity(r))
                entries.append(r.to_row())
                before = previous.get(rid)
                if before is None or (before.page_start, before.page_end) != (r.page_start, r.page_end):
                    target = stage / "archive" / COUNTY / "rulings" / rid[:2] / f"{rid}.pdf"
                    slices.append((paths[sha], target, r.page_start, r.page_end))
            for former, targets in aliases.items():
                r = previous[former]
                link = dict(ruling_id=former, dept=r.dept, hearing_date=r.hearing_date, ruling_index=r.ruling_index)
                for rid in targets:
                    references[rid].setdefault("former_links", []).append(link)
            if counts["sources"] % 50 == 0:
                print("PDFs read", counts["sources"], "rulings", len(entries), flush=True)
        counts["rulings"] = len(entries)
        counts["slices"] = len(slices)
        print(dict(counts), flush=True)
        if len({r["ruling_id"] for r in entries}) != len(entries):
            raise ValueError("duplicate permanent ID")
        counts["slice_bytes"] = sum(pool.map(make_pdf, slices, chunksize=5))
    target = stage / "data" / COUNTY
    files = write_county_table(pa.Table.from_pylist(entries, schema=old_table.schema), target)
    calendars = refresh(archive, entries, {}, force=True)
    write(target / "_calendar.json", calendars)
    write(target / "_former_links.json", dict(references))
    if build_county(files[0]) != len(entries) or not ready(files[0]):
        raise ValueError("staged viewer verification failed")
    print(dict(counts), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("stage", type=Path)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    migrate(args.source.resolve(), args.stage.resolve(), args.workers)
