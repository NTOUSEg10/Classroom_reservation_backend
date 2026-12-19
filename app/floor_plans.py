"""Vector floor plans: their shape, and writing one with its placed rooms.

Shared by the admin editor API and scripts/import_floor_plans.py.
"""

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Coordinate = int | float
Point = Annotated[
    list[Annotated[int | float, Field(ge=0, le=20000)]],
    Field(min_length=2, max_length=2),
]
PHOTO_ID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


class Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # closed: a room that is not lent out (office, lab, plant room).
    kind: Literal[
        "room", "space", "closed", "corridor", "stair", "elev", "wc", "entry"
    ]
    x: Coordinate = Field(ge=0, le=20000)
    y: Coordinate = Field(ge=0, le=20000)
    w: Coordinate = Field(gt=0, le=20000)
    h: Coordinate = Field(gt=0, le=20000)
    label: str = Field(max_length=40)


class PlacedRoom(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str = Field(pattern=r"^[A-Z0-9][A-Z0-9._-]{0,39}$")
    points: list[Point] = Field(min_length=4, max_length=4)


class PlanBody(BaseModel):
    """A plan as the editor saves it; the id comes from the URL."""

    model_config = ConfigDict(extra="forbid", strict=True)

    label: str = Field(min_length=1, max_length=100)
    building_codes: list[str] = Field(min_length=1, max_length=4)
    floor: int = Field(ge=-20, le=100)
    view_box: list[Coordinate] = Field(min_length=4, max_length=4)
    shapes: list[Shape] = Field(max_length=500)
    rooms: list[PlacedRoom] = Field(max_length=500)
    # The squared-up photo it was traced on (floor-plan-photos bucket).
    photo: str | None = Field(default=None, pattern=PHOTO_ID)

    @model_validator(mode="after")
    def consistent(self):
        if self.view_box[2] <= 0 or self.view_box[3] <= 0:
            raise ValueError("view_box width and height must be positive")
        for code in self.building_codes:
            if not code.isascii() or not code.isalnum() or len(code) != 3:
                raise ValueError(f"building code {code!r} is not 3 letters")
        if len(set(self.building_codes)) != len(self.building_codes):
            raise ValueError("duplicate building code")
        codes = [room.code for room in self.rooms]
        if len(set(codes)) != len(codes):
            raise ValueError("a room is placed twice")
        for room in self.rooms:
            if not room.code.startswith(tuple(self.building_codes)):
                raise ValueError(
                    f"{room.code} does not belong to {self.building_codes}"
                )
        return self


PLAN_ID = r"^[a-z0-9][a-z0-9-]{0,39}$"


class FloorPlan(PlanBody):
    id: str = Field(pattern=PLAN_ID)


class GrabPoint(BaseModel):
    """A click on the squared-up photo, in its pixels."""

    model_config = ConfigDict(extra="forbid")

    x: float = Field(ge=0, le=20000)
    y: float = Field(ge=0, le=20000)


async def save_plan(connection, plan: FloorPlan, *, move: bool = True) -> None:
    """Upsert one plan and replace its placed rooms (inside a transaction).

    With move, a room already on another plan moves here (the import);
    without it, such a room raises UniqueViolationError, so a room another
    save put elsewhere in the meantime is never taken over silently.
    """
    await connection.execute(
        """INSERT INTO floor_plans(id,label,building_codes,floor,view_box,shapes,photo,updated_at)
        VALUES($1,$2,$3,$4,$5,$6::jsonb,$7::uuid,now())
        ON CONFLICT (id) DO UPDATE SET label=EXCLUDED.label,
          building_codes=EXCLUDED.building_codes,floor=EXCLUDED.floor,
          view_box=EXCLUDED.view_box,shapes=EXCLUDED.shapes,
          photo=EXCLUDED.photo,updated_at=now()""",
        plan.id,
        plan.label,
        plan.building_codes,
        plan.floor,
        plan.view_box,
        json.dumps(
            [shape.model_dump() for shape in plan.shapes], ensure_ascii=False
        ),
        plan.photo,
    )
    await connection.execute(
        "DELETE FROM room_plan_shapes WHERE floor_plan_id=$1", plan.id
    )
    await connection.executemany(
        """INSERT INTO room_plan_shapes(room_code,floor_plan_id,points)
        VALUES($1,$2,$3::jsonb)"""
        + (
            """ ON CONFLICT (room_code) DO UPDATE SET
          floor_plan_id=EXCLUDED.floor_plan_id,points=EXCLUDED.points"""
            if move
            else ""
        ),
        [(room.code, plan.id, json.dumps(room.points)) for room in plan.rooms],
    )


# Public JSON for a set of plans, built in one query.
PLANS_JSON = """SELECT coalesce(json_agg(json_build_object(
  'id',p.id,'label',p.label,'building_codes',p.building_codes,
  'floor',p.floor,'view_box',p.view_box,'shapes',p.shapes,'photo',p.photo,
  'lines',CASE WHEN p.photo IS NOT NULL THEN '/api/floor-plans/'||p.id
    ||'/lines.png?v='||floor(extract(epoch FROM p.updated_at)*1000)::bigint END,
  'rooms',coalesce((SELECT json_agg(json_build_object(
    'code',s.room_code,'points',s.points) ORDER BY s.room_code)
    FROM room_plan_shapes s WHERE s.floor_plan_id=p.id),'[]'))
  ORDER BY p.id),'[]')::text
FROM floor_plans p"""
