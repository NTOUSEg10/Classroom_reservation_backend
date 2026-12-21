from urllib.parse import parse_qs

import httpx
import pytest

from app import course_source as source


def page(department="", *, rows=(), term="1152", number=1, pages=1, total=1):
    options = "".join(
        f'<option value="{code}"{" selected" if code == department else ""}>'
        f"{code}</option>"
        for code in ("0701", "0322", "0446")
    )
    header = "<tr><th>課程代碼</th><th>課程名稱</th><th>上課教室</th><th>上課時間</th></tr>"
    grid = "".join(
        "<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>"
        for row in rows
    )
    if not total:
        header = ""
        grid = '<tr><td colspan="12">查無符合資料!!</td></tr>'
    return (
        '<input type="hidden" name="__VIEWSTATE" value="state">'
        f'<span id="Q_PRESENT_AYEARSMS">{term}</span>'
        f'<select name="Q_FACULTY_CODE">{options}</select>'
        f'<input name="PC$PageNo" value="{number}">'
        f'<div id="PC_ACER_PAGE_DIV">共 {pages} 頁 {total} 筆</div>'
        f'<table id="DataGrid">{header}{grid}</table>'
    )


def serve(monkeypatch, *, bad_page=False):
    requests = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, text=page())
        data = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        assert "Q_PRESENT_AYEARSMS" not in data
        department = data["Q_FACULTY_CODE"]
        number = int(data["PC$PageNo"])
        requests.append((department, number))
        if department == "0446":
            return httpx.Response(200, text=page(department, pages=0, total=0))
        if department == "0322" or number == 1:
            row = ("M32015XO", "蛋白質體學", "104B", "108")
        else:
            assert data["__EVENTTARGET"] == "ReQuery"
            row = ("M32015XO", "蛋白質體學", "104B", "109")
        return httpx.Response(
            200,
            text=page(
                "0322" if bad_page and number == 2 else department,
                rows=[row],
                total=2 if department == "0701" else 1,
                pages=2 if department == "0701" else 1,
                number=number,
            ),
        )

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(source, "PAGE_SIZE", 1)
    monkeypatch.setattr(
        source,
        "course_client",
        lambda: httpx.AsyncClient(base_url=source.ORIGIN, transport=transport),
    )
    return requests


async def test_current_term_and_all_departments_are_read(monkeypatch):
    requests = serve(monkeypatch)
    assert await source.current_course_term() == "1152"
    result = await source.fetch_courses("1152")
    assert sorted(requests) == [
        ("0322", 1),
        ("0446", 1),
        ("0701", 1),
        ("0701", 2),
    ]
    assert result.slots == (
        source.CourseSlot("104B", 1, 8, "M32015XO", "蛋白質體學"),
        source.CourseSlot("104B", 1, 9, "M32015XO", "蛋白質體學"),
    )


async def test_term_change_stops_before_fetching_any_department(monkeypatch):
    requests = serve(monkeypatch)
    with pytest.raises(source.CourseTermUnavailable):
        await source.fetch_courses("1151")
    assert requests == []


async def test_failed_department_prevents_returning_a_partial_snapshot(
    monkeypatch,
):
    serve(monkeypatch, bad_page=True)
    with pytest.raises(
        source.CourseSourceError, match="different term or department"
    ):
        await source.fetch_courses("1152")
