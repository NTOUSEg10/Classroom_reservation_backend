import asyncio
from pathlib import Path

import cv2
import numpy as np
import pytest

pytestmark = pytest.mark.asyncio

PHOTO = (
    Path(__file__).parent / "fixtures" / "floor-plans" / "eng2a-2f.jpg"
).read_bytes()
SQUARE = [[10, 10], [110, 10], [110, 90], [10, 90]]


async def add_rooms(db, *codes):
    for code in codes:
        await db.execute(
            """INSERT INTO rooms(code,name,building,floor,location_text)
            VALUES($1,$1,'資工系館',2,'')""",
            code,
        )


def plan(**changes):
    body = {
        "label": "資工系館 2F",
        "building_codes": ["INS"],
        "floor": 2,
        "view_box": [0, 0, 400, 300],
        "shapes": [
            {
                "kind": "room",
                "x": 10,
                "y": 10,
                "w": 100,
                "h": 80,
                "label": "201",
            },
            {
                "kind": "closed",
                "x": 120,
                "y": 10,
                "w": 60,
                "h": 80,
                "label": "機房",
            },
        ],
        "rooms": [{"code": "INS201", "points": SQUARE}],
        "photo": None,
    }
    body.update(changes)
    return body


async def upload(api, auth, user, content=PHOTO, mime="image/jpeg"):
    return await api.post(
        "/api/admin/floor-plans/photos",
        headers=auth.headers(user),
        files={"file": ("plan.jpg", content, mime)},
    )


async def test_photo_upload_squares_up_drafts_rooms_and_keeps_both_images(
    api, auth, admin
):
    response = await upload(api, auth, admin)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sign_found"] is True
    assert body["width"] > body["height"] > 0
    assert len(body["rooms"]) >= 8
    assert all(len(room) == 4 for room in body["rooms"])
    assert body["url"].startswith("https://fixture.supabase.co/storage/v1/")
    photo = body["photo"]
    assert auth.objects[f"floor-plan-photos/{photo}/original.jpg"] == PHOTO
    assert auth.objects[f"floor-plan-photos/{photo}/plan.jpg"].startswith(
        b"\xff\xd8\xff"
    )
    assert auth.objects[f"floor-plan-photos/{photo}/lines.png"].startswith(
        b"\x89PNG"
    )
    assert body["lines_url"].startswith("https://fixture.supabase.co/")
    x, y, w, h = body["crop"]
    assert (
        0 <= x and 0 <= y and x + w <= body["width"] and y + h <= body["height"]
    )
    # A 15 MB photo takes seconds to send: not the 1.5 s auth timeout.
    for name in ("original.jpg", "plan.jpg", "lines.png"):
        assert auth.object_timeouts[f"floor-plan-photos/{photo}/{name}"] >= 30


async def test_photo_upload_is_for_admins_and_real_photos_only(
    api, auth, admin, borrower
):
    assert (await upload(api, auth, borrower)).status_code == 403
    for content, mime in [
        (b'<svg onload="alert(1)"></svg>', "image/svg+xml"),
        (b"\xff\xd8\xff" + bytes(64), "image/jpeg"),
        (b"\xff\xd8\xff" + bytes(15 * 1024 * 1024), "image/jpeg"),
    ]:
        response = await upload(api, auth, admin, content, mime)
        assert response.status_code == 422, response.text
    assert auth.objects == {}


async def test_photo_with_no_rooms_found_is_refused_and_not_stored(
    api, auth, admin
):
    blank = cv2.imencode(".png", np.full((300, 400, 3), 255, np.uint8))[1]
    response = await upload(api, auth, admin, blank.tobytes(), "image/png")
    assert response.status_code == 422, response.text
    assert "沒找到任何房間" in response.json()["detail"]
    assert auth.objects == {}


async def test_grab_finds_the_room_under_a_click(api, auth, admin):
    uploaded = (await upload(api, auth, admin)).json()
    room = uploaded["rooms"][0]
    x = (room[0][0] + room[2][0]) / 2
    y = (room[0][1] + room[2][1]) / 2
    route = f"/api/admin/floor-plans/photos/{uploaded['photo']}/grab"
    grabbed = await api.post(
        route, headers=auth.headers(admin), json={"x": x, "y": y}
    )
    assert grabbed.status_code == 200, grabbed.text
    assert grabbed.json()["points"] == room

    outside = await api.post(
        route,
        headers=auth.headers(admin),
        json={"x": uploaded["width"] + 1, "y": 1},
    )
    assert outside.status_code == 422


async def test_grab_reloads_a_photo_from_storage(api, auth, admin):
    uploaded = (await upload(api, auth, admin)).json()
    api._transport.app.state.plan_photos.clear()
    room = uploaded["rooms"][0]
    grabbed = await api.post(
        f"/api/admin/floor-plans/photos/{uploaded['photo']}/grab",
        headers=auth.headers(admin),
        json={
            "x": (room[0][0] + room[2][0]) / 2,
            "y": (room[0][1] + room[2][1]) / 2,
        },
    )
    assert grabbed.status_code == 200, grabbed.text
    missing = await api.post(
        "/api/admin/floor-plans/photos/00000000-0000-4000-8000-000000000000/grab",
        headers=auth.headers(admin),
        json={"x": 1, "y": 1},
    )
    assert missing.status_code == 404


async def test_saved_plan_is_public_and_replaces_its_rooms(
    api, db, auth, admin
):
    await add_rooms(db, "INS201", "INS203")
    photo = "3f1c2d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
    saved = await api.put(
        "/api/admin/floor-plans/ins-2f",
        headers=auth.headers(admin),
        json=plan(photo=photo),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["id"] == "ins-2f"
    assert saved.json()["photo"] == photo

    moved = [[20, 10], [120, 10], [120, 90], [20, 90]]
    again = await api.put(
        "/api/admin/floor-plans/ins-2f",
        headers=auth.headers(admin),
        json=plan(
            label="資工系館 2F（改）",
            rooms=[{"code": "INS203", "points": moved}],
        ),
    )
    assert again.status_code == 200, again.text
    (public,) = (await api.get("/api/floor-plans")).json()["items"]
    assert public["label"] == "資工系館 2F（改）"
    assert public["photo"] is None
    assert public["rooms"] == [{"code": "INS203", "points": moved}]
    assert public["shapes"][1] == {
        "kind": "closed",
        "x": 120,
        "y": 10,
        "w": 60,
        "h": 80,
        "label": "機房",
    }
    assert (
        await db.fetchval(
            "SELECT count(*) FROM audit_logs WHERE action='floor_plan_saved'"
        )
        == 2
    )


async def test_save_refuses_unknown_rooms_and_rooms_on_another_plan(
    api, db, auth, admin
):
    await add_rooms(db, "INS201")
    headers = auth.headers(admin)
    unknown = await api.put(
        "/api/admin/floor-plans/ins-2f",
        headers=headers,
        json=plan(rooms=[{"code": "INS999", "points": SQUARE}]),
    )
    assert unknown.status_code == 422
    assert "INS999" in unknown.json()["detail"]

    assert (
        await api.put(
            "/api/admin/floor-plans/ins-2f", headers=headers, json=plan()
        )
    ).status_code == 200
    taken = await api.put(
        "/api/admin/floor-plans/ins-2f-copy", headers=headers, json=plan()
    )
    assert taken.status_code == 409
    assert "INS201" in taken.json()["detail"]
    assert "資工系館 2F" in taken.json()["detail"]


async def test_save_validates_the_plan(api, db, auth, admin):
    await add_rooms(db, "INS201")
    headers = auth.headers(admin)
    for plan_id, body in [
        ("Bad Id", plan()),
        ("ins-2f", plan(building_codes=["INSX"])),
        ("ins-2f", plan(rooms=[{"code": "EE2201", "points": SQUARE}])),
        ("ins-2f", plan(rooms=[{"code": "INS201", "points": SQUARE[:3]}])),
        ("ins-2f", plan(view_box=[0, 0, 0, 300])),
        ("ins-2f", plan(photo="../../etc/passwd")),
        (
            "ins-2f",
            plan(rooms=[{"code": "INS201", "points": SQUARE}] * 2),
        ),
    ]:
        response = await api.put(
            f"/api/admin/floor-plans/{plan_id}", headers=headers, json=body
        )
        assert response.status_code in {404, 422}, (plan_id, body)
    assert await db.fetchval("SELECT count(*) FROM floor_plans") == 0


async def test_only_admins_save_or_delete_plans(api, db, auth, admin, borrower):
    await add_rooms(db, "INS201")
    route = "/api/admin/floor-plans/ins-2f"
    assert (
        await api.put(route, headers=auth.headers(borrower), json=plan())
    ).status_code == 403
    assert (
        await api.put(route, headers=auth.headers(admin), json=plan())
    ).status_code == 200
    assert (
        await api.delete(route, headers=auth.headers(borrower))
    ).status_code == 403

    assert (
        await api.delete(route, headers=auth.headers(admin))
    ).status_code == 204
    assert (await api.get("/api/floor-plans")).json() == {"items": []}
    assert await db.fetchval("SELECT count(*) FROM room_plan_shapes") == 0
    assert (
        await api.delete(route, headers=auth.headers(admin))
    ).status_code == 404


async def test_simultaneous_saves_cannot_take_a_room_from_another_plan(
    api, db, auth, admin
):
    # Another admin is saving INS201 onto ins-3f: not yet committed, so this
    # request's check cannot see it, and the room must not silently move.
    await add_rooms(db, "INS201")
    rival = db.transaction()
    await rival.start()
    try:
        await db.execute(
            """INSERT INTO floor_plans(id,label,building_codes,floor,view_box,shapes)
            VALUES('ins-3f','資工系館 3F','{INS}',3,'{0,0,400,300}','[]')"""
        )
        await db.execute(
            """INSERT INTO room_plan_shapes(room_code,floor_plan_id,points)
            VALUES('INS201','ins-3f',$1::jsonb)""",
            "[[0,0],[1,0],[1,1],[0,1]]",
        )
        request = asyncio.create_task(
            api.put(
                "/api/admin/floor-plans/ins-2f",
                headers=auth.headers(admin),
                json=plan(),
            )
        )
        for _ in range(100):
            if await db.fetchval(
                "SELECT count(*) FROM pg_locks WHERE NOT granted"
            ):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("the save never waited on the rival save")
    except BaseException:
        await rival.rollback()
        raise
    await rival.commit()

    response = await request
    assert response.status_code == 409, response.text
    assert "INS201" in response.json()["detail"]
    assert "資工系館 3F" in response.json()["detail"]
    assert (
        await db.fetchval(
            "SELECT floor_plan_id FROM room_plan_shapes WHERE room_code='INS201'"
        )
        == "ins-3f"
    )
    assert not await db.fetchval(
        "SELECT count(*) FROM floor_plans WHERE id='ins-2f'"
    )


async def test_an_old_line_art_link_is_not_served_as_the_new_one(
    api, db, auth, admin
):
    await add_rooms(db, "INS201")
    headers = auth.headers(admin)
    photo = (await upload(api, auth, admin)).json()["photo"]
    first = await api.put(
        "/api/admin/floor-plans/ins-2f",
        headers=headers,
        json=plan(photo=photo, view_box=[0, 0, 400, 300]),
    )
    old_link = first.json()["lines"]
    await db.execute(
        "UPDATE floor_plans SET updated_at=updated_at-interval '1 minute'"
    )
    second = await api.put(
        "/api/admin/floor-plans/ins-2f",
        headers=headers,
        json=plan(photo=photo, view_box=[100, 50, 200, 150]),
    )
    new_link = second.json()["lines"]
    assert new_link != old_link

    stale = await api.get(old_link)
    assert stale.status_code == 404
    assert "immutable" not in stale.headers.get("cache-control", "")
    fresh = await api.get(new_link)
    assert fresh.status_code == 200
    assert "immutable" in fresh.headers["cache-control"]


async def test_line_art_is_public_cut_to_the_view_box(api, db, auth, admin):
    await add_rooms(db, "INS201")
    photo = (await upload(api, auth, admin)).json()["photo"]
    saved = await api.put(
        "/api/admin/floor-plans/ins-2f",
        headers=auth.headers(admin),
        json=plan(photo=photo, view_box=[100, 50, 400, 300]),
    )
    assert saved.status_code == 200, saved.text
    link = saved.json()["lines"]
    assert link.startswith("/api/floor-plans/ins-2f/lines.png?v=")
    listed = await api.get("/api/floor-plans")
    (public,) = listed.json()["items"]
    assert public["lines"] == link
    assert listed.headers["cache-control"] == "no-store"  # API stays private

    response = await api.get(link)  # no sign-in
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert "immutable" in response.headers["cache-control"]
    image = cv2.imdecode(
        np.frombuffer(response.content, np.uint8), cv2.IMREAD_UNCHANGED
    )
    assert image.shape == (300, 400, 4)


async def test_older_uploads_get_their_line_art_made_on_first_view(
    api, db, auth, admin
):
    await add_rooms(db, "INS201")
    photo = (await upload(api, auth, admin)).json()["photo"]
    del auth.objects[f"floor-plan-photos/{photo}/lines.png"]
    state = api._transport.app.state
    state.plan_lines.clear()
    state.plan_photos.clear()
    await api.put(
        "/api/admin/floor-plans/ins-2f",
        headers=auth.headers(admin),
        json=plan(photo=photo),
    )
    response = await api.get("/api/floor-plans/ins-2f/lines.png")
    assert response.status_code == 200
    assert "immutable" not in response.headers["cache-control"]
    assert auth.objects[f"floor-plan-photos/{photo}/lines.png"].startswith(
        b"\x89PNG"
    )


async def test_plan_without_photo_has_no_line_art(api, db, auth, admin):
    await add_rooms(db, "INS201")
    await api.put(
        "/api/admin/floor-plans/ins-2f",
        headers=auth.headers(admin),
        json=plan(),
    )
    (public,) = (await api.get("/api/floor-plans")).json()["items"]
    assert public["lines"] is None
    assert (
        await api.get("/api/floor-plans/ins-2f/lines.png")
    ).status_code == 404
    assert (await api.get("/api/floor-plans/nope/lines.png")).status_code == 404


async def test_reopening_a_photo_links_it_and_its_line_art(
    api, auth, admin, borrower
):
    photo = (await upload(api, auth, admin)).json()["photo"]
    del auth.objects[f"floor-plan-photos/{photo}/lines.png"]
    api._transport.app.state.plan_lines.clear()
    route = f"/api/admin/floor-plans/photos/{photo}"
    assert (
        await api.get(route, headers=auth.headers(borrower))
    ).status_code == 403
    links = await api.get(route, headers=auth.headers(admin))
    assert links.status_code == 200, links.text
    assert set(links.json()) == {"url", "lines_url"}
    # Uploaded before line art existed: made on the way.
    assert f"floor-plan-photos/{photo}/lines.png" in auth.objects
