"""Validate traced floor plans (JSON); write only with explicit --apply."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from scripts.import_rooms import RoomImportError, apply_with_owner

MAX_BYTES = 512 * 1024
Coordinate = int | float
Point = Annotated[
    list[Annotated[int | float, Field(ge=0, le=20000)]],
    Field(min_length=2, max_length=2),
]


class Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["room", "space", "corridor", "stair", "elev", "wc", "entry"]
    x: Coordinate = Field(ge=0, le=20000)
    y: Coordinate = Field(ge=0, le=20000)
    w: Coordinate = Field(gt=0, le=20000)
    h: Coordinate = Field(gt=0, le=20000)
    label: str = Field(max_length=40)


class PlacedRoom(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str = Field(pattern=r"^[A-Z0-9][A-Z0-9._-]{0,39}$")
    points: list[Point] = Field(min_length=4, max_length=4)


class FloorPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    label: str = Field(min_length=1, max_length=100)
    building_codes: list[str] = Field(min_length=1, max_length=4)
    floor: int = Field(ge=-20, le=100)
    view_box: list[Coordinate] = Field(min_length=4, max_length=4)
    shapes: list[Shape] = Field(max_length=500)
    rooms: list[PlacedRoom] = Field(max_length=500)

    @model_validator(mode="after")
    def consistent(self):
        if self.view_box[2] <= 0 or self.view_box[3] <= 0:
            raise ValueError("view_box width and height must be positive")
        for code in self.building_codes:
            if not code.isascii() or not code.isalnum() or len(code) != 3:
                raise ValueError(f"building code {code!r} is not 3 letters")
        for room in self.rooms:
            if not room.code.startswith(tuple(self.building_codes)):
                raise ValueError(
                    f"{room.code} does not belong to {self.building_codes}"
                )
        return self


class PlanFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    note: str = ""
    plans: list[FloorPlan] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def unique(self):
        ids = [plan.id for plan in self.plans]
        codes = [room.code for plan in self.plans for room in plan.rooms]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate plan id")
        if len(set(codes)) != len(codes):
            raise ValueError("a room is placed on more than one plan")
        return self


def read_plans(path: Path) -> list[FloorPlan]:
    try:
        raw = path.read_bytes()
    except OSError:
        raise RoomImportError(f"Cannot read {path}.") from None
    if len(raw) > MAX_BYTES:
        raise RoomImportError("Floor plan file is larger than 512 KiB.")
    try:
        return PlanFile.model_validate(
            json.loads(raw.decode("utf-8-sig"))
        ).plans
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        raise RoomImportError("Floor plan file is not UTF-8 JSON.") from None
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise RoomImportError(f"{where}: {first['msg']}") from None


async def import_plans(connection, plans: list[FloorPlan]) -> None:
    """Upsert the plans; each plan's placed rooms are replaced as a whole."""
    async with connection.transaction():
        await connection.execute("SET LOCAL lock_timeout='2s'")
        await connection.execute("SET LOCAL statement_timeout='30s'")
        owner = await connection.fetchval(
            """SELECT pg_has_role(current_user,relowner,'USAGE')
               FROM pg_catalog.pg_class
               WHERE oid=to_regclass('public.floor_plans')"""
        )
        if not owner:
            raise RoomImportError(
                "Floor plan import requires the table owner role."
            )
        for plan in sorted(plans, key=lambda plan: plan.id):
            await connection.execute(
                """INSERT INTO floor_plans(id,label,building_codes,floor,view_box,shapes,updated_at)
                VALUES($1,$2,$3,$4,$5,$6::jsonb,now())
                ON CONFLICT (id) DO UPDATE SET label=EXCLUDED.label,
                  building_codes=EXCLUDED.building_codes,floor=EXCLUDED.floor,
                  view_box=EXCLUDED.view_box,shapes=EXCLUDED.shapes,updated_at=now()""",
                plan.id,
                plan.label,
                plan.building_codes,
                plan.floor,
                plan.view_box,
                json.dumps(
                    [shape.model_dump() for shape in plan.shapes],
                    ensure_ascii=False,
                ),
            )
            await connection.execute(
                "DELETE FROM room_plan_shapes WHERE floor_plan_id=$1", plan.id
            )
            # A room moved here from another plan follows the newest file.
            await connection.executemany(
                """INSERT INTO room_plan_shapes(room_code,floor_plan_id,points)
                VALUES($1,$2,$3::jsonb)
                ON CONFLICT (room_code) DO UPDATE SET
                  floor_plan_id=EXCLUDED.floor_plan_id,points=EXCLUDED.points""",
                [
                    (room.code, plan.id, json.dumps(room.points))
                    for room in plan.rooms
                ],
            )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("json_file", type=Path)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit the plans using owner credentials",
    )
    args = parser.parse_args(argv)
    try:
        plans = read_plans(args.json_file)
        rooms = sum(len(plan.rooms) for plan in plans)
        if args.apply:
            asyncio.run(
                apply_with_owner(lambda conn: import_plans(conn, plans))
            )
            print(f"Imported {len(plans)} floor plan(s), {rooms} room(s).")
        else:
            print(
                f"Validated {len(plans)} floor plan(s), {rooms} room(s). "
                "Offline only; no database changes."
            )
        return 0
    except RoomImportError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
