"""Slice each ruling out of its source PDF and store under archive/<county>/rulings/.

For every row in data/<county>/rulings.parquet we open the archive PDF at
archive/<county>/<two-hex>/<source_sha256>.pdf, copy pages page_start..page_end
into a fresh PDF, and write it to:

    archive/<county>/rulings/<two-hex>/<ruling_id>.pdf

where <two-hex> is the first two characters of ruling_id (matches the existing
content-addressed layout used for source PDFs). pikepdf is used because it
reliably keeps font subsets and produces materially smaller per-page outputs
than pypdf for the multi-page court PDFs in this repo.

The script is idempotent: a slice is rewritten only if it doesn't already exist
or `--force` is passed.

    python -m ingest.slice_rulings                     # slice every county
    python -m ingest.slice_rulings --county el-dorado  # one county only
    python -m ingest.slice_rulings --force             # rewrite every slice
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import pikepdf
import pyarrow.parquet as pq

from ingest.build_viewer_data import apply_calendar, calendar_for_rows
from ingest.rulings_store import read_county_table
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

REPO = Path(__file__).parent.parent
ARCHIVE = REPO / "archive"
DATA = REPO / "data"


@lru_cache(maxsize=1)
def sparse_tracked_paths() -> frozenset[str]:
    """Return tracked archive paths omitted by a sparse checkout."""
    sparse = subprocess.run(
        ["git", "config", "--bool", "core.sparseCheckout"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    if sparse.stdout.strip().lower() != "true":
        return frozenset()
    result = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "HEAD", "--", "archive"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    return frozenset(result.stdout.splitlines())


def exists_or_sparse_tracked(path: Path) -> bool:
    if path.exists():
        return True
    try:
        relative = path.relative_to(REPO).as_posix()
    except ValueError:
        return False
    return relative in sparse_tracked_paths()


def source_pdf_path(county: str, source_sha: str) -> Path:
    return ARCHIVE / county / source_sha[:2] / f"{source_sha}.pdf"


def source_docx_path(county: str, source_sha: str) -> Path:
    return ARCHIVE / county / source_sha[:2] / f"{source_sha}.docx"


def slice_path(county: str, ruling_id: str) -> Path:
    return ARCHIVE / county / "rulings" / ruling_id[:2] / f"{ruling_id}.pdf"


def slice_ruling(
    source: Path,
    out: Path,
    page_start: int,
    page_end: int,
) -> int:
    """Write the page_start..page_end (1-indexed, inclusive) range of `source`
    into `out`. Returns the size of the written file.
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    with pikepdf.open(str(source)) as pdf:
        total = len(pdf.pages)
        # Clamp page range to actual pages; parsers can occasionally over-shoot.
        start = max(1, min(page_start, total))
        end = max(start, min(page_end, total))
        new = pikepdf.Pdf.new()
        for i in range(start - 1, end):
            new.pages.append(pdf.pages[i])
        new.remove_unreferenced_resources()
        buffer = BytesIO()
        new.save(
            buffer,
            compress_streams=True,
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
            deterministic_id=True,
        )
    out.write_bytes(buffer.getvalue())
    return out.stat().st_size


def write_text_ruling_pdf(row: dict, out: Path) -> int:
    """Write a simple derived PDF for a ruling parsed from a non-PDF source."""
    out.parent.mkdir(parents=True, exist_ok=True)
    styles = getSampleStyleSheet()
    title_style = styles["Heading2"]
    meta_style = styles["BodyText"]
    meta_style.fontName = "Helvetica"
    meta_style.fontSize = 9
    meta_style.leading = 11
    body_style = styles["BodyText"]
    body_style.fontName = "Helvetica"
    body_style.fontSize = 9
    body_style.leading = 11

    case_number = row.get("case_number") or "Unspecified case"
    case_title = row.get("case_title") or ""
    title = " ".join(str(part).strip() for part in (case_number, case_title) if part)
    if not title:
        title = "Tentative ruling"

    meta = []
    for label, key in (
        ("County", "county"),
        ("Division", "division"),
        ("Department", "dept"),
        ("Hearing date", "hearing_date"),
        ("Motion", "motion_type"),
        ("Source URL", "source_url"),
        ("Source SHA-256", "source_sha256"),
    ):
        value = row.get(key)
        if value:
            meta.append(f"{label}: {value}")

    text = row.get("full_text") or row.get("outcome_text") or ""
    paragraphs = [line.strip() for line in str(text).splitlines()]
    story = [Paragraph(escape(title), title_style), Spacer(1, 0.12 * inch)]
    for line in meta:
        story.append(Paragraph(escape(line), meta_style))
    story.append(Spacer(1, 0.18 * inch))
    for line in paragraphs:
        story.append(Paragraph(escape(line) if line else "&nbsp;", body_style))

    doc = SimpleDocTemplate(
        str(out),
        pagesize=letter,
        leftMargin=0.72 * inch,
        rightMargin=0.72 * inch,
        topMargin=0.72 * inch,
        bottomMargin=0.72 * inch,
    )
    doc.build(story)
    return out.stat().st_size


def corrected_header(row: dict, calendars: dict) -> dict:
    """Use the index's calendar fields without altering the source or body."""
    result = row.copy()
    apply_calendar(result, row, calendars)
    return result


def process_county(county: str, *, force: bool, refresh_headers: bool = False) -> tuple[int, int, int]:
    """Slice every ruling for `county`. Returns (made, skipped, missing_source)."""
    parquet_path = DATA / county / "rulings.parquet"
    if not parquet_path.exists():
        return 0, 0, 0
    table = read_county_table(parquet_path.parent)
    rows = table.to_pylist()
    calendars = None
    made = skipped = missing_source = 0
    for row in rows:
        ruling_id = row["ruling_id"]
        source_sha = row["source_sha256"]
        page_start = row["page_start"]
        page_end = row["page_end"]
        if not (ruling_id and source_sha):
            continue
        out = slice_path(county, ruling_id)
        if refresh_headers:
            # This mode only refreshes derived page-capture PDFs. Never
            # regenerate a court-supplied slice as a text stand-in.
            html = ARCHIVE / county / "pages" / source_sha[:2] / f"{source_sha}.html"
            if not exists_or_sparse_tracked(html) or exists_or_sparse_tracked(source_pdf_path(county, source_sha)):
                skipped += 1
                continue
            if calendars is None:
                calendars = calendar_for_rows(parquet_path.parent, rows)
            result = corrected_header(row, calendars)
            if "original_dept" in result or "original_hearing_date" in result:
                write_text_ruling_pdf(result, out)
                made += 1
            else:
                skipped += 1
            continue
        if exists_or_sparse_tracked(out) and not force:
            skipped += 1
            continue
        source = source_pdf_path(county, source_sha)
        if not source.exists():
            docx_source = source_docx_path(county, source_sha)
            if docx_source.exists():
                write_text_ruling_pdf(row, out)
                made += 1
                continue
            if exists_or_sparse_tracked(source):
                # A sparse checkout omits the source PDF; leave the slice for
                # a checkout that has it rather than writing a text stand-in.
                missing_source += 1
                continue
            # Page-capture rows have no source PDF/DOCX to slice, but the
            # viewer still expects a per-ruling PDF target.
            if calendars is None:
                calendars = calendar_for_rows(parquet_path.parent, rows)
            write_text_ruling_pdf(corrected_header(row, calendars), out)
            made += 1
            continue
        if not (page_start and page_end):
            missing_source += 1
            continue
        try:
            slice_ruling(source, out, int(page_start), int(page_end))
            made += 1
        except Exception as e:
            print(
                f"  WARN {county}/{ruling_id}: {e}",
                file=sys.stderr,
            )
    print(
        f"{county}: {made} sliced, {skipped} already present, "
        f"{missing_source} source PDF/DOCX missing (probably HTML page captures)"
    )
    return made, skipped, missing_source


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--county", help="Process only this county slug")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rewrite slices even when an existing file is present",
    )
    parser.add_argument(
        "--refresh-headers",
        action="store_true",
        help="Only rebuild HTML-derived PDFs with corrected calendar dates or departments",
    )
    args = parser.parse_args(argv)
    if args.force and args.refresh_headers:
        parser.error("choose either --force or --refresh-headers")

    counties = (
        [args.county]
        if args.county
        else [d.name for d in DATA.iterdir() if d.is_dir() and (d / "rulings.parquet").exists()]
    )
    total_made = 0
    for c in sorted(counties):
        made, _, _ = process_county(c, force=args.force, refresh_headers=args.refresh_headers)
        total_made += made
    print(f"\nTotal new slices: {total_made}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
