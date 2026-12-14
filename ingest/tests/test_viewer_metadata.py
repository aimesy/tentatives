"""Regression cases use synthetic court headings, never private archive rows."""

import hashlib
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ingest.build_viewer_data import apply_calendar, build_county, digest, ready
from ingest.viewer_metadata import refresh, source_metadata

RID = "ba" * 16
SHA = "fe" * 32


def row(**updates):
    return dict({"ruling_id": RID, "source_sha256": SHA, "dept": "2",
                 "hearing_date": "2026-04-01", "full_text": ""}, **updates)


def parse(county, heading="", **fields):
    return source_metadata(county, [row(**fields)], heading).get(RID, {})


def test_stanislaus_separate_departments_and_site_notice():
    heading = (
        "Effective April 2, 2012\nDepartment 2 - Tuesdays\nAmended June 24, 2026\n"
        "The following are the tentative rulings for cases calendared before Judge Jordan Lane in Department 21:\n"
        "CV-26-000001 – One\nContinued to Department 18 on Thursday, April 1, 2027\n"
        "The following are the tentative rulings for cases calendared before Commissioner Kim Lake in Department #22:\n"
        "CV-26-000002 – Two\n"
    )
    first = parse("stanislaus", heading, dept="21", case_number="CV-26-000001")
    assert first["judge"] == "Jordan Lane"
    assert first["hearing_date"] == "2026-06-24"
    second = parse("stanislaus", heading, dept="18", case_number="CV-26-000002")
    assert second["judge"] == "Kim Lake"
    assert second["dept"] == "22" and "Commissioner" in second["judge_source"]
    assert "judge" not in parse("stanislaus", heading, case_number="CV-26-999999")


def test_sonoma_current_calendar_outranks_navigation_and_continuances():
    head = (
        "Hon. Sample Person\nTentative Rulings\nHonorable Robin Moss\nJune 25, 2026, at 3:30 p.m.\n"
        "PR123456 Case\nFriday, April 30, 2027\nHon. Other Person"
    )
    result = parse("sonoma", head, dept=None)
    assert result["judge"] == "Robin Moss" and result["hearing_date"] == "2026-06-25"
    assert parse("sonoma", "Hon. First Smith\nHon. Other Smith\nPR123456 Case") == {}
    assert parse("sonoma", "Hon. First Smith\nTBD for Hon. First Smith\nPR123456 Case") == {}
    cover = parse("sonoma", "Hon. First Smith\nHon. Other Smith for Hon. First Smith\nPR123456 Case")
    assert cover["judge"] == "Other Smith"
    undated = parse("sonoma", "Law & Motion Tentative Rulings\nSCV 123456 Case\nMarch 4, 1991")
    assert undated["hearing_date"] is None
    assert "hearing_date" not in parse("sonoma", "June 31, 2026\nPR123456 Case")


def test_calendar_substitute_and_matching_courtroom_only():
    slo = "9:00 a.m. in Department 2, with Judge Dana Smith (by Morgan Lane, Judge Pro Tem) presiding"
    temp = parse("san-luis-obispo", slo)
    assert temp["judge"] == "Morgan Lane" and "pro tem" in temp["judge_source"]
    merced = "Courtroom 1 – Hon. Taylor Hill\nCourtroom 2 – Commissioner Anna Fields"
    assert parse("merced", merced)["judge"] == "Anna Fields"
    assert parse("merced", merced, dept="3") == {}
    assert parse("merced", merced, dept="12") == {}
    rows = [row(dept="2"), row(dept="3", ruling_id="cd" * 16)]
    assert source_metadata("orange", rows, "Judge Taylor Hill") == {}


def test_signatures_are_local_and_citations_do_not_count():
    text = "Case\nA prior order by Judge Another Person was cited.\n\n________\n\nJordan\nK. Lake\n\nJudge\nof the Superior Court"
    assert parse("los-angeles", full_text=text)["judge"] == "Jordan K. Lake"
    assert parse("los-angeles", full_text="Plaintiff cited Judge Another Person in a prior action.") == {}
    assert parse("los-angeles", full_text="Judge Taylor Green, Department 4") == {}
    assert parse("los-angeles", full_text="Judge Taylor Green, Department 2")["judge"] == "Taylor Green"
    assert parse("los-angeles", full_text="Judge Taylor Green, Department 2\n\n" + text) == {}
    assert parse("los-angeles", full_text="______\n\nJudge of the Superior Court") == {}


@pytest.mark.parametrize("county,heading,expected", [
    ("contra-costa", "JUDICIAL OFFICER: TERESA S GARCIA, II\nHEARING DATE:", "Teresa S. Garcia II"),
    ("marin", "Judge Kit Conroy\nDepartment C", "Kit Conroy"),
    ("solano", "JUDGE MARION LANE FOR DANA SMITH", "Marion Lane"),
    ("orange", "The Honorable A. R. Green, Dept. C4", "A. R. Green"),
    ("santa-clara", "Department 2, Honorable Ava Hill, Presiding", "Ava Hill"),
    ("placer", "Dept 2, the Hon. Dana H.\nReed, presiding.", "Dana H. Reed"),
    ("san-mateo", "Judge: Doe, Jamie C.\nClerk: B. Clerk", "Jamie C. Doe"),
    ("san-benito", "Courtroom #2: Judge Lee Jones", "Lee Jones"),
    ("san-bernardino", "Department S14 – Judge Lee Jones", "Lee Jones"),
    ("tuolumne", "Hon: Jean Nelson", "Jean Nelson"),
    ("butte", "Judge Green – Law & Motion", "Judge Green"),
    ("plumas", "Department Two – Judge Leslie Walker", "Leslie Walker"),
    ("riverside", "Honorable Dana Hill, Ret. On Assignment", "Dana Hill"),
    ("nevada", "The following tentative ruling is issued by the Hon. Leslie Walker.", "Leslie Walker"),
])
def test_calendar_names(county, heading, expected):
    assert parse(county, heading)["judge"] == expected


def test_case_fields_and_departments():
    assert parse("san-francisco", full_text="Presiding: JPT SAM L. ROSE\nHEARING")["judge"] == "Sam L. Rose"
    assert parse("santa-barbara", full_text="Judge X Smith wrote...\nJudges\n\nJudge A. Jones\n\nSM Dept 1", dept=None)["dept"] == "SM Dept 1"
    assert parse("tulare", dept="2-Honorable Kit Green", full_text="Dept. 2-Honorable Kit Green")["dept"] == "2"
    assert parse("ventura", full_text="BEFORE THE HONORABLE MAX ANDREWS")["judge"] == "Max Andrews"
    assert parse("contra-costa", "JUDICIAL OFFICER: TWO PEOPLE; SAM SMITH") == {}


def test_filename_conflict_requires_matching_day_and_month():
    head = "TENTATIVE RULINGS FOR October 28, 2026"
    assert parse("san-bernardino", head, source_url="https://example.org/CVR14102628.pdf")["hearing_date"] == "2026-10-28"
    assert "hearing_date" not in parse("san-bernardino", head, source_url="https://example.org/CVR14100126.pdf")


def test_sparse_harvest_preserves_old_evidence(tmp_path):
    folder = tmp_path / "archive" / "stanislaus"
    folder.mkdir(parents=True)
    cached = {SHA: {RID: {"judge": "Pat Lake", "judge_source": "Calendar heading"}}}
    assert refresh(folder, [row()], cached, force=True) == cached
    result = {}
    apply_calendar(result, row(source_sha256="a" * 64), cached)
    assert result == {}
    apply_calendar(result, row(ruling_id="a" * 32), cached)
    assert result == {}


def test_rebuild_with_and_without_archive(tmp_path):
    body = b"<p>Date: 6/26/2026</p><p>Cases calendared before Judge Asa Walker in Department #2:</p><p>CV-26-000001 - One</p>"
    sha = hashlib.sha256(body).hexdigest()
    archive = tmp_path / "archive" / "stanislaus" / "pages" / sha[:2]
    archive.mkdir(parents=True)
    (archive / f"{sha}.html").write_bytes(body)
    data = tmp_path / "data" / "stanislaus"
    data.mkdir(parents=True)
    source = data / "rulings.parquet"
    pq.write_table(pa.Table.from_pylist([row(source_sha256=sha, case_number="CV-26-000001")]), source)
    original = digest(source)
    assert build_county(source) == 1
    assert ready(source)
    record = data / "ruling-text" / RID[:2] / f"{RID}.json"
    text_hash = digest(record)
    summary = json.loads((data / "summary.json").read_text())[0]
    assert summary["judge"] == "Asa Walker" and summary["hearing_date"] == "2026-06-26"
    assert summary["original_hearing_date"] == "2026-04-01" and summary["ruling_id"] == RID
    (tmp_path / "archive").rename(tmp_path / "offline")
    evidence = data / "_calendar.json"
    cache = json.loads(evidence.read_bytes())
    cache[sha][RID].update(judge="Jo Hill", unapproved_field="PRIVATE")
    evidence.write_text(json.dumps(cache))
    assert not ready(source)
    build_county(source)
    assert ready(source)
    new_index = (data / "summary.json").read_text()
    assert "Jo Hill" in new_index and "PRIVATE" not in new_index
    assert digest(record) == text_hash and digest(source) == original


def test_slice_refresh_only_changes_derived_metadata(tmp_path, monkeypatch):
    from ingest import slice_rulings

    county = "stanislaus"
    raw = b"<p>Date: 6/26/2026</p><p>CV-26-000001 - Example</p>"
    sha = hashlib.sha256(raw).hexdigest()
    archive = tmp_path / "archive"
    data = tmp_path / "data"
    monkeypatch.setattr(slice_rulings, "DATA", data)
    monkeypatch.setattr(slice_rulings, "ARCHIVE", archive)
    folder = archive / county / "pages" / sha[:2]
    folder.mkdir(parents=True)
    (folder / (sha + ".html")).write_bytes(raw)
    table = data / county / "rulings.parquet"
    table.parent.mkdir(parents=True)
    original = row(source_sha256=sha, case_number="CV-26-000001", page_start=1, page_end=1, full_text="Unchanged.")
    pq.write_table(pa.Table.from_pylist([original]), table)
    seen = []
    monkeypatch.setattr(slice_rulings, "write_text_ruling_pdf", lambda record, out: seen.append(record))
    assert slice_rulings.process_county(county, force=False)[0] == 1
    assert seen[-1]["hearing_date"] == "2026-06-26"
    assert seen[-1]["full_text"] == "Unchanged."
    assert slice_rulings.process_county(county, force=False, refresh_headers=True)[0] == 1
    pdf = slice_rulings.source_pdf_path(county, sha)
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"court-supplied PDF")
    assert slice_rulings.process_county(county, force=False, refresh_headers=True)[0] == 0
    assert len(seen) == 2
    assert pq.read_table(table).to_pylist() == [original]


def test_webforms_double_spacing_and_conflicting_signatures():
    text = "Dated: January 3, 2026\n_____\n\nTaylor\n\nA. Smith\n\nJudge\n\nof the Superior Court"
    assert parse("los-angeles", full_text=text)["judge"] == "Taylor A. Smith"
    assert parse("los-angeles", full_text=text + "\n\n" + text.replace("Smith", "Slate")) == {}
    assert parse("los-angeles", full_text="Judge Lori Smith, Department 2\n\n" + text) == {}
    assert parse("los-angeles", full_text="Case Number: A Hearing Date: June\nCase Number: B Hearing Date: May\n" + text) == {}
    assert parse("los-angeles", full_text="Date:\nJune 3, 2026\n\nHON. ALEX PECK\n\nPLEASE TAKE NOTICE:")["judge"] == "Alex Peck"
    assert parse("los-angeles", full_text="Department\nP, Judge Taylor Jones\n\nPlaintiff’s\nMotion", dept="P")["judge"] == "Taylor Jones"
    assert parse("los-angeles", full_text="JUDGE/DEPT: Nelson/Some City, 2")["judge"] == "Judge Nelson"
    assert parse("los-angeles", full_text="JUDGE/DEPT: Nelson/Some City, 22") == {}


def test_specific_local_calendar_layouts():
    assert parse("amador", full_text="TENTATIVE RULING:\nThis tentative ruling is issued by Commissioner Alex Hill. Any party who objects")["judge"] == "Alex Hill"
    assert parse("amador", "This tentative ruling is issued by Commissioner Alex Hill. Any party who objects") == {}
    assert parse("calaveras", "Calaveras Superior Court\nCourtroom 1, Hon. Dana Smith\n9:00")["judge"] == "Dana Smith"
    assert parse("calaveras", "A prior hearing for this matter\nHon. Dana Smith\nCourtroom 1") == {}
    assert parse("ventura", full_text="Judge Smith; Dept. 2")["judge"] == "Judge Smith"
    assert parse("ventura", full_text="Hon. Alex Smith; Dept. 22") == {}
    assert parse("ventura", full_text="Presiding Judge Robin Scott is covering Courtroom 2 matters on this date.")["judge"] == "Robin Scott"
    records = [row(dept=None), row(dept="3", ruling_id="cd" * 16)]
    text = "The following tentative rulings are issued by Commissioner Robin Hill.\n1. Case"
    assert len(source_metadata("nevada", records, text)) == 2
    assert not source_metadata("nevada", records, text.replace("rulings are", "ruling is"))


def test_signature_must_be_local_and_match_present_calendar():
    text = "Dated: 2026 _____\nHon. Dana B. Smith\nJudge of the Superior Court"
    assert parse("santa-clara", full_text=text)["judge"] == "Dana B. Smith"
    assert parse("santa-clara", full_text=text + "\nPrior order discussed above.") == {}
    assert parse("san-bernardino", "Department 2 - Judge Dana Smith", full_text=text)["judge"] == "Dana B. Smith"
    assert parse("san-bernardino", "Department 2 - Judge Erin Smith", full_text=text) == {}


def test_butte_named_court_pdf_only_when_date_and_calendar_match():
    heading = "April 1, 2026\nCurrent Probate Tentative Rulings"
    url = "https://www.butte.courts.ca.gov/system/files/tentative-rulings/2026-04-01-judge-green-probate-tentative-rulings-ada.pdf"
    defi = dict(style="butte-probate-table", source_url=url)
    assert parse("butte", heading, **defi) == {"judge": "Judge Green", "judge_source": "Court PDF filename · Surname only"}
    assert parse("butte", heading, hearing_date="2026-04-11", **defi) == {}
    assert parse("butte", heading.replace("April 1", "April 11"), **defi) == {}
    assert parse("butte", heading, style=defi["style"], source_url=url.replace("www.butte", "other")) == {}
