import json
from pathlib import Path

import pytest

from scripts.import_floor_plans import import_plans, read_plans
from scripts.import_rooms import RoomImportError

SEED = Path(__file__).resolve().parents[1] / "data" / "floor-plans.json"


def plan_file(tmp_path, **changes):
    plan = {
        "id": "test-2f",
        "label": "測試館 2F",
        "building_codes": ["TST"],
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
                "kind": "corridor",
                "x": 0,
                "y": 90,
                "w": 400,
                "h": 20,
                "label": "",
            },
        ],
        "rooms": [
            {
                "code": "TST201",
                "points": [[10, 10], [110, 10], [110, 90], [10, 90]],
            }
        ],
    }
    plan.update(changes)
    path = tmp_path / "plans.json"
    path.write_text(json.dumps({"plans": [plan]}), encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_floor_plans_are_public_and_list_placed_rooms(api, db, tmp_path):
    empty = await api.get("/api/floor-plans")
    assert empty.status_code == 200
    assert empty.json() == {"items": []}

    await import_plans(db, read_plans(plan_file(tmp_path)))
    response = await api.get("/api/floor-plans")
    assert response.status_code == 200
    (plan,) = response.json()["items"]
    assert plan["id"] == "test-2f"
    assert plan["building_codes"] == ["TST"]
    assert plan["floor"] == 2
    assert plan["view_box"] == [0, 0, 400, 300]
    assert plan["shapes"][0] == {
        "kind": "room",
        "x": 10,
        "y": 10,
        "w": 100,
        "h": 80,
        "label": "201",
    }
    assert plan["rooms"] == [
        {"code": "TST201", "points": [[10, 10], [110, 10], [110, 90], [10, 90]]}
    ]


@pytest.mark.asyncio
async def test_reimport_replaces_a_plans_rooms(db, tmp_path):
    await import_plans(db, read_plans(plan_file(tmp_path)))
    moved = [[20, 10], [120, 10], [120, 90], [20, 90]]
    await import_plans(
        db,
        read_plans(
            plan_file(
                tmp_path,
                label="測試館 2F（改）",
                rooms=[
                    {"code": "TST203", "points": moved},
                ],
            )
        ),
    )
    assert (
        await db.fetchval("SELECT label FROM floor_plans") == "測試館 2F（改）"
    )
    rows = await db.fetch("SELECT room_code,points FROM room_plan_shapes")
    assert [(row["room_code"], json.loads(row["points"])) for row in rows] == [
        ("TST203", moved)
    ]


@pytest.mark.asyncio
async def test_app_role_cannot_change_floor_plans(pool):
    async with pool.acquire() as conn:
        with pytest.raises(Exception, match="permission denied"):
            await conn.execute(
                "INSERT INTO floor_plans(id,label,building_codes,floor,view_box) "
                "VALUES('x','x','{TST}',1,'{0,0,1,1}')"
            )


def test_seed_file_is_valid():
    plans = read_plans(SEED)
    assert {plan.id for plan in plans} == {"eng2a-2f", "ecg-1f"}
    codes = {room.code for plan in plans for room in plan.rooms}
    assert {"INS203", "EE2207", "ECG109"} <= codes


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"id": "Bad Id"}, "id"),
        ({"view_box": [0, 0, 0, 300]}, "view_box"),
        ({"building_codes": ["TOOLONG"]}, "3 letters"),
        (
            {"rooms": [{"code": "EE2207", "points": [[0, 0]] * 4}]},
            "does not belong",
        ),
        (
            {"rooms": [{"code": "TST201", "points": [[0, 0]] * 3}]},
            "points",
        ),
        (
            {
                "shapes": [
                    {
                        "kind": "door",
                        "x": 0,
                        "y": 0,
                        "w": 1,
                        "h": 1,
                        "label": "",
                    }
                ]
            },
            "kind",
        ),
    ],
)
def test_invalid_plans_are_rejected(tmp_path, changes, message):
    with pytest.raises(RoomImportError, match=message):
        read_plans(plan_file(tmp_path, **changes))
