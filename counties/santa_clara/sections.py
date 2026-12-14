"""Bind a Santa Clara calendar's table entries to their printed decisions.

Only anchored headings and table rows establish boundaries. Case numbers
quoted inside the analysis do not start new decisions. All displayed text
comes from a contiguous span of the extracted court pages.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import hashlib
import re

from schema import Ruling
from . import PARSER_VERSION as VERSION

NUMBER = (r"\b(?:\d{4}-\d-|\d{2}[ \t–-]*)[A-Z]{2,3}"
          r"(?:[ \t]*[–-][ \t]*\r?\n[ \t]*|[ \t–-]*)\d{5,8}\b")
DOCKET = re.compile(NUMBER, re.I)
LINE = (r"lines?[ \t]*(?:(?:items?|nos?\.?|number)[ \t]+)?[#:]?[ \t]*\d{1,3}"
        r"(?:[ \t]*(?:[-–&/,]|and|through|to)[ \t]*#?[ \t]*\d{1,3})*")
TIME = r"\d{1,2}:\d\d(?:[ \t]+[AP]\.?[ \t]*M\.?)?"
CALENDAR = re.compile(
    rf"(?im)^[ \t]*(?:{TIME}[ \t]+)?(?:"
    rf"calendars?[ \t]+(?:{TIME}[ \t]+)?{LINE}\b|"
    rf"{LINE}\b(?=[ \t.:–-]*\n?\s*(?:case[ \t]+(?:names?|no\b|number)|superior court)))",
)
PLAIN_LINE = re.compile(rf"(?i)^\s*{LINE}\b[.: \t]*\n")
INDEX_POINTER = re.compile(rf"(?i)\b(?:see|submitted on)\s+({LINE})(?:\s+below for ruling\.?|[ \t]*(?=\n|$))")
BARE_LINE = re.compile(rf"(?im)^[ \t]*({LINE})[.: \t]*$")
CASE_NAME = re.compile(r"(?i)\bcase[ \t]+names?[ \t]*:?[ \t]*")
LABEL = re.compile(r"(?i)\bcase[ \t]*(?:nos?\.?|numbers?|#)[ \t]*:?[ \t]*|(?<!\w)case:[ \t]*")
ENTRY = re.compile(
    rf"(?im)^[ \t]*(?:(?:set[ \t]+)?{LINE}(?:-(?:\s*\d{{1,2}}\b)?|\s+and +\d{{1,2}})?|line[ \t]+--|"
    rf"{TIME}(?:\s+(?:{LINE}|line|\d{{1,2}}(?:[-–,] *\d{{1,2}})?))?"
    rf"|\d{{1,2}}(?:[-–,] *\d{{1,2}})?)(?:[.:])?\s+(?P<number>{NUMBER})"
)
BREAK = re.compile(
    rf"(?im)^[ \t]*(?:{LINE}(?=[ \t\n.]|$)|{TIME}\s*$|SUPERIOR COURT, STATE OF CALIFORNIA\b"
    r"|LINE[ \t]+#?[ \t]*CASE[ \t]+(?:#|NO\.?)|[-–]\s*[o0]{5}\s*[-–]\s*$)",
)
EMPTY = re.compile(r"(?im)^[ \t]*Case Names?:\s*Case Nos?\.?:[ \t]*(?=\n\s*[-–][o0 ]{5,9}[-–])")
TRAILER = re.compile(r"(?im)(?:^\s*Line \d{1,3}\s*){2,}\Z")
CLOSE = re.compile(r"(?im)^[ \t]*(?:[IVX]+[.)][ \t]*)?(?:disposition|conclusion|order)[ \t]*:?[ \t]*$")
TABLE_LINE = re.compile(rf"(?im)^[ \t]*({LINE})[ \t.:]+(?P<ditto>\|\|[ \t]+\|\|[ \t]+)?(?=\S)")
IRREGULAR = re.compile(rf"(?im)^[ \t]*{TIME}\s+\d{{1,2}}\s+((?:\d|\d{{3}})CV\d{{5,8}})\b")
ACTION = re.compile(r"(?i)\b(?:grant(?:ed|s)|den(?:ied|ies)|ordered|continued|off calendar|sustained|overruled|moot)\b")


def numbers(text: str) -> tuple[str, ...]:
    def normalized(value: str) -> str:
        if re.match(r"\d{4}-\d-", value):
            return re.sub(r"\s", "", value.upper())
        return re.sub(r"[^A-Z0-9]", "", value.upper())
    return tuple(dict.fromkeys(normalized(m[0]) for m in DOCKET.finditer(text)))


@dataclass(frozen=True)
class Section:
    start: int
    body: int
    end: int
    cases: tuple[str, ...]
    title: str
    detail: bool
    inline: bool = False


def _inline_decisions(text, blocks, limit):
    """Catch self-contained decisions printed in otherwise empty docket cells.

    Keep an irregular printed number verbatim. A ditto mark repeats the
    preceding table cell. Without that evidence the docket stays empty.
    """
    if not blocks or not limit:
        return
    rows = [b for b in blocks if not b.detail]
    for pattern in (TABLE_LINE, IRREGULAR):
        for m in pattern.finditer(text, 0, limit):
            if any(b.start <= m.start() < b.end for b in rows):
                continue
            prior = next((b for b in reversed(rows) if b.end <= m.start()), None)
            if not prior:
                continue
            end = next((b.start for b in rows if b.start > m.start()), limit)
            if boundary := BREAK.search(text, m.end(), end):
                end = boundary.start()
            raw = text[m.end():end].rstrip()
            if not ACTION.search(raw) or DOCKET.search(raw):
                continue
            cases, title, start = (), "", m.start()
            if pattern == IRREGULAR:
                cases, start = (m[1],), m.start(1)
            elif m["ditto"]:
                gap = text[prior.end:m.start()]
                if not re.sub(r"(?i)LINE \d+[\s|]+", "", gap).strip():
                    cases = prior.cases
            elif m[1].lower().startswith("lines"):
                span = re.search(r"(?i)lines\s+(\d+)\s*[-–]\s*(\d+)\s*$",
                                 text[max(0, prior.start - 60):prior.start])
                labels = [int(s) for s in re.findall(r"\d+", m[1])]
                if span and all(int(span[1]) <= n <= int(span[2]) for n in labels):
                    cases = prior.cases
            elif re.match(r"(?i)(?:for complete|for tentative|below|to see)\b", raw):
                continue
            elif caption := re.match(r"(?is)(.{3,120}?\s+v(?:s)?\.?\s+.{2,90}?)\s*\n\s*MOTION\b", raw):
                title = " ".join(caption[1].split())
            yield Section(start, m.end(), m.end() + len(raw), cases, title, True, True)


def _heading(page: str) -> tuple[int, int, tuple[str, ...], str] | None:
    """Read the label from the page heading, including empty calendar slots."""
    first = len(page) - len(page.lstrip())
    match = CALENDAR.match(page)
    plain = PLAIN_LINE.match(page)
    if not match and plain and (
        CASE_NAME.search(page[plain.end():plain.end() + 110])
        or re.match(rf"(?i)\s*[^\n]{{3,145}}\s*\n\s*{NUMBER}", page[plain.end():])
        or re.match(r"(?i)\s*Matter off calendar\b", page[plain.end():])
    ):
        match = plain
    if match:
        start = match.start()
        rest = match.end()
    elif re.match(r"(?i)Case (?:Names?\b|Nos?\.\s*:|Number:)", page[first:first + 65]):
        start = rest = first
    else:
        return None
    head = page[rest:rest + 850]
    name = CASE_NAME.search(head, 0, 180)
    label = LABEL.search(head, 0, 780 if "SUPERIOR COURT" in head[:80] else 440)
    if label and label[0].strip().casefold() == "case:" and not DOCKET.match(head[label.end():].lstrip()):
        name = label
        label = LABEL.search(head, label.end(), 440)
    if label:
        name_text = head[name.end():label.start()] if name and name.end() < label.start() else ""
        if not name and match and label.start() < 180 and re.search(r"(?i)\bv(?:s)?\.? ", head[:label.start()]):
            name_text = head[:label.start()]
        title = " ".join(name_text.split()).strip(" :")
        if not title and "SUPERIOR COURT" in head[:label.start()]:
            caption = re.search(r"(?is)COUNTY OF SANTA CLARA\s+(.{5,230})$", head[:label.start()])
            if caption and re.search(r"(?i)\bv\.?\s", caption[1]):
                title = " ".join(caption[1].split())
        docket = re.match(rf"\s*(?:1-)?({NUMBER})", head[label.end():], re.I)
        if not docket and DOCKET.fullmatch(title):
            # A reversed pair of labels occurs in probate packets.
            tail = head[label.end():].split("\n", 1)[0]
            return start, rest + label.end() + len(tail), numbers(title), " ".join(tail.split())
        if not docket:
            return start, rest, (), ""
        end = label.end() + docket.end()
        if re.search(r"(?i)nos\b|numbers\b", label[0]):
            while more := re.match(rf"\s*(?:,|and|&|/)\s*(?:1-)?{NUMBER}", head[end:], re.I):
                end += more.end()
        nums = numbers(head[label.end():end])
        if name and name.start() >= end and not head[end:name.start()].strip():
            tail = head[name.end():].lstrip().split("\n", 1)[0]
            title = " ".join(tail.split())
            end = head.find(tail, name.end()) + len(tail)
        return start, rest + end, nums, title
    # A few calendars use an unlabelled number on a line after the title.
    if match and (docket := DOCKET.search(head[:240])):
        prefix = head[name.end() if name and name.start() < docket.start() else 0:docket.start()].strip()
        title = " ".join(prefix.split()) if re.search(r"(?i)\bv(?:s)?\.? ", prefix) else ""
        return start, rest + docket.end(), numbers(docket[0]), title
    if name:
        tail = head[name.end():].lstrip().split("\n", 1)[0]
        return start, rest + head.find(tail, name.end()) + len(tail), (), " ".join(tail.split())
    return start, rest, (), ""


def sections(pages: list[str]) -> tuple[str, list[int], list[Section]]:
    text = "\n\n".join(pages)
    offsets = []
    pending = []
    pos = 0
    for page in pages:
        offsets.append(pos)
        starts = sorted({m.start() for pattern in (CALENDAR, EMPTY) for m in pattern.finditer(page)})
        if not starts or starts[0] > 0:
            starts.insert(0, 0)
        for a, b in zip(starts, starts[1:] + [len(page)]):
            fragment = page[a:b]
            # Occasionally the line and caption are at the very bottom of
            # one page, with the matching case label at the top of the next.
            if (b == len(page) and len(fragment) < 240 and CALENDAR.match(fragment)
                    and re.match(r"(?i)\s*Case (?:No\.?|Number)\b", text[pos + b:pos + b + 60])):
                fragment = text[pos + a:pos + b + 200]
            heading = _heading(fragment)
            if heading:
                start, end, cases, title = heading
                if not cases and len(fragment.strip()) > 30:
                    # Some captions omit the number or display only its last
                    # digits. Require one matching index entry in this PDF.
                    short = re.search(r"(?i)\bCase No\.?\s*:?\s*(\d{6})\b", fragment[:250])
                    line = re.match(r"(?i)\s*(?:Calendar )?Line (\d{1,3})\b", fragment)
                    index = text[:pending[0][0]] if pending else text[:pos]
                    refs = set()
                    for m in ENTRY.finditer(index):
                        if short and m["number"].endswith(short[1]):
                            refs.add(m["number"])
                        elif not short and line and re.match(rf"(?i)\s*(?:Line\s+)?{line[1]}\b", m[0]):
                            ref = index[m.end():m.end() + 190]
                            if re.search(rf"(?i)(?:see|scroll(?: down)? to|click on) +line *{line[1]}\b", ref):
                                refs.add(m["number"])
                    if len(refs) == 1:
                        cases = numbers(refs.pop())
                        end = short.end() if short else end
                pending.append((pos + a + start, pos + a + end, cases, title, True))
        pos += len(page) + 2
    # An individual titled decision can cite other cases by number further
    # down page one. Its caption, not those citations, owns the document.
    if not pending and pages and re.search(r"(?i)\bTENTATIVE (DECISION|RULING)\s+Date:", pages[0][:100]):
        name = re.search(r"(?i)\bSet For:[^\n]+\n\s*([^\n]+)", pages[0][:340])
        if name and (nums := numbers(pages[0][:name.end()])) and len(nums) == 1:
            title = re.sub(rf"\s*\({NUMBER}\).*", "", name[1], flags=re.I).strip()
            if re.search(r"(?i) v(?:s)?\.? ", title):
                pending.append((0, name.end(), nums, title, True))
    # Entries in the table of contents serve as decisions only when there
    # is no matching signed or numbered section later in the packet.
    limit = pending[0][0] if pending else len(text)
    # A few calendars refer to an otherwise uncaptioned decision explicitly
    # by line. Demand a unique reference and the same complete line sequence.
    refs = defaultdict(set)
    table = list(ENTRY.finditer(text, 0, limit))
    for i, m in enumerate(table):
        stop = table[i + 1].start() if i + 1 < len(table) else limit
        for ref in INDEX_POINTER.finditer(text, m.end(), min(stop, m.end() + 260)):
            key = tuple(re.findall(r"\d+", ref[1]))
            refs[key].add(numbers(m["number"]))
    if refs:
        for line in BARE_LINE.finditer(text, table[-1].end(), limit):
            key = tuple(re.findall(r"\d+", line[1]))
            if len(refs[key]) == 1 and not DOCKET.match(text[line.end():].lstrip()):
                pending.append((line.start(), line.end(), next(iter(refs[key])), "", True))
    limit = min((p[0] for p in pending), default=limit)
    for m in ENTRY.finditer(text, 0, limit):
        pending.append((m.start(), m.end("number"), numbers(m["number"]), "", False))
    # On some tables the time and line number cells are empty. A separate
    # row beginning with a number followed by a caption still has a boundary.
    for m in re.finditer(rf"(?im)^[ \t]*({NUMBER})[ \t]+(?=[A-Z])", text[:limit]):
        if any(x[0] <= m.start(1) < x[1] for x in pending):
            continue
        if re.search(r"(?i)\bv(?:s)?\.?\s", text[m.end():m.end() + 80]):
            pending.append((m.start(1), m.end(1), numbers(m[1]), "", False))
    pending.sort()
    results = []
    for i, (start, body, cases, title, detail) in enumerate(pending):
        if not cases:
            continue
        end = pending[i + 1][0] if i + 1 < len(pending) else len(text)
        if not detail and (boundary := BREAK.search(text, body, end)):
            end = boundary.start()
        if not detail:
            # Exclude the row's calendar sequence from its ruling text.
            docket = DOCKET.search(text, start, body)
            start = docket.start()
        if detail and (blank := TRAILER.search(text, body, end)):
            end = blank.start()
        end = start + len(text[start:end].rstrip())
        if end > body:
            results.append(Section(start, body, end, cases, title, detail))
    additions = list(_inline_decisions(text, results, limit))
    return text, offsets, sorted(results + additions, key=lambda b: b.start)


def standalone(pages):
    """Read a captioned individual order without a calendar or line table."""
    text = "\n\n".join(pages).strip()
    top = text[:900]
    if re.search(r"(?i)calendar line|law and motion tentative rulings", top):
        return None
    # Some probate decisions have no docket printed anywhere on the page.
    probate = re.search(
        r"(?is)\bIN THE MATTER OF\s*:?\s*(.{4,280}?)\s+"
        r"(?:Case No\.\s*(?P<num>" + NUMBER + r"(?:\s*\(lead case,\s*consolidated with\s*" + NUMBER +
        r"\))?)\s+)?(?P<intro>INTRODUCTION\b)", top,
    )
    if probate and re.search(r"(?i)\b(?:ten[ta]*ive|superior court)\b", top[:probate.start()]):
        title = " ".join(probate[1].split())
        if not re.search(r"(?i)\bcase no\b", title) and (probate["num"] or not DOCKET.search(top)):
            return " / ".join(numbers(probate["num"] or "")), title, text[probate.start("intro"):]
    if re.match(r"(?i)^SUPERIOR COURT OF THE STATE OF CALIFORNIA", top):
        court = re.search(r"(?is)COUNTY OF SANTA CLARA\s+(.{3,90}?)\s*\)\s*Case No\.\s*(" + NUMBER + r")", top)
        parties = re.search(r"(?is)\bvs\.\s*\)\s*Tentative Ruling[^\n]*\n(?:\s*\)[^\n]*\n)*"
                            r"([^)]{2,180}(?:\)[ \t]*\n[^)]{2,100})?)\s*\)\s*Defendant", top)
        if court and parties:
            other = " ".join(parties[1].replace(")", " ").split()).strip(" ,")
            title = court[1].strip(" ,") + " vs. " + other
            return court[2], title, text[parties.end():].lstrip(" )\n")
    return None


def _outcome(body: str, classify):
    """Use an explicit closing disposition before narrative references."""
    closings = list(CLOSE.finditer(body))
    if closings:
        tail = body[closings[-1].end():].strip()
        if 12 <= len(tail) <= 3200:
            body = tail
    if re.search(r"\b(?:GRANTED|SUSTAINED)\b", body, re.I) and re.search(r"\b(?:DENIED|OVERRULED)\b", body, re.I):
        return "other", "ABSENT OBJECTION" in body.upper(), None
    return classify(body)


def _title_rest(text: str, title: str) -> str:
    if title:
        label = r"\s+".join(map(re.escape, title.split()))
        match = re.match(label + r"(?=\s|$)", text)
        if match:
            return text[match.end():].strip()
    return text


def _index_conflicts(text, blocks):
    """An index and its numbered decision occasionally print different dockets.

    Require a unique, explicit link to the same line and a near-identical
    docket. Keep the printed decision's number, retaining the former link.
    """
    targets = defaultdict(set)
    for b in blocks:
        if b.detail and not b.inline and len(b.cases) == 1:
            line = re.match(rf"(?i)\s*(?:{TIME}\s+)?(?:Calendar\s+)?{LINE}\b", text[b.start:b.body])
            if line:
                targets[re.findall(r"\d+", line[0].lower().split("line")[-1])[0]].add(b.cases)
    conflicts = {}
    for b in blocks:
        if b.detail or len(b.cases) != 1:
            continue
        ref = text[b.body:b.end]
        line = re.search(r"(?i)(?:scroll|click|see)[^.\n]{0,45}?\blines?\s*#?\s*(\d+)\b", ref)
        if not line or len(targets[line[1]]) != 1:
            continue
        key = next(iter(targets[line[1]]))
        a, other = b.cases[0], key[0]
        if a == other or a[:4] != other[:4]:
            continue
        if len(a) > len(other):
            a, other = other, a
        if len(a) == len(other):
            diff = [i for i, c in enumerate(a) if c != other[i]]
            close = len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                       and a[diff[0]:diff[1]+1] == other[diff[0]:diff[1]+1][::-1])
        else:
            close = any(a == other[:i] + other[i + 1:] for i in range(4, len(other)))
        if not close and len(a) == len(other) and len(diff) == 2:
            # Two digits can differ when the line and entire caption agree.
            names = [d.title for d in blocks if d.detail and d.cases == key and d.title]
            caption = lambda s: re.sub(r"\W+", "", s).casefold()
            close = any(len(caption(t)) > 24 and caption(ref).startswith(caption(t)) for t in names)
        if close:
            conflicts[b.cases] = key
    return conflicts


def original_position(match: Ruling | None, choices: list[Section], text: str, offsets: list[int]) -> int:
    """Bind an existing ID to its actual motion when a case appears repeatedly."""
    if match is None or len(choices) == 1:
        return 0
    pos = text.find(match.full_text, offsets[match.page_start - 1])
    if pos < 0:
        pos = text.find(match.full_text[:80], offsets[match.page_start - 1])
    if pos < 0:
        pos = offsets[match.page_start - 1]
    end = pos + len(match.full_text)

    def overlap(i):
        section = choices[i]
        return max(0, min(section.end, end) - max(section.start, pos)), -abs(section.start - pos)

    i = max(range(len(choices)), key=overlap)
    # If the same line is printed twice, it is emitted at the first location.
    key = "".join(text[choices[i].start:choices[i].end].split())
    for j, other in enumerate(choices[:i]):
        if key == "".join(text[other.start:other.end].split()):
            return j
    return i


def reconcile(pages: list[str], old: list[Ruling], *, split, classify, layout=None, fallback=None,
              calendar_notes=None) -> tuple[list[Ruling], dict]:
    """Keep every unambiguous permanent ID, and map split packet links to choices."""
    if not old and fallback is None:
        return old, {}
    text, offsets, blocks = sections(pages)
    if not blocks:
        # Standalone probate orders can lack calendar lines altogether.
        if len(old) == 1 and not old[0].case_title:
            m = re.search(r"(?is)\bin\s+the\s+matter\s+of\s*:?\s*(.{2,210}?)\s*\bcase\s+no\.?", pages[0])
            if m:
                old = [replace(old[0], case_title=" ".join(m[1].split()))]
        return [replace(r, parser_version=VERSION) for r in old], {}
    prior = {numbers(r.case_number): r for r in old if numbers(r.case_number)}
    details = {c for block in blocks if block.detail and not block.inline for c in block.cases}
    conflicts = _index_conflicts(text, blocks)
    index_titles = {}
    by_number = defaultdict(list)
    for b in blocks:
        if not b.detail and layout:
            page = str(bisect_right(offsets, b.start))
            title = _table_title(layout.get(page), b.cases, text[b.body:b.end].strip())
            if title:
                index_titles[b.start] = title
                index_titles.setdefault(b.cases, title)
        if b.detail or (not details.intersection(b.cases) and b.cases not in conflicts):
            if not b.detail and b.cases in by_number:
                caption = index_titles.get(b.cases)
                if caption and " ".join(text[b.body:b.end].split()) == caption:
                    # A continuation can end with a repeated caption cell.
                    continue
            by_number[b.cases].append(b)
    output = []
    # The court sometimes prints the same entry on several consecutive
    # calendar lines. Keep one decision and include every page it occupies.
    printed = {}
    aliases = {}
    new_index = max((r.ruling_index for r in old), default=0)
    for key, choices in by_number.items():
        match = prior.get(key)
        keep = original_position(match, choices, text, offsets)
        for j, block in enumerate(choices):
            base = match if j == keep else None
            template = base or (old[0] if old else fallback)
            raw = text[block.start:block.end].strip()
            identity = key, " ".join(raw.split())
            start_page = bisect_right(offsets, block.start)
            end_page = bisect_right(offsets, block.end - 1)
            if identity in printed:
                pos = printed[identity]
                if start_page <= output[pos].page_end + 1:
                    output[pos] = replace(output[pos], page_end=max(output[pos].page_end, end_page))
                    continue
            rest = text[block.body:block.end].strip()
            title = block.title or index_titles.get(block.start if not block.detail else key, "")
            if not title and base and "-consolidated" not in base.style and base.case_title and base.case_title in " ".join(raw.split()):
                title = base.case_title
            description = _title_rest(rest, title)
            extracted, motion, body = split(description.splitlines(), title)
            if not title and not (block.inline and not block.cases):
                title = extracted
            if not block.title and re.search(r"(?i)\bv(?:s)?[. ]", title):
                candidate = re.split(
                    r"(?i)\s+(?=(?:tentative order on|order on motion|order of examination|motion to|motion for|"
                    r"hearing on|hearing(?=:)|petition for|plaintiff (?:moves|requests)|off calendar)\b)",
                    title, maxsplit=1,
                )[0]
                if candidate != title and _title_rest(rest, candidate) != rest:
                    title = candidate
                    description = _title_rest(rest, title)
                    _, motion, body = split(description.splitlines(), title)
            if re.match(r"(?i)^motion (to|for)\b", title) and description.startswith(title):
                motion = title
                title = ""
                body = description[len(motion):].strip()
            if not title and not base and not motion and not block.detail:
                continue
            if motion and re.search(r"(?i)(?:\b(?:and|to|for|on|in|of|the|a|at|by|an)|,)$", motion):
                # A wrapped motion heading is not a complete label. Preserve
                # the full paragraph in the disposition even if no label fits.
                paragraph = re.split(r"\n\s*\n|(?<=\.)\s+(?=[A-Z])", description, maxsplit=1)[0]
                motion = " ".join(paragraph.split())
                body = description
            if motion and (len(motion) > 190 or re.search(
                r"(?i)\b(?:granted|denied|continued|ordered|sustained|overruled|moves this court)\b", motion
            )):
                motion = ""
                body = description
            if not body or body not in raw:
                body = description
            if block.inline:
                body = description
                if motion and re.match(r"(?i)(?:in light of|off calendar|on [A-Z][a-z]+ \d)", motion):
                    motion = ""
            if base and base.outcome_text and base.outcome_text in description and len(base.outcome_text) >= len(body):
                body = base.outcome_text
            outcome, conditional, continued = _outcome(body or rest, classify)
            if base:
                rid, index, number = base.ruling_id, base.ruling_index, base.case_number
            else:
                new_index += 1
                index, number = new_index, " / ".join(key)
                token = f"{template.source_sha256}:section:{block.start}:{number}"
                rid = hashlib.sha256(token.encode()).hexdigest()[:32]
            printed[identity] = len(output)
            if calendar_notes is not None and block.detail:
                for entry in blocks:
                    if entry.detail:
                        continue
                    if conflicts.get(entry.cases) == key:
                        reason = "different"
                    elif entry.cases == key and not numbers(raw[:block.body - block.start]):
                        reason = "index_only"
                    else:
                        continue
                    calendar_notes[rid] = {
                        "case_number": " / ".join(entry.cases),
                        "page": bisect_right(offsets, entry.start),
                        "reason": reason,
                    }
                    break
            output.append(replace(
                template, ruling_id=rid, ruling_index=index, case_number=number,
                case_title=title, full_text=raw, motion_type=motion,
                outcome_text=body, outcome=outcome, conditional=conditional,
                continued_to=continued, parser_version=VERSION,
                page_start=start_page, page_end=end_page,
                style=template.style.removesuffix("-consolidated") + ("-consolidated" if len(key) > 1 else ""),
            ))

    current = {x.ruling_id for x in output}
    for row in old:
        if row.ruling_id in current:
            continue
        parts = set(numbers(row.case_number))
        related = [x for x in output if parts.intersection(numbers(x.case_number))]
        if not related and numbers(row.case_number) in conflicts:
            key = conflicts[numbers(row.case_number)]
            related = [x for x in output if key == numbers(x.case_number)]
        # A mention of another docket in a citation, exhibit list or motion
        # is part of the decision containing it. Retain an old link to the
        # underlying decision instead of inventing a second ruling.
        if not related:
            related = [x for x in output if x.page_start <= row.page_start <= x.page_end
                       and parts and parts.issubset(numbers(x.full_text))]
        if not related and row.full_text:
            pos = text.find(row.full_text, offsets[row.page_start - 1])
            for b in blocks:
                if not b.detail and b.start <= pos < b.end:
                    related = [x for x in output if numbers(x.case_number) == b.cases]
                    break
        if related:
            aliases[row.ruling_id] = [x.ruling_id for x in related]
            continue
        output.append(row)
    return sorted(output, key=lambda x: x.ruling_index), aliases


def page_text(page):
    """Read text and the geometry of calendar cells in the same PDF pass."""
    pieces = []
    edges = Counter()

    def visit(value, cm, tm, font, size):
        if not value.strip():
            return
        x = round(tm[4] * cm[0] + tm[5] * cm[2] + cm[4])
        y = round(tm[4] * cm[1] + tm[5] * cm[3] + cm[5])
        pieces.append((x, y, value.strip()))

    def rule(op, args, cm, tm):
        if op != b"re" or len(args) != 4:
            return
        x, y, width, height = map(float, args)
        if 0 < width < 5 and abs(height) > 8:
            edges[round(cm[0] * x + cm[2] * y + cm[4])] += 1

    text = page.extract_text(visitor_text=visit, visitor_operand_before=rule) or ""
    if not DOCKET.search(text):
        return text, None
    return text, (pieces, [x for x, n in edges.items() if n >= 2])


def _table_title(layout, key, rest):
    """Take a title only from the cell between the case and ruling columns.

    Some PDF generators split words into several runs. Use the runs solely
    to bound an exact prefix of the page's extracted text.
    """
    if not layout:
        return ""
    pieces, edges = layout
    columns = Counter(x for x, _, _ in pieces)
    for i, (x, y, token) in enumerate(pieces):
        if not 15 <= x <= 185 or not re.search(r"\d", token[:20]):
            continue
        docket = DOCKET.search(token[:40])
        # A docket can itself be split across PDF runs.
        while not docket and i + 1 < len(pieces) and len(token) < 21:
            col, bottom, more = pieces[i + 1]
            wrap = token.endswith("-") and more.isdigit() and 0 < y - bottom <= 20 and abs(col - x) < 22
            if not wrap and not (x < col < 185 and abs(bottom - y) <= 2 and re.fullmatch(r"[\dA-Z-]+", more)):
                break
            token += more
            i += 1
            docket = DOCKET.search(token)
        if not 15 <= x <= 185 or not docket or numbers(docket[0]) != key:
            continue
        if docket.start() and not re.fullmatch(r"(?i)(?:LINE\s*)?[\s\d:.–-]+", token[:docket.start()]):
            continue
        if i + 1 == len(pieces):
            break
        inline = token[docket.end():].strip()
        if inline:
            # The line number may be in the same run as the docket.
            lead = next((col for col, n in columns.most_common()
                         if x + 30 <= col <= 220 and n >= 2), x + 60)
        else:
            lead = pieces[i + 1][0]
        if not x + 20 <= lead <= 230:
            continue
        boundary = min((col for col in edges if lead + 55 <= col <= 440), default=None)
        if boundary is None:
            boundary = next((col for col, n in columns.most_common()
                             if lead + 55 <= col <= 440 and n >= 2), lead + 56)
        lines = [inline] if inline else []
        for col, bottom, value in pieces[i + 1:i + 38]:
            if col < lead - 7 or col >= boundary - 2 or abs(y - bottom) > 200:
                break
            lines.append(value)
        chars = "".join("".join(lines).split())
        if not 2 < len(chars) <= 250:
            continue
        end = 0
        for j, char in enumerate(re.finditer(r"\S", rest)):
            if char[0] != chars[j]:
                break
            if j + 1 == len(chars):
                end = char.end()
                break
        if end and end < len(rest) and rest[end].isspace():
            return " ".join(rest[:end].split())
    return ""
