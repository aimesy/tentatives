# Ruling viewer checks

## Reading a ruling

The directory is public. Opening a county starts the existing data session
and pins that visit to one archive commit. Search covers the index, including
the disposition and opening lines. Complete text becomes searchable for
rulings opened during that visit. The PDF and text routes keep their shared
document allowance. A ruling link contains the county and the permanent
32-character ID. Search terms and table filters travel in view links only.

The Judge menu lists judicial officers identified in the ruling, a court
field or a matching calendar heading. For Butte probate, a court filename
that names a judge can supply a surname when its date matches the printed
calendar and the ruling. A source description appears with the
name in the detail view and CSV. Some courts publish only initials, an
unnamed department or a standing roster. Those sources can leave this field
blank. A name in a quotation or an earlier case is insufficient. An
assignment identifies the officer named for the matter and does not establish
authorship. Spelling variants remain as printed. An unresolved conflict
between signatures leaves the name blank.

The viewer, CSV and LIVE count permanent ruling IDs within each county.
Repeated identical entries on different pages of a PDF share one link.
The detail view lists each page and the CSV includes
`additional_source_pages`. The underlying table retains all references.

## Building the indexes

Run from a checkout with the code beside the private data, using the
dependencies in requirements.txt. Normal harvests run both commands.

```sh
python -m ingest.slice_rulings
python -m ingest.build_viewer_data
python -m ingest.build_viewer_data --check
```

For an intentional backfill after changing a calendar parser, materialize
that county's original PDFs, any OCR sidecars and the captured HTML first.
The following example rechecks Sonoma and rebuilds generated PDF headers
for corrected dates and departments.

```sh
python -m ingest.build_viewer_data --county sonoma --refresh-calendar
python -m ingest.slice_rulings --county sonoma --refresh-headers
python -m ingest.build_viewer_data --county sonoma --check
```

* The private `data/<county>/_calendar.json` groups observations by source
  SHA-256 and ruling ID. A checked ruling can have an empty entry. Sparse
  harvests reuse the existing entries. A missing source cannot erase an
  earlier observation. The data-only deployment reads the same file.
* The viewer manifest includes the digest of that file where present.
  Changes invalidate the index. Only the permitted summary fields are
  merged. A corrected date or department retains its original value for
  older links. The Parquet rows, IDs and per-ruling text remain unchanged.
* The header refresh is limited to PDFs generated from HTML captures.
  Court PDFs and their page slices are excluded. Check that the before
  and after text agrees outside the corrected headers.
* If several rulings share a calendar sequence, the viewer adds a suffix
  from the permanent ID. A legacy short link with several matches prompts
  the reader to choose. Use the full link for citation.

## Regression tests

Run the Python suite with the archive fixtures listed by
`.github/scripts/test_archive_paths.py`. The browser suite uses synthetic
responses and runs without access to the private archive. Playwright
must be on Node's module path with a local browser available.
`BROWSER` accepts chromium, firefox or webkit. `BROWSER_PATH` can point to
an existing executable.

```sh
python -m pytest counties ingest
node worker/worker.test.mjs
node site/check-static.mjs
node ops/test-viewer.cjs
```

For a release, check an ordinary browser against the live directory and
one direct link, including the browser check. Verify both extension ZIPs.
Check the deployed asset hashes against the selected code commit. Keep
all archive fixtures outside the static site.
