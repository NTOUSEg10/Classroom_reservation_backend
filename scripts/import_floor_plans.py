"""Validate traced floor plans (JSON); write only with explicit --apply."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from app.floor_plans import FloorPlan, save_plan
from scripts.import_rooms import RoomImportError, apply_with_owner

MAX_BYTES = 512 * 1024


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
            # A room moved here from another plan follows the newest file.
            await save_plan(connection, plan)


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
