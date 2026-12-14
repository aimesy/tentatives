"""Synthetic calendar layouts for courts publishing more than one PDF format."""

from types import SimpleNamespace

import pypdf
import pytest

from counties import new_county_parsers as calendars
from counties.contra_costa import scraper as contra
from counties.orange import scraper as orange
from counties.san_bernardino import scraper as bernardino
from ingest.build_viewer_data import apply_calendar
from ingest.orchestrate import ruling_logical_key
from ingest.viewer_metadata import source_metadata


def read(monkeypatch, parser, *pages):
    pdf = SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda s=s: s) for s in pages])
    monkeypatch.setattr(pypdf, "PdfReader", lambda _: pdf)
    monkeypatch.setattr(calendars, "extract_pdf_pages", lambda _: [calendars.clean_lines(p) for p in pages])
    return [r.to_row() for r in parser(b"synthetic", "https://example.org/calendar.pdf")]


def test_contra_costa_civil_suffix_and_withdrawal(monkeypatch):
    head = ("SUPERIOR COURT OF CALIFORNIA, CONTRA COSTA COUNTY\nDEPARTMENT 12\n"
            "JUDICIAL OFFICER: MAY RIVER\nHEARING DATE: 7/8/2026\n")
    first = ("1. 9:00 AM CASE NUMBER: C25-12345 CIVIL\nCASE NAME: First v. Second\n"
             "FILED BY: First\n*TENTATIVE RULING:*\nMotion granted.")
    second = ("2. 9:00 AM CASE NUMBER: 24CV12345 CIVIL\nCASE NAME: First v. Second\n"
              "FILED BY: Second\n\nMotion withdrawn. The hearing is removed from the Court’s calendar.")
    third = ("3. 9:00 AM CASE NUMBER: 24CV12345 CIVIL\nCASE NAME: First v. Second\n"
             "FILED BY: Second\n*TENTATIVE RULING:*\nMotion denied.")
    rows = read(monkeypatch, contra.parse, head + first, second + "\n" + third)
    assert [r["case_number"] for r in rows] == ["C25-12345", "24CV12345", "24CV12345"]
    assert [r["page_start"] for r in rows] == [1, 2, 2]
    assert [r["full_text"] for r in rows[1:]] == [second, third]
    assert rows[0]["outcome_text"] == "Motion granted."
    assert rows[1]["outcome_text"].startswith("Motion withdrawn.")
    assert rows[2]["outcome_text"] == "Motion denied."
    assert len({r["ruling_id"] for r in rows}) == 3


def test_bernardino_captions_without_dockets(monkeypatch):
    banner = "TENTATIVE RULINGS 7-22-26\nDepartment R17- Judge Morgan Lake\n"
    opinion = "\n\nv.\n\nFirst Company,\nInc.\n\nMotion: Tax costs\nRULING\nThe motion is denied."
    rows = read(monkeypatch, bernardino.parse, banner + "BLUE" + opinion, banner + "GREEN" + opinion)
    assert [r["case_title"] for r in rows] == ["BLUE v. First Company, Inc.", "GREEN v. First Company, Inc."]
    assert [r["page_end"] for r in rows] == [1, 2]
    assert all(not r["case_number"] and r["hearing_date"] == "2026-07-22" for r in rows)
    assert len({ruling_logical_key(r) for r in rows}) == 2


def test_orange_narrow_table_and_citation(monkeypatch):
    head = ("TENTATIVE RULINGS\nJudge May River, Dept. C24\n"
            "Hearing Date and Time: August 4 , 2026 @ 9:00 AM\n# Case\nName\nTentative\n")
    pages = [head + "201 Red\nvs.\nBlue\nBefore the Court is a motion.\n843 [same]. It is DENIED.",
             "204 White\nvs. Black\nBefore the Court is a petition. It is GRANTED."]
    rows = read(monkeypatch, orange.parse, *pages)
    assert [r["ruling_index"] for r in rows] == [201, 204]
    assert rows[0]["case_title"] == "Red vs. Blue"
    assert rows[0]["outcome_text"].endswith("843 [same]. It is DENIED.")
    assert all((r["hearing_date"], r["dept"]) == ("2026-08-04", "C24") for r in rows)
    assert not read(monkeypatch, orange.parse, head + "201 Red\nvs.\nBlue\nMotion to Strike")


def test_ventura_judge_dept_and_tentative(monkeypatch):
    text = ("Red v. Blue\n2025CUBC012345\nMonday – June 1, 2026\nJudge Lake, Dept. 42\n"
            "Motion: Costs\nTENTATIVE: The motion is denied.")
    row, = read(monkeypatch, calendars.parse_ventura, text)
    assert row["body_text"] == "The motion is denied."
    assert row["case_number"] == "2025CUBC012345" and row["dept"] == "42"
    fields = source_metadata("ventura", [row], "")[row["ruling_id"]]
    assert fields["judge"] == "Judge Lake" and "Surname only" in fields["judge_source"]
    assert not source_metadata("ventura", [dict(row, dept="43")], "")


def test_orange_label_joins_only_supported_word_breaks(monkeypatch):
    head = ("TENTATIVE RULINGS\nJudge May River, Dept. C24\nHearing Date: August 4, 2026\n"
            "# Case\nName\nTentative\n")
    first = "201 Cleme\nnts vs.\nBlue\nBefore the Court is a motion by Clements. It is DENIED."
    second = "202 City\nof Red\nvs. Sun\nRestorati\non, LLC\nMatter will be taken off calendar."
    a, b = read(monkeypatch, orange.parse, head + first + "\n" + second)
    assert a["case_title"] == "Clements vs. Blue"
    assert b["case_title"] == "City of Red vs. Sun Restoration, LLC"
    assert a["full_text"] == first and b["full_text"] == second


@pytest.mark.parametrize("docket", ["26-SCA-00001", "JCCP 1234", "26-CIV-\n00003"])
def test_san_mateo_dockets(monkeypatch, docket):
    caption = docket + " Blue vs. Red\n\nMotion for costs\nTENTATIVE RULING:\nDenied."
    row, = read(monkeypatch, calendars.parse_san_mateo, "June 1, 2026\nDepartment 2", caption)
    assert row["case_number"] == docket.replace("\n", "")
    assert row["full_text"] == caption and row["page_start"] == 2


def test_marin_broken_form_labels(monkeypatch):
    form = ("DAT\nE: 6/1/26 DEPT: A C\nASE NO: CIV 12345\nPLAINTIFF: Red\nvs.\nDEFENDANT: Blue\n"
            "NAT\nURE OF PROCEEDINGS: Costs\nR\nULING\nMotion granted.")
    rows = read(monkeypatch, calendars.parse_marin, form,
                "SUPERIOR COURT OF CALIFORNIA\nCOUNTY OF MARIN\n" + form.replace("12345", "12346"))
    assert [r["case_number"] for r in rows] == ["CIV12345", "CIV12346"]
    assert rows[0]["full_text"] == form and rows[0]["page_end"] == 1
    assert rows[0]["motion_type"] == "Costs"


def test_more_civil_calendars(monkeypatch):
    row, = read(monkeypatch, calendars.parse_san_benito,
                "June 1 , 2026\nCourtroom #2\nCL-26-12345 Blue v. Red\n"
                "On calendar for review. Motion denied.\nPage 1 of 1")
    assert row["case_number"] == "CL-26-12345" and row["division"] == "Civil"
    assert "Page 1" not in row["full_text"]
    row, = read(monkeypatch, calendars.parse_san_luis_obispo,
                "Blue v. Red, 25CVP-0123\nHearing: Tax costs\nDate: June 1, 2026\nGranted.")
    assert row["case_number"] == "25CVP-0123"
    row, = read(monkeypatch, calendars.parse_monterey,
                "TENTATIVE RULING\nBlue v. Red\n\nMotion for costs\nHearing Date: June 1, 2026\n"
                "See related case 25CV012345. Denied.")
    assert not row["case_number"] and row["case_title"] == "Blue v. Red"


def test_napa_multi_section_calendar(monkeypatch):
    header = "FOR: June 1, 2026\nCIVIL CALENDAR – Hon. Robin Lake, Dept. A"
    caption = "Red v. Blue 26CV123456\nAPPEARANCE REQUIRED. The Court will hear argument."
    row, = read(monkeypatch, calendars.parse_napa, header, caption)
    assert row["page_start"] == 2
    other = dict(row, ruling_id="b", full_text="Red v. Green 26FL123457", case_number="26FL123457", dept=None)
    text = header + "\f" + caption + "\nFAMILY LAW – Commissioner May River, Dept. C\n" + other["full_text"]
    meta = source_metadata("napa", [row, other], text)
    assert meta[row["ruling_id"]]["judge"] == "Robin Lake"
    assert meta["b"]["judge"] == "May River" and meta["b"]["dept"] == "C"
    summary = {}
    apply_calendar(summary, other, {other["source_sha256"]: meta})
    assert summary["dept"] == "C" and summary["judge"] == "May River"
    assert not source_metadata("napa", [dict(row, dept="B"), dict(other, page_start=1)], text)
    assert not source_metadata("napa", [row], header + "\f" + caption + "\n" + caption)
