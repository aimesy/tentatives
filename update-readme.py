#!/usr/bin/env python3
"""Refresh the README LIVE block from normalized tentative-ruling data."""

from __future__ import annotations

import html
import importlib.util
import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

import pyarrow.parquet as pq

from ingest.build_viewer_data import TEXT_FIELDS, record_status
from ingest.rulings_store import county_num_rows, county_parquet_paths, county_schema, read_county_table


HERE = Path(__file__).parent
README = HERE / "README.md"
LIVE = HERE / "LIVE.md"
DATA_DIR = HERE / "data"
ARCHIVE_DIR = HERE / "archive"

LIVE_START = "<!-- tentatives-live:start -->"
LIVE_END = "<!-- tentatives-live:end -->"


def refresh_site_counties() -> None:
    script = HERE / "update-site-counties.py"
    spec = importlib.util.spec_from_file_location("update_site_counties", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main()


def fmt_int(value: int) -> str:
    return f"{value:,}"


def fmt_mb(value: int) -> str:
    return f"{value / (1024 * 1024):,.0f}"


def tracked_archive_sizes() -> dict[str, int] | None:
    """Archive file sizes at HEAD, in a sparse checkout.

    A sparse checkout (the courtproj harvest) holds only part of archive/ on
    disk, so counting files on disk would shrink the LIVE table. Its clone has
    no blobs either, and `git ls-tree -l` would fetch every one of them to read
    its size, so the sizes come from GitHub's tree API, one county subtree at a
    time (GITHUB_TOKEN for a private repository). Returns None for a full
    checkout, where the files on disk are the archive.
    """
    try:
        sparse = subprocess.run(
            ["git", "config", "--bool", "core.sparseCheckout"],
            cwd=HERE, capture_output=True, text=True, check=False,
        )
    except FileNotFoundError:
        return None
    if sparse.stdout.strip().lower() != "true":
        return None
    remote = subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=HERE, capture_output=True, text=True, check=True,
    ).stdout.strip()
    repo = remote.split("github.com/", 1)[1].removesuffix(".git").strip("/")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "tentatives-update-readme"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"

    def tree(sha: str, recursive: bool) -> dict:
        url = f"https://api.github.com/repos/{repo}/git/trees/{sha}" + ("?recursive=1" if recursive else "")
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as response:
            return json.load(response)

    def walk(sha: str, prefix: str, sizes: dict[str, int]) -> None:
        try:
            listing = tree(sha, recursive=True)
        except urllib.error.HTTPError as err:
            # GitHub answers 500 when a recursive listing of a large subtree
            # times out (2026-11-18, every harvest); list it level by level.
            if err.code < 500:
                raise
            listing = {"truncated": True}
        if not listing.get("truncated"):
            for entry in listing["tree"]:
                if entry["type"] == "blob":
                    sizes[f"{prefix}/{entry['path']}"] = int(entry["size"])
            return
        for entry in tree(sha, recursive=False)["tree"]:
            if entry["type"] == "blob":
                sizes[f"{prefix}/{entry['path']}"] = int(entry["size"])
            elif entry["type"] == "tree":
                walk(entry["sha"], f"{prefix}/{entry['path']}", sizes)

    sizes: dict[str, int] = {}
    # Tree objects are in the clone, so listing the county subtrees is local.
    listing = subprocess.run(
        ["git", "ls-tree", "HEAD", "archive/"], cwd=HERE, capture_output=True, text=True, check=True,
    ).stdout
    for line in listing.splitlines():
        meta, path = line.split("	", 1)
        kind, sha = meta.split()[1:3]
        if kind == "tree":
            walk(sha, path, sizes)
    return sizes


def archive_file_stats() -> tuple[int, int]:
    count = 0
    size = 0
    tracked = tracked_archive_sizes()
    if tracked is not None:
        # Files written since HEAD (new captures, slices, OCR sidecars) count
        # from disk, the rest from the tree, as a full checkout would see them.
        files = dict(tracked)
        if ARCHIVE_DIR.exists():
            for path in ARCHIVE_DIR.rglob("*"):
                if path.is_file():
                    files[path.relative_to(HERE).as_posix()] = path.stat().st_size
        for rel, length in files.items():
            if PurePosixPath(rel).suffix.lower() in {".ndjson", ".json"}:
                continue
            count += 1
            size += length
        return count, size
    if not ARCHIVE_DIR.exists():
        return count, size
    for path in ARCHIVE_DIR.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() in {".ndjson", ".json"}:
            continue
        count += 1
        size += path.stat().st_size
    return count, size


def notice_statuses(directory: Path) -> dict[str, str]:
    """Read only small batches. A daily import can precede the summary rebuild."""
    found = {}
    for path in county_parquet_paths(directory):
        source = pq.ParquetFile(path)
        keys = source.schema_arrow.names
        columns = [field for field in ("ruling_id", "status", *TEXT_FIELDS) if field in keys]
        if "ruling_id" not in columns or len(columns) < 2:
            continue
        for batch in source.iter_batches(batch_size=256, columns=columns):
            for row in batch.to_pylist():
                status = record_status(row)
                if status != "published":
                    found[row["ruling_id"]] = status
    return found


def coverage_cell(value: object) -> str:
    text = " ".join(str(value or "Unspecified").split())
    return html.escape(text, quote=False).replace("|", "&#124;")


def render_coverage(counties: dict) -> str:
    """The project homepage reads the summary lines, including during sparse checkouts."""
    parts = []
    for slug, county in sorted(counties.items()):
        # Keep the geographic name here. amyc.us derives the viewer slug
        # from this name (the viewer label can also include a court division).
        label = " ".join(word.capitalize() for word in slug.split("-"))
        count = sum(row["rows"] for row in county["groups"].values())
        sources = len(county["sources"])
        parts.extend([
            "<details>",
            f"<summary>{label} - {fmt_int(count)} rulings across {fmt_int(sources)} source hashes</summary>",
            "",
            "| Division | Department | First hearing date | Last hearing date | Rows |",
            "|---|---:|---:|---:|---:|",
        ])
        for (division, dept), row in sorted(county["groups"].items()):
            first = row["first"] or "—"
            last = row["last"] or "—"
            parts.append(f"| {division} | {dept} | {first} | {last} | {fmt_int(row['rows'])} |")
        parts.extend(["", "</details>", ""])
    return "\n".join(parts)


def with_coverage(content: str, counties: dict) -> str:
    # Replace only the generated details, preserving the manual sections.
    heading = "## Parsed Date Coverage\n"
    if heading not in content or not counties:
        return content
    head, rest = content.split(heading, 1)
    section, sep, tail = rest.partition("\n## ")
    first, last = section.find("<details>"), section.rfind("</details>")
    if first < 0 or last < first:
        return content
    prefix = section[:first].replace(
        "This section reflects normalized rows in `data/<county>/rulings.parquet`.",
        "Counts include each published ruling once across all `data/<county>/rulings*.parquet` files. "
        "Pending and no-tentative notices are listed separately above.",
    )
    suffix = section[last + len("</details>"):]
    return head + heading + prefix + render_coverage(counties).rstrip() + suffix + sep + tail


def live_stats(coverage: dict | None = None) -> dict[str, int | str]:
    rulings = 0
    pending = 0
    no_tentative = 0
    source_hashes: set[str] = set()
    first_dates: list[str] = []
    latest_dates: list[str] = []
    parsed_counties = 0

    for path in sorted(DATA_DIR.glob("*/rulings.parquet")):
        parsed_counties += 1
        sources: set[str] = set()
        groups: dict[tuple[str, str], dict] = {}
        if coverage is not None:
            coverage[path.parent.name] = {"sources": sources, "groups": groups}
        schema = county_schema(path.parent)
        columns = [name for name in ("ruling_id", "source_sha256", "hearing_date", "division", "dept") if name in schema.names]
        if not columns:
            count = county_num_rows(path.parent)
            rulings += count
            groups[("Unspecified", "Unspecified")] = {"rows": count, "first": None, "last": None}
            continue
        table = read_county_table(path.parent, columns=columns)
        notices = notice_statuses(path.parent)
        calendar_file = path.parent / "_calendar.json"
        calendars = json.loads(calendar_file.read_bytes()) if calendar_file.exists() else {}
        seen = set()
        dates = []
        for record in table.to_pylist():
            source = record.get("source_sha256")
            rid = record.get("ruling_id")
            if source:
                source_hashes.add(source)
                sources.add(source)
            # Multiple references to an identical record in one court PDF
            # have one permanent link in the viewer.
            if rid and rid in seen:
                continue
            if rid:
                seen.add(rid)
            rulings += 1
            if notices.get(rid) == "pending":
                pending += 1
            elif notices.get(rid) == "no_tentative":
                no_tentative += 1
            fields = calendars.get(source, {}).get(rid, {})
            day = fields.get("hearing_date", record.get("hearing_date"))
            if day:
                dates.append(str(day))
            if coverage is not None and notices.get(rid) not in ("pending", "no_tentative"):
                key = (coverage_cell(record.get("division")), coverage_cell(record.get("dept")))
                row = groups.setdefault(key, {"rows": 0, "first": None, "last": None})
                row["rows"] += 1
                if day:
                    row["first"] = min(row["first"] or str(day), str(day))
                    row["last"] = max(row["last"] or str(day), str(day))
        if dates:
            first_dates.append(min(dates))
            latest_dates.append(max(dates))

    archive_docs, archive_bytes = archive_file_stats()
    return {
        "rulings": rulings,
        "pending": pending,
        "no_tentative": no_tentative,
        "published": rulings - pending - no_tentative,
        "parsed_counties": parsed_counties,
        "source_documents": len(source_hashes) or archive_docs,
        "archive_documents": archive_docs,
        "archive_bytes": archive_bytes,
        "first_hearing_date": min(first_dates) if first_dates else "n/a",
        "latest_hearing_date": max(latest_dates) if latest_dates else "n/a",
    }


def render_live_table(stats: dict[str, int | str]) -> str:
    return f"""\
## LIVE

| Metric | Count |
|---|---:|
| Parsed rulings | {fmt_int(int(stats["published"]))} |
| Explicit no-tentative notices | {fmt_int(int(stats["no_tentative"]))} |
| Pending calendar notices | {fmt_int(int(stats["pending"]))} |
| Total viewer records | {fmt_int(int(stats["rulings"]))} |
| Parsed counties | {fmt_int(int(stats["parsed_counties"]))} |
| Source documents | {fmt_int(int(stats["source_documents"]))} |
| Archived files | {fmt_int(int(stats["archive_documents"]))} |
| Archive size | {fmt_mb(int(stats["archive_bytes"]))} MB |
| Hearing-date coverage | {stats["first_hearing_date"]} to {stats["latest_hearing_date"]} |

Parsed rulings include published calendar notes. The two notice counts are separate.

Generated by `update-readme.py` from the county Parquet tables, calendar indexes and `archive/`.
Refresh with `python update-readme.py`.
"""


def with_live_block(content: str, block: str) -> str:
    wrapped = f"{LIVE_START}\n{block.rstrip()}\n{LIVE_END}\n"
    start = content.find(LIVE_START)
    end = content.find(LIVE_END)
    if start != -1 and end != -1 and end > start:
        tail_start = end + len(LIVE_END)
        return content[:start] + wrapped + "\n" + content[tail_start:].lstrip("\n")

    first_break = content.find("\n\n")
    if first_break != -1:
        return content[: first_break + 2] + wrapped + "\n" + content[first_break + 2 :]
    return wrapped + "\n" + content


def main() -> None:
    refresh_site_counties()
    coverage = {}
    stats = live_stats(coverage)
    block = render_live_table(stats)
    LIVE.write_text(block, encoding="utf-8")
    README.write_text(
        with_coverage(with_live_block(README.read_text(encoding="utf-8"), block), coverage),
        encoding="utf-8",
    )
    print("Updated README.md and LIVE.md")


if __name__ == "__main__":
    main()
