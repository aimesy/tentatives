"""Read explicit calendar headings and signatures for the viewer.

The stored row, the slice and its permanent ID always stay together. A
department roster, a lawyer's reference to a judge and the capture date
are never evidence of who heard this matter or when it was heard.
"""
from __future__ import annotations

import hashlib
import io
import logging
import re
import unicodedata
from collections import defaultdict
from datetime import date
from pathlib import Path

import pypdf

from counties.simple_parser import MONTH_RE, WEEKDAY_RE, clean_lines, html_to_text, parse_date_value

LOG = logging.getLogger(__name__)
PDF_COUNTIES = {
    "butte", "calaveras", "contra-costa", "marin", "merced", "napa", "nevada", "orange", "placer",
    "plumas", "riverside", "san-benito", "san-bernardino", "san-luis-obispo",
    "san-mateo", "santa-clara", "solano", "tulare", "tuolumne",
}
HTML_COUNTIES = {"sonoma", "stanislaus"}
ROW_COUNTIES = {
    "amador", "los-angeles", "marin", "placer", "san-bernardino",
    "san-francisco", "santa-barbara", "santa-clara", "tulare", "ventura",
}
ROLE = (r"(?:Honorable|Hon[.:]|Judge Pro Tem(?:pore)?|Temporary Judge|"
        r"Visiting Judge|JPT|Judge|Commissioner)")
DAY = rf"(?:{MONTH_RE})\s+\d{{1,2}}\s*,?\s+20\d{{2}}|\d{{1,2}}/\d{{1,2}}/\d{{2,4}}"
CALENDAR_DAY = re.compile(
    rf"^(?:Amended\s+|Date:\s*)?(?:(?:{WEEKDAY_RE})\s*,?\s+)?({DAY})"
    r"(?:\s*,?\s*(?:at\s*)?\d{1,2}:\d\d\s*[ap]\.?\s*m\.?.*)?$", re.I | re.M,
)
STAN_CASE = re.compile(r"(?m)^((?:CV|FL|PR|UD)-\d{2}-\d{6})\s+[-–]\s+")
STAN_HEADING = re.compile(
    rf"\bcalendared before (?:the )?({ROLE}) (.+?) in Department\s*#?\s*(\d+)\b", re.I,
)
SONOMA_CASE = re.compile(r"(?m)^(?:SCV|SPR|PR|FL|\d{2}[A-Z]{2,3})[ -]?\d{4,}\b")
SIGNATURE = re.compile(
    r"\b(?:Judge,? (?:of (?:the )?Superior Court|(?:Los Angeles )?Superior Court)|Superior Court Judge)\b",
    re.I,
)
NAME_WORD = re.compile(r"(?:[A-ZÀ-ÖØ-Þ][^\W\d_]*(?:['’\-][^\W\d_]+)*\.?|(?:[A-Z]\.){2,3}|de|la|del|van|von)")
NON_NAMES = set("monday tuesday wednesday thursday friday saturday sunday court superior department calendar clerk judge justice honorable hearing ruling rulings tentative "
                "officer presiding probate law motion date time counsel trial assigned reporter judicial county "
                "before case plaintiff petitioner defendant respondent civil notice cover covering and for by temporary through order division".split())


def inline(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


def name_only(raw: str) -> str:
    """Reject prose, labels, titles without a name and fragments of a name."""
    name = inline(raw).strip(" ¿_*,:;")
    name = re.sub(rf"^(?:The )?(?:{ROLE}\s+)+", "", name, flags=re.I)
    name = re.sub(r"\s+\(Ret\.?\)$", "", name, flags=re.I)
    suffix = re.search(r",? (Jr|Sr)\.?$", name, re.I)
    if suffix:
        name = name[:suffix.start()]
    name = re.sub(r", (II|III|IV)$", r" \1", name)
    if name.count(",") == 1:
        last, first = name.split(",")
        name = first.strip() + " " + last.strip()
    if name.isupper():
        name = name.title()
        name = re.sub(r"\bMc([a-z])", lambda m: "Mc" + m[1].upper(), name)
        name = re.sub(r"\b(?:Ii|Iii|Iv)\b", lambda m: m[0].upper(), name)
    words = name.split()
    if not 2 <= len(words) <= 6 or len(name) > 63:
        return ""
    if any(w.lower().strip(".").removesuffix("'s").removesuffix("’s") in NON_NAMES
           or not NAME_WORD.fullmatch(w) for w in words):
        return ""
    if len(words[-1].rstrip(".")) < 2 or words[-1].endswith("."):
        return ""
    name = " ".join(w + "." if len(w) == 1 and w.isupper() else w for w in words)
    return name + (", " + suffix[1].title() + "." if suffix else "")


def official(raw: str, source: str = "Calendar heading") -> dict:
    name = name_only(raw)
    if not name:
        return {}
    if re.match(r"(?i)(?:JPT|Judge Pro Tem|Temporary Judge)", raw):
        source += " · Judge pro tem"
    elif re.match(r"(?i)Commissioner", raw):
        source += " · Commissioner"
    elif re.match(r"(?i)Visiting Judge", raw):
        source += " · Visiting judge"
    return {"judge": name, "judge_source": source}


def one_official(matches) -> dict:
    candidates = {m["judge"]: m for m in matches if m}
    return next(iter(candidates.values())) if len(candidates) == 1 else {}


def normalized_dept(s: str) -> str:
    return re.sub(r"[\s\-]", "", str(s or "")).upper()


def butte_probate_filename(row: dict, head: str) -> dict:
    """Some headings omit the officer printed in the court's PDF filename."""
    if row.get("style") != "butte-probate-table" or "Current Probate Tentative Rulings" not in head:
        return {}
    try:
        day = date.fromisoformat(str(row.get("hearing_date")))
    except ValueError:
        return {}
    if day.strftime("%B %-d, %Y") not in inline(head[:110]):
        return {}
    base = "https://www.butte.courts.ca.gov/system/files/tentative-rulings/"
    url = str(row.get("source_url") or "")
    if not url.startswith(base):
        return {}
    filename = url[len(base):]
    long_date = day.strftime("%A-%B-%-d-%Y").lower()
    role = r"judge-([a-z]{3,27}?)"
    form = "probate-tentative-rulings"
    matches = [
        re.fullmatch(f"{day}-{role}-{form}(?:-ada)?\\.pdf", filename),
        re.fullmatch(f"{role}-{form}-{long_date}\\.pdf", filename),
        re.fullmatch(f"{day}-current-{form}-{role}(?:ada|remediated-final|_san(?:_ada)?)?\\.pdf", filename),
    ]
    for m in matches:
        if m and m[1] not in NON_NAMES:
            return {"judge": "Judge " + m[1].title(), "judge_source": "Court PDF filename · Surname only"}
    return {}


def calendar_date(county: str, head: str) -> str | None:
    if county in HTML_COUNTIES:
        # In the captured calendar headings these two typos are unambiguous.
        # This only affects the parsed date, never the displayed court text.
        head = re.sub(r"(?im)^Noveber (?=\d)", "November ", head)
        head = re.sub(r"(?im)^((?:" + MONTH_RE + r") \d{1,2})\.,", r"\1,", head)
        pattern = CALENDAR_DAY
    elif county in {"san-bernardino", "san-benito"}:
        pattern = re.compile(
            rf"^Tentative (?:Decisions|Ruling(?:s|\(s\))?) for\s+({DAY})\s*$", re.I | re.M,
        )
    else:
        return None
    days = set()
    for match in pattern.finditer(head):
        try:
            day = parse_date_value(match[1])
        except ValueError:
            continue
        if day:
            days.add(day.isoformat())
    return days.pop() if len(days) == 1 else None


def stanislaus(text: str) -> dict:
    """Bind each case to its preceding section, including substitute calendars."""
    sections = {}
    heading = None
    for line in text.splitlines():
        match = STAN_HEADING.search(line)
        if match:
            heading = (match[3], official(match[1] + " " + match[2]))
        elif "calendared before" in line.lower():
            heading = None
        case = STAN_CASE.match(line)
        if case:
            if case[1] in sections and sections[case[1]] != heading:
                sections[case[1]] = None
            else:
                sections[case[1]] = heading
    return sections


def sonoma(head: str) -> dict:
    if re.search(r"(?im)^TBD for (?:the )?Hon", head):
        return {}
    # Some templates have a standing judge near the navigation and a
    # different judge immediately above the dated list of today's rulings.
    named = re.findall(
        rf"(?im)^Tentative Rulings\s*\n\s*({ROLE} [^\n]+)\s*\n\s*(?={DAY})", head,
    )
    if named:
        return one_official(official(m) for m in named)
    covers = []
    primary = []
    for line in head.splitlines():
        covered = re.fullmatch(rf"(?:Covered by )?({ROLE} .+?) for (?:the )?{ROLE} .+", line, re.I)
        if covered:
            covers.append(official(covered[1], "Covering judge"))
        elif re.fullmatch(rf"{ROLE} .+", line, re.I):
            primary.append(official(line))
    if covers:
        return one_official(covers)
    return one_official(primary)


def los_angeles(row: dict) -> dict:
    """Only the current case block. Never borrow another case's signature."""
    text = row.get("full_text") or ""
    if len(set(re.findall(r"(?i)\bCase Number:\s*(\S+)\s+Hearing Date:", text))) > 1:
        return {}
    # A court export may wrap the name and title over three lines. Find
    # titles first so blank signature lines cannot turn prose into a name.
    tail = text[-2600:].replace("¿", " ").replace("\xad", "")
    tail = re.sub(r"_{3,}", "\n\n", tail)
    tail = re.sub(r"[ \t]*\n[ \t]*", "\n", tail)
    tail = re.sub(r"(?<!\n)\n(?!\n)", " ", tail)
    tail = re.sub(r"[ \t]+", " ", tail)
    signs = []
    for m in SIGNATURE.finditer(tail):
        before = tail[:m.start()].strip(" \n,")
        if not before:
            continue
        value = before.split("\n")[-1]
        value = re.sub(r"^.*?\b20\d\d\b[\s,]*", "", value)
        signs.append(official(value, "Ruling signature"))
    # Some WebForms responses repeat a print layout with extra blank lines.
    # Recover only names between a signature line or date and an officer
    # title. A date followed by the court's notice has its own fixed layout.
    compact = inline(text.replace("¿", " ").replace("\xad", ""))
    for m in SIGNATURE.finditer(compact):
        left = compact[max(0, m.start() - 115):m.start()].rstrip(" ,")
        pieces = re.split(r"_{3,}|\b20\d{2}\b", left)
        if len(pieces) > 1 and pieces[-1].strip():
            signs.append(official(pieces[-1], "Ruling signature"))
    for m in re.finditer(rf"\bDate:\s*(?:{DAY})\s+(HON\. [^:;]{{3,65}}?)\s+PLEASE TAKE NOTICE:", compact, re.I):
        signs.append(official(m[1], "Ruling signature"))
    headings = []
    header = re.sub(r"(?<!\n)\n(?!\n)", " ", text[:950])
    for line in header.splitlines():
        line = inline(line).strip(" ¿_")
        m = re.fullmatch(
            rf"({ROLE}:? .+?)(?:,?\s+(?:Dept\.?|Department)\s*:?\s*([\w-]+))?[,¿_ ]*", line, re.I,
        )
        if m and (not m[2] or normalized_dept(m[2]) == normalized_dept(row.get("dept"))):
            value = re.split(r"\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday)\b", m[1])[0]
            headings.append(official(value.replace("Judge:", "Judge"), "Ruling heading"))
        m = re.fullmatch(r"Dept\.? ([A-Za-z0-9-]+) \(Hon\. ([^()]+)\)", line, re.I)
        if m and normalized_dept(m[1]) == normalized_dept(row.get("dept")):
            headings.append(official(m[2], "Ruling heading"))
        m = re.search(r"\bJUDGE\s*/DEPT:\s*([A-Z][\w'-]+)/([\w-]+)$", line)
        if m and normalized_dept(m[2]) == normalized_dept(row.get("dept")):
            headings.append({"judge": "Judge " + m[1], "judge_source": "Ruling heading · Surname only"})
    first = inline(text[:950])
    for m in re.finditer(r"(?m)^Department\s+([\w-]+), Judge ([^\n]{3,55})$", text[:950]):
        if normalized_dept(m[1]) == normalized_dept(row.get("dept")):
            headings.append(official(m[2], "Ruling heading"))
    for m in re.finditer(r"\bJUDGE\s*/\s*DEPT:\s*([A-Z][\w'-]+)/(?:(?:[A-Za-z ]+), )?([\w-]+)\b", first):
        if normalized_dept(m[2]) == normalized_dept(row.get("dept")):
            headings.append({"judge": "Judge " + m[1], "judge_source": "Ruling heading · Surname only"})
    for m in re.finditer(r"\b(?:Tentative Ruling )?Judge ([^,]{3,52}), Department ([\w-]+)\b", first):
        if normalized_dept(m[2]) == normalized_dept(row.get("dept")) and (
            m.start() == 0 or m[0].startswith("Tentative Ruling ")
        ):
            headings.append(official(m[1], "Ruling heading"))
    # A line break can produce an incomplete trailing name in one layout.
    # Prefer the complete, corroborated signature only for exact suffixes.
    named = {s["judge"] for s in signs if s}
    signs = [s for s in signs if s and not any(n.endswith(" " + s["judge"]) for n in named)]
    if len({s["judge"] for s in signs}) > 1:
        return {}
    signature = one_official(signs)
    if len({h["judge"] for h in headings if h}) > 1:
        return {}
    heading = one_official(headings)
    if signature and heading and signature["judge"] != heading["judge"]:
        # A surname-only or abbreviated heading may accompany the full signature.
        signed, headed = signature["judge"].split(), heading["judge"].split()
        if signed[-1] != headed[-1] or (
            headed[0] != "Judge" and signed[0].rstrip(".") != headed[0].rstrip(".")
            and not (len(headed[0].rstrip(".")) == 1 and signed[0].startswith(headed[0][0]))
        ):
            return {}
    return signature or heading


def case_heading(county: str, row: dict) -> dict:
    text = row.get("full_text") or ""
    head = text[:1000]
    if county == "los-angeles":
        return los_angeles(row)
    if county == "amador":
        # The issuer can change from case to case on the same page.
        m = re.search(
            r"(?i)\bTENTATIVE RULING:\s+(?:This|The following) tentative ruling is issued by "
            r"(.{3,56}?)(?:, ASSIGNED JUDGE OF THE SUPERIOR COURT\b|\. Any party who objects\b)", inline(head),
        )
    elif county in {"san-bernardino", "santa-clara"}:
        # Only an actual end signature. Other judges are frequently cited.
        m = re.search(r"(?i)(?:\[TENTATIVE\s*[-–]\s*NOT FINAL\]|_{4,})\s+"
                      r"(Hon\. [^\n]{3,56}?)\s+Judge of the Superior Court\s*$", text[-300:])
        return official(m[1], "Ruling signature") if m else {}
    elif county == "san-francisco":
        m = re.search(r"(?im)^\s*Presiding:?\s+([^\n]+)", head)
    elif county == "santa-barbara":
        # The Judges field follows the ruling. Do not match "Judge" in prose.
        m = re.search(r"(?im)^Judges\s*\n\s*([^\n]+)\s*\n\s*(?:Dept\.|SM Dept\b|,(?: CA\b|$))", text)
    elif county == "tulare":
        dept = re.escape(str(row.get("dept") or "").split("-")[0])
        m = re.search(rf"(?im)^Dept\.?\s*{dept}\s*[-–—]\s*(?:The )?(Honorable [^\n]+)", head)
    elif county == "marin":
        m = re.search(r"(?im)^\s*P?RESIDING:\s*(?:HON\.\s+)?([^\n]+)", head)
    elif county == "ventura":
        m = re.search(r"(?im)^(?:BEFORE THE HONORABLE|Judge|Hon\.) (.+?)(?:[;,] Dep(?:t\.?|artment) *([\w-]+))?[ \t]*$", head)
        if m and m[2]:
            if normalized_dept(m[2]) != normalized_dept(row.get("dept")):
                return {}
            if re.fullmatch(r"[A-Z][a-z]{2,}", m[1]) and m[1].lower() not in NON_NAMES:
                return {"judge": "Judge " + m[1], "judge_source": "Ruling heading · Surname only"}
        if not m:
            m = re.search(r"matter is being decided by (?:Presiding )?Judge (.+?) in Courtroom \w+\.", inline(head), re.I)
        if not m:
            m = re.search(r"Presiding Judge (.{3,48}?) is covering Courtroom (\w+) matters on this date", inline(head))
            if m and normalized_dept(m[2]) != normalized_dept(row.get("dept")):
                return {}
    elif county == "placer":
        m = re.search(rf"(?i)^.{{0,280}}?this tentative ruling is issued by (?:the )?({ROLE} .+?)\.(?= If| The|$)", inline(head))
    else:
        return {}
    return official(m[1], "Court judge field" if county == "santa-barbara" else "Ruling heading") if m else {}


def pdf_heading(county: str, dept: str, head: str) -> dict:
    """Only known calendar layouts, bounded to the start of the first page."""
    first = inline(head)
    if county == "merced":
        m = re.search(rf"(?im)^Courtroom +{re.escape(dept)} *[-–—] *({ROLE} .+)$", head)
    elif county == "san-benito":
        m = re.search(rf"(?im)^C?ourtroom *#?{re.escape(dept)}: *(Judge .+)$", head)
    elif county == "contra-costa":
        m = re.search(r"(?im)^JUDICIAL OFFICER:\s*(.+)$", head)
    elif county == "calaveras":
        if not re.match(r"(?i)^Calaveras Superior Court\b", first):
            return {}
        m = re.search(r"(?i)(?:^|\n|; |Courtroom #?\d+, )(Hon\. [^,\n]{3,50}?)(?=,?[\n ]+Courtroom #?\d+|\n|$)", head[:205])
    elif county == "tuolumne":
        m = re.search(r"(?im)^(?:JUDICIAL OFFICER:|Hon:) *(.+)$", head)
    elif county == "san-luis-obispo":
        m = re.search(r"with Judge ([^(]{3,55}?)(?: \(by ([^,)]{4,54}), Judge Pro Tem\))? presiding\b", first, re.I)
        if m and m[2]:
            return official("Judge Pro Tem " + m[2])
    elif county == "solano":
        m = re.search(r"(?im)^((?:JUDGE|HONORABLE) .+?)(?: FOR .+)?$", head)
    elif county == "butte":
        m = re.search(r"(?im)^(?:Current Probate Tentative Rulings [-–] |\**This calendar will be heard by )?(Judge [A-Z][a-z]+)(?:\*{0,2}$| [-–] Law)", head)
        return {"judge": m[1], "judge_source": "Calendar heading · Surname only"} if m else {}
    elif county == "marin":
        m = re.search(r"(?im)^(Judge .+)\n+Department [A-Z]\b", head)
    elif county == "san-mateo":
        m = re.search(r"(?im)^Judge: *(.+)$", head)
        if not m or not name_only(m[1]):
            m = re.search(r"(?im)^(Honorable .+|Hon\. .+)$", head[:420])
    elif county == "santa-clara":
        m = re.search(r"(?im)^(?:Department [\w-]+, )?(Honorable .+?|Hon\. .+?)(?:,? Presiding)?(?: \((?:covering )?for .+\))?$", head[:480])
        if not m:
            m = re.search(r"(?i)Department \d+ (Honorable [^,]+), Presiding", first[:320])
    elif county == "orange":
        m = re.search(rf"(?im)^(?:The )?({ROLE} .+?)(?:,? (?:Dept\.?|Department) .+)?$", head[:1250])
    elif county == "placer":
        m = re.search(rf"(?i)\b({ROLE} [^,]{{3,54}}), presiding\b", first)
        if not m:
            m = re.search(rf"(?i)these tentative rulings are issued by (?:the )?({ROLE} .+?) and if oral", first)
        if not m:
            m = re.search(r"(?im)^(?:THE )?((?:HONORABLE|COMMISSIONER) .+)$", head)
    elif county == "san-bernardino":
        m = re.search(r"(?im)^(?:(?:For )?Department [\w-]+\s*[-–—]?\s*|BEFORE THE )?((?:Judge|Honorable) .+)$", head[:450])
        if not m:
            m = re.search(r"(?im)^Department \d+\s*[-–—]?\s*(.+?) Judge$", head[:210])
    elif county == "plumas":
        m = re.search(r"(?im)^Department (?:One|Two) [-–—] (Judge .+)$", head)
    elif county == "nevada":
        m = re.search(rf"(?im)^The following tentative rulings? (?:is|are) issued by (?:the )?({ROLE} .+?)[.:]?$", head[:370])
        if not m:
            m = re.search(r"(?im)Tentative Rulings \(Judge ([^)\n]+)\)$", head[:165])
        if m:
            surname = re.fullmatch(r"(?:Hon\. )?Judge ([A-Z][a-z]{2,})", m[1])
            if surname and surname[1].lower() not in NON_NAMES:
                return {"judge": "Judge " + surname[1], "judge_source": "Calendar heading · Surname only"}
    elif county == "riverside":
        m = re.search(r"(?im)^(Honorable .+?), Ret\. On Assignment$", head[:320])
    elif county == "tulare":
        m = re.search(r"(?im)^(Honorable .+?) Presiding$", head)
    else:
        return {}
    return official(m[1]) if m else {}


NAPA_SECTION = re.compile(
    r"(?m)^(?:[A-Z &]+ CALENDAR|FAMILY LAW)\b[ \t]*(?:[-–—][ \t]*)?(?P<heading>[^\n]*)"
)


def napa_sections(rows: list[dict], text: str) -> dict:
    """Bind each caption to the latest printed calendar section in this PDF."""
    pages = text.split("\f")
    offsets = [0]
    for page in pages:
        offsets.append(offsets[-1] + len(page) + 1)
    blocks = list(NAPA_SECTION.finditer(text))
    results = {}
    for row in rows:
        page = row.get("page_start") or 1
        if not 1 <= page <= len(pages):
            continue
        caption = unicodedata.normalize("NFKC", str(row.get("full_text") or "")).strip()[:105]
        case = str(row.get("case_number") or "")
        if not caption or not case:
            continue
        # The caption can wrap, including across a page boundary.
        start, end = offsets[page - 1], offsets[page]
        prefix = text[start:end + len(caption)].replace("\f", "\n\n")
        if case not in caption or prefix.count(caption) != 1:
            continue
        pos = start + prefix.index(caption)
        if pos >= end:
            continue
        last = next((block for block in reversed(blocks) if block.start() < pos), None)
        if not last:
            continue
        header = re.match(r"(?i)((?:Hon\.|Judge|Commissioner)\s+[^,\n]{2,55}),\s*Dept\.?\s+(\w+)\b", last["heading"])
        if not header:
            continue
        name = re.sub(r"\bTem\.", "Tem", header[1])
        name = re.sub(r"(?<=\b[A-Z]\.)(?=[A-Z]\.)", " ", name)
        fields = official(name)
        if fields and not row.get("dept"):
            fields["dept"] = header[2]
        if fields and (not row.get("dept") or str(row["dept"]) == header[2]):
            results[row["ruling_id"]] = fields
    return results


def source_metadata(county: str, rows: list[dict], text: str) -> dict:
    """Return positive observations only, keyed by the permanent ruling IDs."""
    text = unicodedata.normalize("NFKC", text)
    if county == "napa":
        return napa_sections(rows, text)
    if county == "sonoma":
        head = SONOMA_CASE.split(text, maxsplit=1)[0].split("Was this helpful?")[0]
    elif county == "stanislaus":
        head = STAN_CASE.split(text, maxsplit=1)[0]
    else:
        head = text[:1700] if county in {"orange", "placer"} else text[:850]
    day = calendar_date(county, head)
    cases = stanislaus(text) if county == "stanislaus" else {}
    common = sonoma(head) if county == "sonoma" else {}
    depts = {str(r.get("dept") or "") for r in rows}
    by_dept = {}
    shared_heading = (
        county == "nevada" and len(depts - {""}) <= 1
        and re.search(r"(?im)^The following tentative rulings are issued by ", head[:275])
    )
    if county in PDF_COUNTIES and (len(depts) == 1 or county in {"merced", "san-benito"} or shared_heading):
        by_dept = {d: pdf_heading(county, d, head) for d in depts}
    records = {}
    for row in rows:
        dept = str(row.get("dept") or "")
        fields = case_heading(county, row) if county in ROW_COUNTIES else {}
        new_dept = None
        if county == "stanislaus":
            section = cases.get(row.get("case_number"))
            if section:
                new_dept, fields = section
        elif county == "tulare" and fields and "-Honorable " in dept:
            new_dept = dept.split("-")[0]
        elif county == "santa-barbara" and not dept and fields:
            m = re.search(r"(?im)^Judges\s*\n\s*[^\n]+\s*\n\s*(SM Dept \d+)$", row.get("full_text") or "")
            if m:
                new_dept = m[1]
        elif county == "san-benito" and not dept:
            offices = re.findall(r"(?im)^C?ourtroom *#?(\d+): *Judge ", head)
            if len(offices) == 1:
                new_dept = offices[0]
                fields = pdf_heading(county, new_dept, head)
        assigned = by_dept.get(dept, {})
        result = dict(fields or assigned or common)
        if county == "butte" and not result:
            result = butte_probate_filename(row, head)
        if fields and assigned and fields["judge"] != assigned["judge"] and county in {"san-bernardino", "santa-clara"}:
            signed, heading = fields["judge"].split(), assigned["judge"].split()
            if len(heading) != 2 or [signed[0], signed[-1]] != heading:
                result = {}
        if new_dept and new_dept != dept:
            result["dept"] = new_dept
        if day and day != str(row.get("hearing_date")):
            # San Bernardino normally encodes MMDDYY in the file name.
            # Change it only for the reversed MMYYDD naming convention
            # confirmed by the calendar, never on a generic disagreement.
            if county != "san-bernardino" or (row.get("source_url") or "").lower().endswith(
                day[5:7] + day[2:4] + day[8:] + ".pdf"
            ):
                result.update(hearing_date=day, date_source="Calendar heading")
        elif county == "sonoma" and head and not day and "Law & Motion Tentative Rulings" in head:
            if not CALENDAR_DAY.search(head) and not re.search(rf"(?i)\b(?:{DAY})\b", head):
                result.update(hearing_date=None, date_source="Undated calendar")
        if result:
            records[row["ruling_id"]] = result
    return records


def source_heading(county: str, archive: Path, sha: str) -> str | None:
    """None means an unavailable source in a sparse checkout, never a negative."""
    if county in HTML_COUNTIES:
        path = archive / "pages" / sha[:2] / (sha + ".html")
    elif county in PDF_COUNTIES:
        path = archive / sha[:2] / (sha + ".pdf")
    else:
        return ""
    if not path.is_file():
        return None
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha:
        LOG.warning("Calendar digest mismatch in %s for %s", county, sha)
        return None
    if county in HTML_COUNTIES:
        return html_to_text(data.decode("utf-8", errors="replace"))
    ocr = archive / "ocr" / sha[:2] / (sha + ".pdf")
    if ocr.is_file():
        data = ocr.read_bytes()
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if county == "napa":
            return "\f".join(clean_lines(page.extract_text() or "") for page in reader.pages)
        return clean_lines(reader.pages[0].extract_text() or "")
    except Exception:
        # A malformed calendar must not prevent the ruling itself appearing.
        LOG.warning("Could not read the calendar heading in %s for %s", county, sha)
        return None


def refresh(archive: Path, rows: list[dict], cached: dict, *, force: bool = False) -> dict:
    """Reuse prior evidence in a sparse daily harvest, grouped by content hash.

    A blank entry records a checked ruling without an explicit attribution.
    Only fresh or incomplete groups need the source on disk. Unknown groups
    in the sparse checkout never erase existing observations.
    """
    county = archive.name
    if county not in PDF_COUNTIES | HTML_COUNTIES | ROW_COUNTIES:
        return cached
    grouped = defaultdict(list)
    for row in rows:
        sha = str(row.get("source_sha256") or "")
        if re.fullmatch(r"[a-f0-9]{64}", sha):
            grouped[sha].append(row)
    updated = {}
    for sha, group in grouped.items():
        previous = cached.get(sha, {})
        ids = {row["ruling_id"] for row in group}
        if not force and ids == previous.keys():
            updated[sha] = previous
            continue
        # Tulare civil rulings include the department line in the case block.
        if county == "tulare" and all(r.get("style") == "tulare-civil-html" for r in group):
            head = ""
        else:
            head = source_heading(county, archive, sha)
        if head is None:
            if previous:
                updated[sha] = previous
            continue
        values = source_metadata(county, group, head)
        updated[sha] = {rid: values.get(rid, {}) for rid in sorted(ids)}
    return updated
