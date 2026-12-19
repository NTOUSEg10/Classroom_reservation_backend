import pytest

import pytest_asyncio

from scripts import db as dbtool


@pytest_asyncio.fixture(autouse=True)
async def no_migration_history(db):
    # The harness resets public only; the history schema would leak between tests.
    await db.execute("DROP SCHEMA IF EXISTS supabase_migrations CASCADE")
    yield
    await db.execute("DROP SCHEMA IF EXISTS supabase_migrations CASCADE")


@pytest.mark.asyncio
async def test_rebuild_starts_from_schema_and_marks_every_migration(db):
    await db.execute("CREATE TABLE public.leftover(id int)")
    await db.execute("UPDATE rooms SET name='改過' WHERE code='ENG-201'")
    await dbtool.rebuild(db)
    assert await db.fetchval("SELECT to_regclass('public.leftover')") is None
    # schema.sql only: no demo rooms, every table back
    assert await db.fetchval("SELECT count(*) FROM rooms") == 0
    assert await db.fetchval("SELECT to_regclass('public.floor_plans')")
    assert await dbtool.pending(db) == []


@pytest.mark.asyncio
async def test_migrate_applies_pending_files_in_order_once(
    db, tmp_path, monkeypatch
):
    monkeypatch.setattr(dbtool, "MIGRATIONS", tmp_path)
    (tmp_path / "20990102000000_second.sql").write_text(
        "BEGIN; INSERT INTO seen VALUES ('second'); COMMIT;", encoding="utf-8"
    )
    (tmp_path / "20990101000000_first.sql").write_text(
        "BEGIN; CREATE TABLE seen(name text); INSERT INTO seen VALUES ('first'); COMMIT;",
        encoding="utf-8",
    )
    assert await dbtool.migrate(db) == [
        "20990101000000_first.sql",
        "20990102000000_second.sql",
    ]
    assert await dbtool.migrate(db) == []
    rows = await db.fetch("SELECT name FROM seen")
    assert [row["name"] for row in rows] == ["first", "second"]


@pytest.mark.asyncio
async def test_failed_migration_stops_and_is_not_recorded(
    db, tmp_path, monkeypatch
):
    monkeypatch.setattr(dbtool, "MIGRATIONS", tmp_path)
    (tmp_path / "20990101000000_broken.sql").write_text(
        "BEGIN; SELECT * FROM no_such_table; COMMIT;", encoding="utf-8"
    )
    (tmp_path / "20990102000000_after.sql").write_text(
        "BEGIN; CREATE TABLE after_broken(id int); COMMIT;", encoding="utf-8"
    )
    with pytest.raises(dbtool.DbError, match="20990101000000_broken.sql"):
        await dbtool.migrate(db)
    assert [item[0] for item in await dbtool.pending(db)] == [
        "20990101000000",
        "20990102000000",
    ]
    assert (
        await db.fetchval("SELECT to_regclass('public.after_broken')") is None
    )


@pytest.mark.asyncio
async def test_baseline_through_marks_only_hand_run_migrations(
    db, tmp_path, monkeypatch
):
    monkeypatch.setattr(dbtool, "MIGRATIONS", tmp_path)
    (tmp_path / "20990101000000_by_hand.sql").write_text(
        "BEGIN; CREATE TABLE by_hand(id int); COMMIT;", encoding="utf-8"
    )
    (tmp_path / "20990102000000_new.sql").write_text(
        "BEGIN; CREATE TABLE fresh(id int); COMMIT;", encoding="utf-8"
    )
    assert await dbtool.baseline(db, through="20990101000000") == 1
    assert await db.fetchval("SELECT to_regclass('public.by_hand')") is None
    assert await dbtool.migrate(db) == ["20990102000000_new.sql"]
    with pytest.raises(dbtool.DbError, match="No migration"):
        await dbtool.baseline(db, through="20990103000000")


def test_owner_url_reads_local_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_MIGRATION_URL", raising=False)
    env = tmp_path / "db.env"
    env.write_text(
        "# owner\nDATABASE_MIGRATION_URL=postgresql://u:p@db.example.com:5432/postgres\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dbtool, "ENV_FILE", env)
    assert dbtool.host_of(dbtool.owner_url()) == "db.example.com"
    monkeypatch.setattr(dbtool, "ENV_FILE", tmp_path / "missing.env")
    with pytest.raises(dbtool.DbError, match="db.env"):
        dbtool.owner_url()
