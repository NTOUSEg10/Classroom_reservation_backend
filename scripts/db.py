"""Database chores from this machine instead of the Supabase dashboard.

    python -m scripts.db status     which migrations are applied / pending
    python -m scripts.db migrate    apply pending files in supabase/migrations
    python -m scripts.db backup     pg_dump to .local/backups/ (needs Docker)
    python -m scripts.db baseline [--through VERSION]
                                    mark files applied without running them:
                                    all, or those up to VERSION when earlier
                                    migrations were run by hand
    python -m scripts.db rebuild --confirm <host>
                                    drop every app object and start from
                                    schema.sql (needs a backup from the last hour)

The owner connection comes from DATABASE_MIGRATION_URL, or from the line
DATABASE_MIGRATION_URL=... in .local/db.env. It is never printed: output names
the host only. Applied versions are recorded in
supabase_migrations.schema_migrations, the table the Supabase CLI also uses.
"""

import argparse
import asyncio
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

from app.config import Settings, database_ssl_context

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "supabase" / "migrations"
BACKUPS = ROOT / ".local" / "backups"
ENV_FILE = ROOT / ".local" / "db.env"
DEFAULT_CA = ROOT / ".local" / "supabase-ca.crt"
PG_IMAGE = "postgres:17.11"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "host.docker.internal"}


class DbError(RuntimeError):
    pass


def setting(name: str) -> str:
    value = os.environ.get(name, "")
    if not value and ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            key, _, raw = line.partition("=")
            if key.strip() == name:
                value = raw.strip().strip('"').strip("'")
    return value


def ca_file() -> str:
    """Supabase signs its pooler certificate with its own CA."""
    path = setting("DATABASE_SSL_CA_FILE")
    if not path and DEFAULT_CA.exists():
        path = str(DEFAULT_CA)
    return path


def owner_url() -> str:
    url = setting("DATABASE_MIGRATION_URL")
    if not url:
        raise DbError(
            "Set DATABASE_MIGRATION_URL, or put it in .local/db.env "
            "(the owner connection string from Supabase → Connect)."
        )
    if urlsplit(url).scheme not in {"postgres", "postgresql"}:
        raise DbError("DATABASE_MIGRATION_URL is not a PostgreSQL URL.")
    return url


def host_of(url: str) -> str:
    return urlsplit(url).hostname or "?"


async def connect(url: str) -> asyncpg.Connection:
    settings = Settings.model_construct(
        environment="development",
        database_url=url,
        database_ssl_ca_file=ca_file(),
    )
    host = host_of(url)
    local = host in LOCAL_HOSTS
    try:
        return await asyncpg.connect(
            url,
            ssl=None if local else database_ssl_context(settings),
            timeout=15,
            command_timeout=120,
            # Supabase's transaction pooler cannot keep prepared statements.
            statement_cache_size=0,
        )
    except asyncpg.InvalidPasswordError as error:
        raise DbError(
            f"{host}: password rejected. Reset it in Supabase (Database "
            "settings) and update DATABASE_MIGRATION_URL."
        ) from error
    except OSError as error:
        hint = ""
        if host.startswith("db.") and host.endswith(".supabase.co"):
            hint = (
                " The direct host is IPv6-only: use the Session pooler URL "
                "from Supabase's Connect dialog (pooler.supabase.com:5432)."
            )
        raise DbError(
            f"{host}: cannot connect ({error.strerror}).{hint}"
        ) from error


def migration_files() -> list[tuple[str, str, Path]]:
    files = []
    for path in sorted(MIGRATIONS.glob("*.sql")):
        version, _, name = path.stem.partition("_")
        if not version.isdigit():
            raise DbError(f"{path.name}: name must start with a timestamp.")
        files.append((version, name, path))
    return files


async def ensure_table(conn) -> None:
    await conn.execute(
        """CREATE SCHEMA IF NOT EXISTS supabase_migrations;
        CREATE TABLE IF NOT EXISTS supabase_migrations.schema_migrations (
          version text PRIMARY KEY, statements text[], name text)"""
    )


async def applied(conn) -> set[str]:
    await ensure_table(conn)
    rows = await conn.fetch(
        "SELECT version FROM supabase_migrations.schema_migrations"
    )
    return {row["version"] for row in rows}


async def record(conn, version: str, name: str, sql: str) -> None:
    await conn.execute(
        """INSERT INTO supabase_migrations.schema_migrations(version,name,statements)
        VALUES($1,$2,ARRAY[$3]) ON CONFLICT (version) DO NOTHING""",
        version,
        name,
        sql,
    )


async def pending(conn) -> list[tuple[str, str, Path]]:
    done = await applied(conn)
    return [item for item in migration_files() if item[0] not in done]


async def migrate(conn) -> list[str]:
    """Apply each pending file (they carry their own BEGIN/COMMIT), in order."""
    names = []
    for version, name, path in await pending(conn):
        sql = path.read_text(encoding="utf-8")
        try:
            await conn.execute(sql)
        except asyncpg.PostgresError as error:
            # The file's own BEGIN leaves an aborted transaction behind.
            if conn.is_in_transaction():
                await conn.execute("ROLLBACK")
            raise DbError(f"{path.name} failed: {error}") from None
        await record(conn, version, name, sql)
        names.append(path.name)
    return names


async def baseline(conn, through: str = "") -> int:
    """Mark migrations applied without running them: all of them after a
    rebuild from schema.sql, or those up to `through` on a database whose
    earlier migrations were run by hand."""
    await ensure_table(conn)
    files = migration_files()
    if through and through not in {version for version, _, _ in files}:
        raise DbError(f"No migration {through}")
    marked = 0
    for version, name, path in files:
        if through and version > through:
            break
        await record(conn, version, name, path.read_text(encoding="utf-8"))
        marked += 1
    return marked


async def drop_app_objects(conn) -> int:
    """Drop what lives in public (tables, views, functions, types), keeping
    the schema itself and its Supabase grants."""
    objects = await conn.fetch(
        """SELECT 'TABLE' AS kind, format('%I.%I',n.nspname,c.relname) AS name
             FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname='public' AND c.relkind IN ('r','p')
           UNION ALL
           SELECT 'VIEW', format('%I.%I',n.nspname,c.relname)
             FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname='public' AND c.relkind IN ('v','m')
           UNION ALL
           SELECT 'FUNCTION', p.oid::regprocedure::text
             FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
             WHERE n.nspname='public'
             AND NOT EXISTS (SELECT 1 FROM pg_depend d
               WHERE d.objid=p.oid AND d.deptype='e')
           UNION ALL
           SELECT 'TYPE', format('%I.%I',n.nspname,t.typname)
             FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
             WHERE n.nspname='public' AND t.typtype IN ('e','d')"""
    )
    for row in objects:
        await conn.execute(
            f"DROP {row['kind']} IF EXISTS {row['name']} CASCADE"
        )
    await conn.execute("DROP SCHEMA IF EXISTS supabase_migrations CASCADE")
    return len(objects)


async def rebuild(conn) -> int:
    async with conn.transaction():
        dropped = await drop_app_objects(conn)
        for name in ("schema.sql", "auth-hook.sql"):
            sql = (ROOT / "supabase" / name).read_text(encoding="utf-8")
            # The files wrap themselves in BEGIN/COMMIT; inside this outer
            # transaction those become no-ops with a warning, so strip them.
            sql = "\n".join(
                line
                for line in sql.splitlines()
                if line.strip().upper() not in {"BEGIN;", "COMMIT;"}
            )
            await conn.execute(sql)
        await ensure_table(conn)
        await baseline(conn)
    return dropped


def backup(url: str) -> Path:
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = BACKUPS / f"{host_of(url).split('.')[0]}-{stamp}.dump"
    tls: list[str] = []
    env = {**os.environ, "PGURL": url}
    if host_of(url) not in LOCAL_HOSTS:
        ca = ca_file()
        if not ca:
            raise DbError(
                "Remote backups verify TLS: save Supabase's certificate as "
                ".local/supabase-ca.crt or set DATABASE_SSL_CA_FILE."
            )
        tls = [
            "-e",
            "PGSSLMODE",
            "-e",
            "PGSSLROOTCERT",
            "-v",
            f"{ca}:/ca.crt:ro",
        ]
        env |= {"PGSSLMODE": "verify-full", "PGSSLROOTCERT": "/ca.crt"}
    # The URL goes in through the environment, never on the command line.
    command = [
        "docker",
        "run",
        "--rm",
        "-e",
        "PGURL",
        *tls,
        "-v",
        f"{BACKUPS}:/out",
        PG_IMAGE,
        "sh",
        "-c",
        f'pg_dump "$PGURL" --format=custom --no-owner --no-privileges '
        f"--schema=public --schema=supabase_migrations --file=/out/{target.name}",
    ]
    result = subprocess.run(
        command,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode or not target.exists():
        raise DbError("pg_dump failed: " + result.stderr.strip()[-500:])
    return target


def recent_backup(max_age=3600) -> Path | None:
    dumps = sorted(BACKUPS.glob("*.dump"), key=lambda p: p.stat().st_mtime)
    if dumps and time.time() - dumps[-1].stat().st_mtime < max_age:
        return dumps[-1]
    return None


async def run(args) -> None:
    url = owner_url()
    host = host_of(url)
    if args.command == "backup":
        path = backup(url)
        print(f"Backed up {host} → {path.relative_to(ROOT)}")
        return
    conn = await connect(url)
    try:
        if args.command == "status":
            done = await applied(conn)
            for version, name, _ in migration_files():
                print(
                    f"{'applied' if version in done else 'PENDING'}  {version}_{name}"
                )
        elif args.command == "migrate":
            names = await migrate(conn)
            print(
                f"{host}: applied {len(names)} migration(s)"
                + "".join(f"\n  {name}" for name in names)
            )
        elif args.command == "baseline":
            marked = await baseline(conn, args.through)
            print(f"{host}: marked {marked} migration(s) applied")
        elif args.command == "rebuild":
            if args.confirm != host:
                raise DbError(
                    f"This wipes {host}. Repeat with --confirm {host}"
                )
            dump = recent_backup()
            if not dump:
                raise DbError("No backup from the last hour: run backup first.")
            dropped = await rebuild(conn)
            print(
                f"{host}: dropped {dropped} object(s), rebuilt from schema.sql "
                f"(backup: {dump.relative_to(ROOT)}). Next: sync the course "
                "timetable, import rooms and floor plans."
            )
    finally:
        await conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "command",
        choices=["status", "migrate", "backup", "baseline", "rebuild"],
    )
    parser.add_argument("--confirm", default="")
    parser.add_argument(
        "--through", default="", help="baseline: last version already applied"
    )
    try:
        asyncio.run(run(parser.parse_args(argv)))
        return 0
    except DbError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
