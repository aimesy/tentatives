"""Synthetic calendars and decisions. No court data required."""
from dataclasses import replace
from datetime import date

import pytest

from counties.santa_clara import scraper, sections


COVER = "LAW AND MOTION TENTATIVE RULINGS\nDepartment 12\nDATE: Monday, 14 December 2026\n"


def parse(*pages, notes=None):
    return scraper.parse_pages([COVER, *pages], {}, "https://court.example/calendar", "a"*64,
                               calendar_notes=notes)


@pytest.mark.parametrize("value, expected", [
    ("DATE: Monday, 14 December 2026", date(2026, 12, 14)),
    ("Date: Sept. 18, 2026 TIME: 9:00", date(2026, 9, 18)),
    ("DATE: February 30, 2026", None),
])
def test_hearing_dates(value, expected):
    assert scraper._parse_date(value) == expected


def test_consecutive_decisions_keep_original_boundaries_and_closing_disposition():
    first = ("Calendar Line 1\nCase Name: A v. B\nCase No. 25CV111111\n"
             "The previous application in case 25CV222222 was denied.\n"
             "II. Disposition\nThe present motion is GRANTED.")
    second = "Calendar Line 2\nCase Name: C v. D\nCase No.: 25-CV-333333\nThe motion is DENIED."
    rows = {r.case_number: r for r in parse(first + "\n" + second)}
    assert set(rows) == {"25CV111111", "25CV333333"}
    assert (rows["25CV111111"].full_text, rows["25CV111111"].outcome) == (first, "granted")
    assert (rows["25CV333333"].full_text, rows["25CV333333"].outcome) == (second, "denied")


def test_consolidation_requires_numbers_in_same_heading():
    data = ("Calendar Lines 1 and 2\nCase Names: A v. B and C v. D\n"
            "Case Nos.: 25CV111111 and 25CV222222\nThe court continues both matters.")
    rows = parse(data)
    assert len(rows) == 1
    assert sections.numbers(rows[0].case_number) == ("25CV111111", "25CV222222")
    assert rows[0].full_text == data


def test_index_only_line_numbers_and_ambiguous_references():
    index = ("1,2 25CV123456 A v. B\nSee Lines 1,2 below for ruling.\n"
             "3 25CV222222 C v. D\nSee Line 3 below for ruling.")
    first = "Line 1,2\nThe motion is GRANTED."
    second = "LINE 3\nThe motion is DENIED."
    notes = {}
    rows = {r.case_number: r for r in parse(index, first, second, notes=notes)}
    assert rows["25CV123456"].full_text == first
    assert rows["25CV222222"].full_text == second
    assert notes[rows["25CV222222"].ruling_id] == {
        "reason": "index_only", "case_number": "25CV222222", "page": 2,
    }
    conflict = "4 25CV333333 E v. F\nSee Line 3 below for ruling."
    assert not any(b.detail for b in sections.sections([index, conflict, second])[2])


def test_matching_line_with_one_digit_mismatch_preserves_both_readings():
    index = "Line 2 25CV111112 A v. B\nPlease scroll down to line 2"
    decision = "Calendar Line 2\nCase Name: A v. B\nCase No. 25CV111111\nThe motion is DENIED."
    notes = {}
    row, = parse(index, decision, notes=notes)
    assert row.case_number == "25CV111111"
    assert row.full_text == decision
    assert notes[row.ruling_id] == {"reason": "different", "case_number": "25CV111112", "page": 2}


def test_split_heading_and_wrapped_legacy_number():
    first = "Calendar Line Item #1\nA v. B"
    second = "Case No. 2000-7-CV-\n123456\nThe motion is DENIED."
    row, = parse(first, second)
    assert row.case_number == "2000-7-CV-123456"
    assert (row.page_start, row.page_end, row.case_title) == (2, 3, "A v. B")
    assert row.full_text == first + "\n\n" + second
    geometry = ([(36, 70, "2000-7-CV-"), (36, 58, "123456"),
                 (140, 70, "A v. B"), (310, 70, "Motion denied")], [305])
    assert sections._table_title(geometry, (row.case_number,), "A v. B Motion denied") == "A v. B"


def test_repeated_banner_does_not_swallow_continuation_or_new_officer():
    banner = ("SUPERIOR COURT, STATE OF CALIFORNIA\nCOUNTY OF SANTA CLARA\nDepartment 12\n"
              "Honorable Example Judge\nDATE: 12/14/2026 TIME: 9:00 AM\n")
    first = "Line 1 26CV111111 A v. B\nFor the reasons given, the court"
    tail = "GRANTS this application.\nLine 2 26CV222222 C v. D\nMotion denied."
    pages = scraper._strip_repeating_header([COVER, banner + first, banner + tail,
                                              banner.replace("Example Judge", "Another Judge")])
    assert pages[2] == tail
    assert "Another Judge" in pages[3]
    row = next(r for r in parse(banner + first, banner + tail) if r.case_number == "26CV111111")
    assert row.full_text.endswith("GRANTS this application.")
    assert (row.page_start, row.page_end) == (2, 3)


def test_same_docket_twice_binds_old_id_to_original_text_and_page():
    first = "Calendar Line 1\nCase Name: A v. B\nCase No.: 25CV111111\nMotion granted."
    second = first.replace("Line 1", "Line 2").replace("granted", "denied")
    old, = parse(second)
    old = replace(old, page_start=3, page_end=3, ruling_id="f"*32)
    rows, aliases = sections.reconcile([COVER, first, second], [old], split=scraper._split_after_case,
                                       classify=scraper._classify)
    assert len(rows) == 2 and not aliases
    original = next(r for r in rows if r.ruling_id == old.ruling_id)
    assert (original.full_text, original.page_start, original.page_end) == (second, 3, 3)


def test_unnumbered_decision_does_not_inherit_an_unrelated_docket():
    first = "LINE 1 25CV111111 A v. B\nMotion granted."
    caption = "LINE 2 Alpha v. Beta\nMOTION TO COMPEL\nMotion denied."
    third = "LINE 3 25CV222222 C v. D\nMotion granted."
    rows = parse("\n".join([first, caption, third]))
    row, = [r for r in rows if r.full_text == caption]
    assert not row.case_number and row.case_title == "Alpha v. Beta"
    assert len(rows) == 3


def test_printed_ditto_and_explicit_following_decision_keep_both_motions():
    first = "LINE 1 25CV111111 A v. B\nPlease scroll down to Line 1"
    second = "LINE 2 || || MOTION TO COMPEL\nThe motion is denied."
    third = "LINE 3 25CV222222 C v. D\nMotion granted."
    decision = "Calendar Line 1\nCase Name: A v. B\nCase No.: 25CV111111\nMotion granted."
    notes = {}
    rows = parse("\n".join([first, second, third]), decision, notes=notes)
    row, = [r for r in rows if r.full_text == second]
    assert row.case_number == "25CV111111"
    assert notes[row.ruling_id]["reason"] == "index_only"
    assert notes[row.ruling_id]["page"] == 2
    assert {r.full_text for r in rows if r.case_number == row.case_number} == {second, decision}
