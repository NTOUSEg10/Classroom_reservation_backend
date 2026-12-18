import asyncio
import base64
import re
from dataclasses import dataclass
from datetime import time
from html.parser import HTMLParser
from urllib.parse import urlencode

import httpx


PATH = "/Application/TKE/TKE22/TKE2220_01.aspx"
ENTRY = "/outside.aspx?" + urlencode(
    {"mainPage": base64.b64encode(PATH.encode("utf-16-le")).decode("ascii")}
)
ORIGIN = "https://ais.ntou.edu.tw"
PAGE_SIZE = 500
MAX_ROWS = 10_000
PERIODS = tuple(
    (time.fromisoformat(start), time.fromisoformat(end))
    for start, end in (
        ("06:20", "08:10"),
        ("08:20", "09:10"),
        ("09:20", "10:10"),
        ("10:20", "11:10"),
        ("11:15", "12:05"),
        ("12:10", "13:00"),
        ("13:10", "14:00"),
        ("14:10", "15:00"),
        ("15:10", "16:00"),
        ("16:05", "16:55"),
        ("17:30", "18:20"),
        ("18:30", "19:20"),
        ("19:25", "20:15"),
        ("20:20", "21:10"),
        ("21:15", "22:05"),
    )
)
ROOM_CODE = re.compile(r"(?=.*[A-Z])(?=.*[0-9])[A-Z0-9-]{2,32}")
SLOT_CODE = re.compile(r"([1-7])(0[0-9]|1[0-4])")


class CourseSourceError(Exception):
    pass


class CourseTermUnavailable(CourseSourceError):
    pass


@dataclass(frozen=True, order=True)
class CourseSlot:
    room_code: str
    weekday: int
    period: int
    code: str
    title: str


@dataclass(frozen=True)
class CourseSnapshot:
    slots: tuple[CourseSlot, ...]
    skipped: int


class QueryPage(HTMLParser):
    """Read the public query form, pagination, and course grid."""

    def __init__(self, source: str):
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, str] = {}
        self.rows: list[list[str]] = []
        self.pager: list[str] = []
        self._pager_depth = 0
        self._in_grid = False
        self._spans: dict[int, tuple[int, str]] = {}
        self._row: dict[int, str] | None = None
        self._cell: list[str] | None = None
        self._rowspan = 1
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "input" and attrs.get("name"):
            if attrs.get("type") == "hidden" or attrs["name"] in {
                "Q_PRESENT_AYEARSMS",
                "PC$PageNo",
            }:
                self.fields[attrs["name"]] = attrs.get("value") or ""
        if tag == "div":
            if self._pager_depth or attrs.get("id") == "PC_ACER_PAGE_DIV":
                self._pager_depth += 1
        if tag == "table" and attrs.get("id") == "DataGrid":
            self._in_grid = True
        if not self._in_grid:
            return
        if tag == "tr":
            number = len(self.rows)
            self._spans = {
                column: item
                for column, item in self._spans.items()
                if item[0] > number
            }
            self._row = {
                column: item[1] for column, item in self._spans.items()
            }
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []
            self._rowspan = int(attrs.get("rowspan") or "1")

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._pager_depth:
            self.pager.append(data)

    def handle_endtag(self, tag):
        if tag == "div" and self._pager_depth:
            self._pager_depth -= 1
        if not self._in_grid:
            return
        if (
            tag in {"td", "th"}
            and self._row is not None
            and self._cell is not None
        ):
            column = 0
            while column in self._row:
                column += 1
            self._row[column] = " ".join("".join(self._cell).split())
            if self._rowspan > 1:
                self._spans[column] = (
                    len(self.rows) + self._rowspan,
                    self._row[column],
                )
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append([self._row[i] for i in sorted(self._row)])
            self._row = None
        elif tag == "table":
            self._in_grid = False


def parse_grid(page: QueryPage, term: str, number: int):
    if page.fields.get("Q_PRESENT_AYEARSMS") != term:
        raise CourseSourceError(" AIS returned a different term")
    match = re.search(
        r"共\s*([\d,]+)\s*頁\s*([\d,]+)\s*筆", "".join(page.pager)
    )
    if not match:
        if not page.rows and "__VIEWSTATE" in page.fields:
            raise CourseTermUnavailable("No course table for this term")
        raise CourseSourceError("Missing AIS page counters")
    pages, total = (int(value.replace(",", "")) for value in match.groups())
    if total == 0:
        raise CourseTermUnavailable("No courses for this term")
    if (
        total > MAX_ROWS
        or pages != (total + PAGE_SIZE - 1) // PAGE_SIZE
        or page.fields.get("PC$PageNo") != str(number)
        or len(page.rows) - 1
        != min(PAGE_SIZE, total - (number - 1) * PAGE_SIZE)
    ):
        raise CourseSourceError("AIS course page is incomplete")
    header, *rows = page.rows
    try:
        columns = [
            header.index(name)
            for name in ("課程代碼", "課程名稱", "上課教室", "上課時間")
        ]
        return pages, total, [tuple(row[i] for i in columns) for row in rows]
    except (ValueError, IndexError) as error:
        raise CourseSourceError("Unrecognized AIS course grid") from error


async def fetch_courses(term: str) -> CourseSnapshot:
    slots = set()
    skipped = 0
    signatures = set()
    try:
        async with (
            asyncio.timeout(65),
            httpx.AsyncClient(
                base_url=ORIGIN, timeout=18, follow_redirects=False
            ) as client,
        ):
            (await client.get(ENTRY)).raise_for_status()
            response = await client.get(
                PATH, headers={"Referer": ORIGIN + ENTRY}
            )
            response.raise_for_status()
            page = QueryPage(response.text)
            if "__VIEWSTATE" not in page.fields:
                raise CourseSourceError("AIS course form is unavailable")
            number = 1
            total = None
            while True:
                fields = {
                    **page.fields,
                    "Q_PRESENT_AYEARSMS": term,
                    "Q_FACULTY_CODE": "",
                    "Q_GRADE": "",
                    "Q_CLASSID": "",
                    "PC$PageSize": str(PAGE_SIZE),
                    "PC2$PageSize": str(PAGE_SIZE),
                    "PC$PageNo": str(number),
                    "PC2$PageNo": "1",
                    "__EVENTARGUMENT": "",
                    "__EVENTTARGET": "",
                }
                if number == 1:
                    fields["QUERY_BTN1"] = "查詢"
                else:
                    fields.update(
                        __EVENTTARGET="ReQuery", ActivePageControl="PC"
                    )
                response = await client.post(
                    PATH, data=fields, headers={"Referer": ORIGIN + PATH}
                )
                response.raise_for_status()
                page = QueryPage(response.text)
                pages, reported_total, rows = parse_grid(page, term, number)
                signature = (rows[0], rows[-1])
                if signature in signatures or (
                    total is not None and total != reported_total
                ):
                    raise CourseSourceError(
                        "AIS course listing changed during sync"
                    )
                signatures.add(signature)
                total = reported_total
                for code, title, locations, periods in rows:
                    if not re.fullmatch(r"[A-Z0-9]{5,16}", code) or not title:
                        raise CourseSourceError("Invalid AIS course fields")
                    rooms = re.split("[,，]", locations)
                    times = re.split("[,，]", periods)
                    if len(rooms) != len(times):
                        skipped += max(len(rooms), len(times))
                        continue
                    for room, slot in zip(rooms, times, strict=True):
                        match = SLOT_CODE.fullmatch(slot.strip())
                        room = room.strip().upper()
                        if not ROOM_CODE.fullmatch(room) or not match:
                            skipped += 1
                            continue
                        day, period = map(int, match.groups())
                        slots.add(CourseSlot(room, day, period, code, title))
                if number == pages:
                    break
                number += 1
                await asyncio.sleep(0.35)
    except (httpx.HTTPError, TimeoutError, ValueError) as error:
        raise CourseSourceError(
            "Could not read the official course timetable"
        ) from error
    if not slots:
        raise CourseTermUnavailable("No assigned classrooms for this term")
    return CourseSnapshot(tuple(sorted(slots)), skipped)
