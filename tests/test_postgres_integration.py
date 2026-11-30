"""Integration tests for PostgreSQL-backed storage behavior."""

import asyncio
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

import tako_vm.storage as storage_module
from tako_vm.models import ExecutionRecord, sha256_content, sha256_json
from tako_vm.storage import ExecutionStorage

pytestmark = pytest.mark.skipif(
    "TAKO_VM_DATABASE_URL" not in os.environ,
    reason="Set TAKO_VM_DATABASE_URL to run PostgreSQL integration tests",
)


def _make_record(execution_id: str, idempotency_key: Optional[str] = None) -> ExecutionRecord:
    return ExecutionRecord(
        execution_id=execution_id,
        status="queued",
        job_type="default",
        job_ref="default@latest",
        created_at=datetime.now(timezone.utc),
        queued_at=datetime.now(timezone.utc),
        code_hash=sha256_content("print('hi')"),
        input_hash=sha256_json({"x": 1}),
        idempotency_key=idempotency_key,
    )


@pytest.mark.asyncio
async def test_schema_migrations_written(temp_data_dir):
    storage = ExecutionStorage(os.environ["TAKO_VM_DATABASE_URL"])
    await storage.init()
    await storage.close()

    with psycopg.connect(os.environ["TAKO_VM_DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT version FROM schema_migrations ORDER BY version")
            versions = [row[0] for row in cur.fetchall()]

    assert "0001_initial" in versions


@pytest.mark.asyncio
async def test_idempotency_unique_index_enforced(temp_data_dir):
    storage = ExecutionStorage(os.environ["TAKO_VM_DATABASE_URL"])
    await storage.init()

    await storage.save_record(_make_record("job-1", idempotency_key="same-key"))

    with pytest.raises(psycopg.IntegrityError):
        await storage.save_record(_make_record("job-2", idempotency_key="same-key"))

    await storage.close()


@pytest.mark.asyncio
async def test_jsonb_roundtrip_for_result_and_artifacts(temp_data_dir):
    storage = ExecutionStorage(os.environ["TAKO_VM_DATABASE_URL"])
    await storage.init()

    record = _make_record("job-json")
    record.result_json = {"ok": True, "items": [1, 2, 3]}
    await storage.save_record(record)

    loaded = await storage.get_record("job-json")
    await storage.close()

    assert loaded is not None
    assert loaded.result_json == {"ok": True, "items": [1, 2, 3]}


@pytest.mark.asyncio
async def test_concurrent_idempotency_conflict_allows_single_write(temp_data_dir):
    storage = ExecutionStorage(os.environ["TAKO_VM_DATABASE_URL"])
    await storage.init()

    async def write_record(execution_id: str):
        try:
            await storage.save_record(_make_record(execution_id, idempotency_key="race-key"))
            return "ok"
        except psycopg.IntegrityError:
            return "integrity_error"

    results = await asyncio.gather(write_record("race-1"), write_record("race-2"))
    await storage.close()

    assert sorted(results) == ["integrity_error", "ok"]

    with psycopg.connect(os.environ["TAKO_VM_DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM execution_records WHERE idempotency_key = %s", ("race-key",)
            )
            row = cur.fetchone()
            count = row[0] if row else 0
    assert count == 1


@pytest.mark.asyncio
async def test_concurrent_storage_init_is_safe(temp_data_dir):
    storages = [ExecutionStorage(os.environ["TAKO_VM_DATABASE_URL"]) for _ in range(4)]
    try:
        results = await asyncio.gather(
            *(storage.init() for storage in storages), return_exceptions=True
        )
        failures = [r for r in results if isinstance(r, Exception)]
        assert failures == []
    finally:
        await asyncio.gather(*(storage.close() for storage in storages), return_exceptions=True)


async def _wait_until_done_or_waiting_on_lock(
    task: "asyncio.Future[None]", database_url: str, application_name: str, timeout: float = 30.0
) -> None:
    """Return once ``task`` has finished or a backend named ``application_name`` waits on a lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as watcher:
        while not task.done():
            cursor = await watcher.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE application_name = %s AND wait_event_type = 'Lock'",
                (application_name,),
            )
            row = await cursor.fetchone()
            if row and row[0]:
                return
            if loop.time() > deadline:
                raise AssertionError(
                    f"second init neither finished nor waited on a lock within {timeout} s"
                )
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_storage_init_right_after_migration_lock_release_is_safe(temp_data_dir, monkeypatch):
    """Guard: an init that takes the migration lock the moment another releases it succeeds.

    Right after the first init's ``pg_advisory_unlock``, and before that init
    returns, a second init starts and the first waits until the second has
    finished or is blocked on a lock. The second init succeeds only if the first
    committed its migrations before releasing the lock.
    """
    database_url = os.environ["TAKO_VM_DATABASE_URL"]
    second_name = f"second-init-{uuid.uuid4().hex}"
    first = ExecutionStorage(database_url)
    second = ExecutionStorage(make_conninfo(database_url, application_name=second_name))
    second_init: "list[asyncio.Future[None]]" = []
    original_execute = psycopg.AsyncConnection.execute

    async def execute_then_start_second_init(self, query, *args, **kwargs):
        cursor = await original_execute(self, query, *args, **kwargs)
        if "pg_advisory_unlock" in str(query) and not second_init:
            second_init.append(asyncio.ensure_future(second.init()))
            await _wait_until_done_or_waiting_on_lock(second_init[0], database_url, second_name)
        return cursor

    monkeypatch.setattr(psycopg.AsyncConnection, "execute", execute_then_start_second_init)
    try:
        await first.init()
        assert second_init, "the first init never released the migration lock"
        await second_init[0]
    finally:
        await asyncio.gather(*second_init, return_exceptions=True)
        await first.close()
        await second.close()


@pytest.mark.asyncio
async def test_init_raises_the_error_that_aborted_its_migration_transaction(temp_data_dir):
    """Guard: init raises the error that aborted its transaction, not InFailedSqlTransaction.

    A domain named schema_migrations is a type with no relation, so ``CREATE TABLE
    IF NOT EXISTS schema_migrations`` goes ahead and fails on the table's row type,
    outside any migration savepoint. That aborts the transaction that the advisory
    lock is then released from.
    """
    database_url = os.environ["TAKO_VM_DATABASE_URL"]
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("CREATE DOMAIN schema_migrations AS integer")

    storage = ExecutionStorage(database_url)
    with pytest.raises(psycopg.errors.DuplicateObject):
        await storage.init()


@pytest.mark.asyncio
async def test_init_clears_pool_when_migrations_fail(temp_data_dir):
    storage = ExecutionStorage(os.environ["TAKO_VM_DATABASE_URL"])
    original_migrations = list(storage_module.MIGRATIONS)
    try:
        storage_module.MIGRATIONS = [("0000_broken", "SELECT FROM")]

        with pytest.raises(Exception):
            await storage.init()

        storage_module.MIGRATIONS = original_migrations
        await storage.init()
        assert await storage.list_records(limit=1, offset=0) == []
    finally:
        storage_module.MIGRATIONS = original_migrations
        await storage.close()
