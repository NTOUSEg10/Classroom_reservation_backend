"""Optional API benchmark for CRS-NFR-TC-009 and 010."""

import asyncio
import socket
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import asyncpg
import httpx

from tests.harness import (
    ROOM_ID,
    FakeSupabase,
    MutableClock,
    add_profile,
    settings_for,
)
from tests.test_system_requirements import at

ROOT = Path(__file__).resolve().parents[1]
# One private socket pair. No database URL, TCP listener or persistent storage.
BRIDGE = """
import { PGlite } from '@electric-sql/pglite';
import { btree_gist } from '@electric-sql/pglite/contrib/btree_gist';
const db = await PGlite.create({ extensions: { btree_gist } });
let startup = true, buf = Buffer.alloc(0);
for await (const part of process.stdin) {
    buf = Buffer.concat([buf, part]);
    while (buf.length >= 5) {
        const size = startup ? buf.readUInt32BE(0) : 1 + buf.readUInt32BE(1);
        if (buf.length < size) break;
        const msg = buf.subarray(0, size);
        buf = buf.subarray(size);
        if (!startup && msg[0] === 88) process.exit(0);
        startup = false;
        const reply = await db.execProtocolRaw(msg);
        if (reply.length) process.stdout.write(reply);
    }
}
"""


@asynccontextmanager
async def database():
    reader, writer = socket.socketpair()
    with writer:
        process = await asyncio.create_subprocess_exec(
            "node",
            "--input-type=module",
            "-e",
            BRIDGE,
            stdin=writer,
            stdout=writer,
            cwd=ROOT,
        )
    try:
        loop = asyncio.get_running_loop()
        connect = loop.create_unix_connection

        async def private_socket(factory, path):
            if not path.startswith("/memory/"):
                raise RuntimeError("Expected isolated socket")
            return await connect(factory, sock=reader)

        with patch.object(loop, "create_unix_connection", private_socket):
            db = await asyncpg.connect(
                host="/memory",
                user="postgres",
                database="postgres",
                statement_cache_size=0,
                timeout=15,
            )
        try:
            for name in ("schema", "auth-hook", "seed"):
                sql = ROOT / "supabase" / f"{name}.sql"
                await db.execute(sql.read_text(encoding="utf-8"))
            yield db
        finally:
            await db.close(timeout=2)
    finally:
        reader.close()
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        await process.wait()


class SerialPool:
    def __init__(self, db):
        self.db = db
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def acquire(self):
        async with self.lock:
            await self.db.execute("SET ROLE ntou_backend")
            try:
                yield self.db
            finally:
                await self.db.execute("RESET ROLE")

    async def close(self):
        pass


async def check(api, headers, admin, case, step):
    start = time.perf_counter()
    if case == 9:
        paths = (
            ("reservations?status=pending", "admin/users", "reservations")
            if admin
            else (
                "rooms",
                f"rooms/{ROOM_ID}/schedule",
                "reservations?mine=true",
            )
        )
        params = None
        if not admin and step == 1:
            params = {"start": at("00:00"), "end": at("23:00")}
        response = await api.get(
            "/api/" + paths[step], headers=headers, params=params
        )
        ok = response.status_code == 200 and "items" in response.json()
    else:
        me = await api.get("/api/me", headers=headers)
        response = await api.get("/api/admin/users?limit=1", headers=headers)
        ok = (
            me.status_code == 200
            and me.json().get("role") == ("admin" if admin else "borrower")
            and response.status_code == (200 if admin else 403)
        )
    return start, time.perf_counter(), ok


async def measure(api, users):
    failed = False
    print("case,round,step,overlap_s,max_s,errors")
    for case, steps in ((9, 3), (10, 2)):
        for trial in range(1, 6):
            for step in range(steps):
                tasks = []
                for i in range(100):
                    admin = i >= 90
                    if case == 10 and step == 0:
                        admin = not admin
                    headers = users[i + 100 * int(admin)]
                    tasks.append(check(api, headers, admin, case, step))
                rows = await asyncio.gather(*tasks)
                overlap = min(r[1] for r in rows) - max(r[0] for r in rows)
                maximum = max(end - start for start, end, _ in rows)
                errors = sum(not ok for _, _, ok in rows)
                print(
                    f"{case:03},{trial},{step + 1},{overlap:.6f},"
                    f"{maximum:.6f},{errors}"
                )
                failed |= errors > 0 or overlap <= 0 or maximum > 5
    return int(failed)


async def main():
    from app.main import create_app

    async with database() as db:
        auth = FakeSupabase()
        users = []
        for i in range(200):
            role = "borrower" if i < 100 else "admin"
            profile = await add_profile(db, auth, index=i, role=role)
            users.append(auth.headers(profile))
        app = create_app(
            settings_for(""),
            auth_transport=httpx.MockTransport(auth.handle),
            pool=SerialPool(db),
            clock=MutableClock(),
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as api,
        ):
            return await measure(api, users)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
