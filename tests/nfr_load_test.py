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