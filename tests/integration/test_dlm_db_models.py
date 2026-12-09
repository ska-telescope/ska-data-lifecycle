# pylint: disable=too-many-lines

"""Unit tests for DLM SQLAlchemy models."""

# pylint: disable=protected-access
# pylint: disable=redefined-outer-name

import asyncio
import os
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from ska_dlm import embedded_rclone
from ska_dlm.dlm_db import (
    ConfigType,
    DataItem,
    DataItemChildren,
    ItemState,
    Location,
    LocationCountry,
    LocationFacility,
    LocationType,
    Migration,
    MigrationSnapshotItem,
    MimeType,
    PhaseType,
    Storage,
    StorageConfig,
    StorageInterface,
    StorageType,
)
from ska_dlm.dlm_heuristics.lifecycle import DeleteUidHeuristic
from ska_dlm.dlm_heuristics.storage import HighWaterMarkHeuristic
from ska_dlm.dlm_migration import rclone_worker
from ska_dlm.dlm_migration.dlm_migration_requests import _copy_data_item
from ska_dlm.exceptions import UnmetPreconditionForOperation


@pytest.fixture
async def constructing_migration(session):
    """Provide a reserved destination and durable interrupted copy snapshot."""
    return await _create_constructing_migration(session)


async def _create_constructing_migration(session):
    """Create the rows shared by recovery and destination-state tests."""
    location = Location(
        location_name=f"state-{uuid.uuid4()}", location_type=LocationType.LOCAL_DEV
    )
    session.add(location)
    await session.flush()
    storage = Storage(
        location_id=location.location_id,
        storage_name=f"state-{uuid.uuid4()}",
        storage_type=StorageType.FILESYSTEM,
        storage_interface=StorageInterface.POSIX,
        root_directory="/",
    )
    session.add(storage)
    await session.flush()
    source = DataItem(
        UID=uuid.uuid4(),
        storage_id=storage.storage_id,
        uri="/source",
        item_type="file",
        item_state=ItemState.READY,
        deleted=False,
    )
    destination = DataItem(
        UID=uuid.uuid4(),
        storage_id=storage.storage_id,
        uri="/destination",
        item_type="file",
        item_state=ItemState.CONSTRUCTING,
        deleted=False,
    )
    session.add_all([source, destination])
    await session.flush()
    execution_id = uuid.uuid4()
    migration = Migration(
        uid=source.UID,
        destination_uid=destination.UID,
        destination_path=destination.uri,
        source_storage_id=storage.storage_id,
        destination_storage_id=storage.storage_id,
        execution_id=execution_id,
        job_id=17,
        host_id="vanished-worker",
        complete=False,
        job_status={
            "finished": False,
            "_dlm_worker": {
                "snapshot_ready": True,
                "retry_count": 0,
                "stage_execution_id": str(execution_id),
                "staging_path": rclone_worker._migration_stage_path(
                    destination.uri, destination.UID, execution_id
                ),
            },
        },
    )
    session.add(migration)
    await session.flush()
    await rclone_worker._capture_source_snapshot(session, migration)
    await session.flush()
    return source, destination, migration


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_replacement_generation_recovers_only_after_owner_lease_release(engine):
    """A real PostgreSQL generation lease prevents adoption until its owner exits."""
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    name = f"recovery-{uuid.uuid4()}"
    owner = await rclone_worker._WorkerLease.acquire(engine, name)
    replacement = None
    migration_id = storage_id = location_id = None
    try:
        async with factory() as db_session:
            async with db_session.begin():
                source, destination, migration = await _create_constructing_migration(db_session)
                migration.host_id = owner.owner_id
                migration_id = migration.migration_id
                storage_id = source.storage_id
                location_id = (await db_session.get(Storage, storage_id)).location_id
                old_execution = migration.execution_id
                destination_uid = destination.UID
        observer = await rclone_worker._WorkerLease.acquire(engine, f"{name}-observer")
        try:
            await rclone_worker._reconcile_orphaned_migrations(
                factory, observer, observer.owner_id
            )
            async with factory() as db_session:
                migration = await db_session.get(Migration, migration_id)
                assert migration.host_id == owner.owner_id
                assert migration.execution_id == old_execution
        finally:
            await observer.close()
        await owner.close()
        replacement = await rclone_worker._WorkerLease.acquire(engine, name)
        assert replacement.owner_id != owner.owner_id
        await rclone_worker._reconcile_orphaned_migrations(
            factory, replacement, replacement.owner_id
        )
        async with factory() as db_session:
            migration = await db_session.get(Migration, migration_id)
            destination = await db_session.get(DataItem, destination_uid)
            assert migration.host_id == replacement.owner_id
            assert migration.execution_id is None
            assert migration.job_id is None
            assert migration.job_status["_dlm_worker"]["retry_count"] == 1
            assert migration.job_status["previous_execution_id"] == str(old_execution)
            assert destination.item_state == ItemState.CONSTRUCTING
    finally:
        await owner.close()
        if replacement is not None:
            await replacement.close()
        if migration_id is not None:
            async with factory() as db_session:
                async with db_session.begin():
                    await db_session.execute(
                        delete(Migration).where(Migration.migration_id == migration_id)
                    )
                    await db_session.execute(
                        delete(DataItem).where(DataItem.storage_id == storage_id)
                    )
                    await db_session.execute(
                        delete(Storage).where(Storage.storage_id == storage_id)
                    )
                    await db_session.execute(
                        delete(Location).where(Location.location_id == location_id)
                    )


@pytest.mark.integration_test
@pytest.mark.asyncio
# pylint: disable-next=too-many-locals,too-many-statements
async def test_orphan_recovery_batch_skips_quarantined_reservations(engine, monkeypatch):
    """Old quarantines do not starve newer jobs or hide missing reservations."""
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    vanished_lease = await rclone_worker._WorkerLease.acquire(engine, f"vanished-{uuid.uuid4()}")
    live_lease = None
    live_owner = ""
    worker_id = f"replacement-{uuid.uuid4()}"
    migration_ids = []
    storage_id = location_id = None

    class Lease:
        """Simulate a vanished owner while real leases isolate the test rows."""

        async def owner_is_live(self, owner_id):
            """Identify the live test owner."""
            return owner_id == live_owner

        async def ensure_active(self):
            """Keep the replacement lease active."""

    async def ignore_event(*_args):
        pass

    monkeypatch.setattr(rclone_worker, "_emit_migration_update", ignore_event)
    try:
        live_lease = await rclone_worker._WorkerLease.acquire(engine, f"live-{uuid.uuid4()}")
        vanished_owner = vanished_lease.owner_id
        live_owner = live_lease.owner_id
        async with factory() as db_session:
            async with db_session.begin():
                source, destination, recoverable = await _create_constructing_migration(db_session)
                storage_id = source.storage_id
                location_id = (await db_session.get(Storage, storage_id)).location_id
                recoverable.host_id = vanished_owner
                recoverable.date = datetime(2001, 1, 1)
                recoverable_id = recoverable.migration_id
                recoverable_uid = destination.UID

                for index in range(rclone_worker._BATCH_SIZE):
                    quarantined = DataItem(
                        UID=uuid.uuid4(),
                        storage_id=storage_id,
                        item_state=ItemState.IRRECONCILABLE,
                        uri=f"/quarantined-{index}",
                    )
                    db_session.add(quarantined)
                    db_session.add(
                        Migration(
                            uid=source.UID,
                            destination_uid=quarantined.UID,
                            source_storage_id=storage_id,
                            destination_storage_id=storage_id,
                            host_id=vanished_owner,
                            execution_id=uuid.uuid4(),
                            job_id=17,
                            complete=False,
                            job_status={"finished": False},
                            date=datetime(2000, 1, 1),
                        )
                    )
                missing = [
                    Migration(
                        uid=source.UID,
                        destination_uid=missing_uid,
                        source_storage_id=storage_id,
                        destination_storage_id=storage_id,
                        host_id=vanished_owner,
                        execution_id=uuid.uuid4(),
                        job_id=17,
                        complete=False,
                        job_status={"finished": False, "_dlm_worker": {"snapshot_ready": True}},
                        date=datetime(2002, 1, 1),
                    )
                    for missing_uid in (None, uuid.uuid4())
                ]
                live = Migration(
                    uid=source.UID,
                    destination_uid=recoverable_uid,
                    source_storage_id=storage_id,
                    destination_storage_id=storage_id,
                    host_id=live_owner,
                    execution_id=uuid.uuid4(),
                    job_id=17,
                    complete=False,
                    job_status={"finished": False},
                )
                db_session.add_all([*missing, live])
                await db_session.flush()
                missing_ids = [item.migration_id for item in missing]
                live_id = live.migration_id
                migration_ids = list(
                    (
                        await db_session.scalars(
                            select(Migration.migration_id).where(
                                Migration.source_storage_id == storage_id
                            )
                        )
                    ).all()
                )

        assert await rclone_worker._reconcile_orphaned_migrations(factory, Lease(), worker_id) == 3
        async with factory() as db_session:
            recovered = await db_session.get(Migration, recoverable_id)
            assert recovered.host_id == worker_id
            assert recovered.job_id is None
            assert recovered.execution_id is None
            assert (await db_session.get(DataItem, recoverable_uid)).item_state == (
                ItemState.CONSTRUCTING
            )
            for migration_id in missing_ids:
                migration = await db_session.get(Migration, migration_id)
                assert migration.host_id == worker_id
                assert migration.job_status["reconciliation_required"] is True
                assert "no proven destination" in migration.job_status["error"]
            live = await db_session.get(Migration, live_id)
            assert live.host_id == live_owner
            assert live.job_id == 17
    finally:
        try:
            if storage_id is not None:
                async with factory() as db_session:
                    async with db_session.begin():
                        await db_session.execute(
                            delete(Migration).where(Migration.migration_id.in_(migration_ids))
                        )
                        await db_session.execute(
                            delete(DataItem).where(DataItem.storage_id == storage_id)
                        )
                        await db_session.execute(
                            delete(Storage).where(Storage.storage_id == storage_id)
                        )
                        await db_session.execute(
                            delete(Location).where(Location.location_id == location_id)
                        )
        finally:
            await vanished_lease.close()
            if live_lease is not None:
                await live_lease.close()


@pytest.mark.integration_test
@pytest.mark.asyncio
@pytest.mark.parametrize("quarantined", [False, True])
async def test_state_backfill_preserves_historical_deletion(
    session, constructing_migration, quarantined
):
    """Backfill touches only active INITIALISED destination reservations."""
    source, destination, migration = constructing_migration
    destination.item_state = ItemState.INITIALISED
    migration.job_status = {"reconciliation_required": quarantined}
    deleted = DataItem(UID=uuid.uuid4(), item_state=ItemState.DELETED, deleted=True)
    session.add(deleted)
    await session.flush()
    sql = Path("setup/DB/2.6_release.sql").read_text(encoding="utf-8")
    backfill = sql.split("--changeset dlm:migration-item-state-backfill", 1)[1]
    await session.execute(text(backfill))
    await session.refresh(destination)
    await session.refresh(deleted)
    assert destination.item_state == (
        ItemState.IRRECONCILABLE if quarantined else ItemState.CONSTRUCTING
    )
    assert destination.deleted is False
    assert deleted.item_state == ItemState.DELETED
    assert deleted.deleted is True
    assert source.item_state == ItemState.READY


@pytest.mark.integration_test
@pytest.mark.asyncio
@pytest.mark.parametrize("exhausted", [False, True])
async def test_interrupted_copy_recovery_retains_attempt_budget(
    session, constructing_migration, exhausted, monkeypatch
):
    """Recovery either fences the old copy or retains an exhausted destination."""
    source, destination, migration = constructing_migration
    state = migration.job_status["_dlm_worker"]
    old_stage = state["staging_path"]
    old_execution = migration.execution_id
    migration.job_status = {
        "finished": False,
        "reconciliation_required": True,
        "_dlm_worker": {**state, "retry_count": 4 if exhausted else 0},
    }
    await session.flush()
    assert await rclone_worker._recover_interrupted_migration(session, migration, "new-worker")
    assert source.item_state == ItemState.READY
    assert destination.deleted is False
    assert destination.UID_deletion is None
    if exhausted:
        assert destination.item_state == ItemState.IRRECONCILABLE
        assert migration.complete is True
        assert migration.job_status["staging_cleanup_path"] == old_stage
        assert (
            await session.scalar(
                select(func.count())  # pylint: disable=not-callable
                .select_from(MigrationSnapshotItem)
                .where(MigrationSnapshotItem.migration_id == migration.migration_id)
            )
            == 1
        )
    else:
        assert destination.item_state == ItemState.CONSTRUCTING
        assert migration.execution_id is None
        assert migration.job_id is None
        assert migration.host_id == "new-worker"
        assert migration.job_status["previous_execution_id"] == str(old_execution)
        assert migration.job_status["_dlm_worker"]["retry_count"] == 1
        await session.flush()
        config = StorageConfig(config={"name": "local", "type": "local"})
        storage = await session.get(Storage, migration.destination_storage_id)

        async def load_context(*_args):
            return storage, config, storage, config

        monkeypatch.setattr(rclone_worker, "_load_copy_context", load_context)
        monkeypatch.setattr(
            rclone_worker, "_utc_now", lambda: datetime.max.replace(tzinfo=timezone.utc)
        )
        submission = await rclone_worker._dispatch_queued_migration(
            session, migration, None, "new-worker"
        )
        assert submission is not None
        assert submission.arguments[6] != old_stage
        assert migration.job_status["_dlm_worker"]["abandoned_staging_paths"] == [old_stage]
        assert migration.execution_id != old_execution


@pytest.mark.integration_test
@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_evidence", ["execution", "history", "reservation"])
async def test_invalid_retained_copy_evidence_requires_manual_reconciliation(
    session, constructing_migration, monkeypatch, invalid_evidence
):
    """Unsafe saved stages cannot be published or silently completed as failed."""
    source, destination, migration = constructing_migration
    worker_state = dict(migration.job_status["_dlm_worker"])
    if invalid_evidence == "execution":
        execution = uuid.uuid4()
        worker_state.update(
            stage_execution_id=str(execution),
            staging_path=rclone_worker._migration_stage_path(
                destination.uri, destination.UID, execution
            ),
        )
    elif invalid_evidence == "history":
        worker_state["abandoned_staging_paths"] = 123
    else:
        migration.destination_uid = source.UID
    migration.job_status = {"finished": False, "_dlm_worker": worker_state}
    storage = await session.get(Storage, migration.destination_storage_id)
    config = StorageConfig(config={"name": "local", "type": "local"})

    async def load_context(*_args):
        return storage, config, storage, config

    monkeypatch.setattr(rclone_worker, "_load_copy_context", load_context)
    assert (
        await rclone_worker._dispatch_queued_migration(session, migration, None, "replacement")
        is None
    )
    assert migration.complete is False
    assert migration.job_status["reconciliation_required"] is True
    assert destination.item_state == (
        ItemState.CONSTRUCTING if invalid_evidence == "reservation" else ItemState.IRRECONCILABLE
    )
    assert source.item_state == ItemState.READY
    assert destination.deleted is False
    assert migration.job_status["staging_cleanup_required"] is True


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_new_states_are_not_expired_or_usable_replicas(session, constructing_migration):
    """Protected reservations neither count toward resilience nor get deleted."""
    source, destination, _ = constructing_migration
    source.OID = destination.OID = uuid.uuid4()
    storage = await session.get(Storage, source.storage_id)
    storage.storage_phase = PhaseType.SOLID
    await session.flush()
    for state in (ItemState.CONSTRUCTING, ItemState.IRRECONCILABLE):
        destination.item_state = state
        await session.flush()
        result = await DeleteUidHeuristic(session).execute(destination.UID)
        assert result.success is False
        assert destination.deleted is False
        phases = await HighWaterMarkHeuristic(session)._phase_after_uid_removed(
            source.OID, source.UID
        )
        assert phases == PhaseType.GAS


@pytest.mark.integration_test
@pytest.mark.asyncio
@pytest.mark.parametrize("state", [ItemState.CONSTRUCTING, ItemState.IRRECONCILABLE])
async def test_container_deletion_protects_nested_migration_destinations(
    session, constructing_migration, state
):
    """Protection follows both child edges and parent pointers transitively."""
    source, destination, _ = constructing_migration
    source.item_type = "container"
    child = DataItem(UID=uuid.uuid4(), item_type="container", item_state=ItemState.READY)
    session.add(child)
    await session.flush()
    session.add(DataItemChildren(parent_data_item_uid=source.UID, data_item_uid=child.UID))
    destination.parents = child.UID
    destination.item_state = state
    await session.flush()
    result = await DeleteUidHeuristic(session).execute(source.UID)
    assert result.success is False
    assert "protected migration descendant" in result.message
    assert destination.deleted is False
    assert source.deleted is False


def test_table_names():
    """Test table names are correct."""
    assert Location.__tablename__ == "location"
    assert LocationFacility.__tablename__ == "location_facility"
    assert Storage.__tablename__ == "storage"
    assert StorageConfig.__tablename__ == "storage_config"
    assert DataItem.__tablename__ == "data_item"
    assert DataItemChildren.__tablename__ == "data_item_children"
    assert Migration.__tablename__ == "migration"


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_data_item_json_none_is_stored_as_sql_null(session):
    """Persist unset nullable data-item JSONB columns as SQL NULL."""
    item = DataItem(UID=uuid.uuid4(), item_tags=None, ACL=None, item_metadata=None)
    session.add(item)
    await session.flush()

    result = await session.execute(
        select(
            DataItem.item_tags.is_(None),
            DataItem.ACL.is_(None),
            DataItem.item_metadata.is_(None),
        ).where(DataItem.UID == item.UID)
    )
    assert result.one() == (True, True, True)


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_migration_json_none_is_stored_as_sql_null(session, constructing_migration):
    """Persist unset migration JSONB columns as SQL NULL rather than JSON null."""
    _, _, migration = constructing_migration
    migration.job_status = None
    migration.job_stats = None
    migration.migration_metadata = None
    await session.flush()

    result = await session.execute(
        select(
            Migration.job_status.is_(None),
            Migration.job_stats.is_(None),
            Migration.migration_metadata.is_(None),
        ).where(Migration.migration_id == migration.migration_id)
    )
    assert result.one() == (True, True, True)


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_migration_source_must_be_ready_and_not_deleted(engine):
    """Only non-deleted READY data items pass the migration source query."""
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    ready_uid, deleted_uid, initial_uid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uids = [ready_uid, deleted_uid, initial_uid]
    try:
        async with factory() as db_session:
            async with db_session.begin():
                db_session.add_all(
                    [
                        DataItem(UID=ready_uid, item_state=ItemState.READY, deleted=False),
                        DataItem(UID=deleted_uid, item_state=ItemState.READY, deleted=True),
                        DataItem(UID=initial_uid, item_state=ItemState.INITIALISED, deleted=False),
                    ]
                )
        for uid, error in (
            (ready_uid, "not associated with a storage"),
            (deleted_uid, "No READY data item"),
            (initial_uid, "No READY data item"),
        ):
            async with factory() as db_session:
                with pytest.raises(UnmetPreconditionForOperation, match=error):
                    await _copy_data_item(
                        db_session, uid=str(uid), destination_id=str(uuid.uuid4())
                    )
    finally:
        async with factory() as db_session:
            async with db_session.begin():
                await db_session.execute(delete(DataItem).where(DataItem.UID.in_(uids)))


@pytest.mark.integration_test
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["add", "uri"])
async def test_migration_snapshot_detects_tree_changes(engine, change):
    """The persisted copy snapshot rejects new children and changed child URIs."""
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    location_id, storage_id, root_uid, child_uid, added_uid = (uuid.uuid4() for _ in range(5))
    migration_id = None
    try:
        async with factory() as db_session:
            async with db_session.begin():
                db_session.add(
                    Location(
                        location_id=location_id,
                        location_name=f"snapshot-{location_id}",
                        location_type=LocationType.LOCAL_DEV,
                    )
                )
                await db_session.flush()
                db_session.add(
                    Storage(
                        storage_id=storage_id,
                        location_id=location_id,
                        storage_name=f"snapshot-{storage_id}",
                        storage_type=StorageType.FILESYSTEM,
                        storage_interface=StorageInterface.POSIX,
                        root_directory="/",
                    )
                )
                await db_session.flush()
                db_session.add_all(
                    [
                        DataItem(
                            UID=uid,
                            storage_id=storage_id,
                            uri=uri,
                            item_type=item_type,
                            item_state=ItemState.READY,
                            deleted=False,
                        )
                        for uid, uri, item_type in (
                            (root_uid, "/tree", "container"),
                            (child_uid, "/tree/file", "file"),
                        )
                    ]
                )
                await db_session.flush()
                db_session.add(
                    DataItemChildren(parent_data_item_uid=root_uid, data_item_uid=child_uid)
                )
                migration = Migration(
                    uid=root_uid,
                    source_storage_id=storage_id,
                    destination_storage_id=storage_id,
                    destination_uid=uuid.uuid4(),
                    destination_path="/copy",
                )
                db_session.add(migration)
                await db_session.flush()
                migration_id = migration.migration_id
                await rclone_worker._capture_source_snapshot(db_session, migration)
        async with factory() as db_session:
            async with db_session.begin():
                migration = await db_session.get(Migration, migration_id)
                items, edges = await rclone_worker._validated_source_snapshot(
                    db_session, migration
                )
                assert set(items) == {root_uid, child_uid}
                assert set(edges) == {(root_uid, child_uid)}
                if change == "uri":
                    items[child_uid].uri = "/tree/renamed"
                else:
                    db_session.add(
                        DataItem(
                            UID=added_uid,
                            storage_id=storage_id,
                            uri="/tree/new",
                            item_type="file",
                            item_state=ItemState.READY,
                            deleted=False,
                        )
                    )
                    await db_session.flush()
                    db_session.add(
                        DataItemChildren(parent_data_item_uid=root_uid, data_item_uid=added_uid)
                    )
        async with factory() as db_session:
            migration = await db_session.get(Migration, migration_id)
            with pytest.raises(ValueError, match="tree changed"):
                await rclone_worker._validated_source_snapshot(db_session, migration)
    finally:
        async with factory() as db_session:
            async with db_session.begin():
                await db_session.execute(
                    delete(DataItemChildren).where(
                        DataItemChildren.parent_data_item_uid == root_uid
                    )
                )
                if migration_id is not None:
                    await db_session.execute(
                        delete(Migration).where(Migration.migration_id == migration_id)
                    )
                await db_session.execute(
                    delete(DataItem).where(DataItem.UID.in_([root_uid, child_uid, added_uid]))
                )
                await db_session.execute(delete(Storage).where(Storage.storage_id == storage_id))
                await db_session.execute(
                    delete(Location).where(Location.location_id == location_id)
                )


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_failed_migration_reservation_rolls_back_with_outbox(engine, monkeypatch):
    """Reservation deletion and terminal status commit atomically with the outbox."""
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    location_id, storage_id, source_uid, destination_uid = (uuid.uuid4() for _ in range(4))
    migration_id = None
    try:
        async with factory() as db_session:
            async with db_session.begin():
                db_session.add(
                    Location(
                        location_id=location_id,
                        location_name=f"failure-{location_id}",
                        location_type=LocationType.LOCAL_DEV,
                    )
                )
                await db_session.flush()
                db_session.add(
                    Storage(
                        storage_id=storage_id,
                        location_id=location_id,
                        storage_name=f"failure-{storage_id}",
                        storage_type=StorageType.FILESYSTEM,
                        storage_interface=StorageInterface.POSIX,
                        root_directory="/",
                    )
                )
                await db_session.flush()
                db_session.add_all(
                    [
                        DataItem(
                            UID=uid,
                            storage_id=storage_id,
                            uri="/file",
                            item_state=state,
                            deleted=False,
                        )
                        for uid, state in (
                            (source_uid, ItemState.READY),
                            (destination_uid, ItemState.CONSTRUCTING),
                        )
                    ]
                )
                migration = Migration(
                    uid=source_uid,
                    destination_uid=destination_uid,
                    source_storage_id=storage_id,
                    destination_storage_id=storage_id,
                    destination_path="/copy",
                )
                db_session.add(migration)
                await db_session.flush()
                migration_id = migration.migration_id

        async def fail_event(**_kwargs):
            raise RuntimeError("outbox unavailable")

        original = rclone_worker.add_outbox_event
        monkeypatch.setattr(rclone_worker, "add_outbox_event", fail_event)
        with pytest.raises(RuntimeError, match="outbox unavailable"):
            async with factory() as db_session:
                async with db_session.begin():
                    migration = await db_session.get(Migration, migration_id)
                    await rclone_worker._finish_migration(
                        db_session,
                        migration,
                        None,
                        {"finished": True, "success": False},
                        None,
                        success=False,
                    )
        monkeypatch.setattr(rclone_worker, "add_outbox_event", original)
        async with factory() as db_session:
            async with db_session.begin():
                migration = await db_session.get(Migration, migration_id)
                reservation = await db_session.get(DataItem, destination_uid)
                assert migration.complete is False
                assert reservation.item_state == ItemState.CONSTRUCTING
                await rclone_worker._capture_source_snapshot(db_session, migration)
                await rclone_worker._finish_migration(
                    db_session,
                    migration,
                    None,
                    {"finished": True, "success": False},
                    None,
                    success=False,
                )
                assert migration.complete is True
                assert reservation.item_state == ItemState.IRRECONCILABLE
                assert reservation.deleted is False
                assert reservation.UID_deletion is None
        async with factory() as db_session:
            count = await db_session.scalar(
                select(func.count())  # pylint: disable=not-callable
                .select_from(MigrationSnapshotItem)
                .where(MigrationSnapshotItem.migration_id == migration_id)
            )
            assert count == 1
    finally:
        async with factory() as db_session:
            async with db_session.begin():
                if migration_id is not None:
                    await db_session.execute(
                        text("DELETE FROM dlm.outbox WHERE payload ->> 'migration_id' = :id"),
                        {"id": str(migration_id)},
                    )
                    await db_session.execute(
                        delete(Migration).where(Migration.migration_id == migration_id)
                    )
                await db_session.execute(
                    delete(DataItem).where(DataItem.UID.in_([source_uid, destination_uid]))
                )
                await db_session.execute(delete(Storage).where(Storage.storage_id == storage_id))
                await db_session.execute(
                    delete(Location).where(Location.location_id == location_id)
                )


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_worker_advisory_lease_tracks_postgres_owner_liveness(engine):
    """Verify PostgreSQL session locks distinguish active owners from removed ones."""
    worker_id = f"lease-test-{uuid.uuid4()}"
    lease = await rclone_worker._WorkerLease.acquire(engine, worker_id)
    try:
        assert lease.owner_id.startswith(f"{worker_id}:")
        await lease.ensure_active()
        assert await lease.owner_is_live(lease.owner_id)
        with pytest.raises(RuntimeError, match="already active"):
            await rclone_worker._WorkerLease.acquire(engine, worker_id)
    finally:
        await lease.close()

    assert not await lease.owner_is_live(lease.owner_id)


@pytest.mark.integration_test
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tree", "outbox", "replacement"])
async def test_local_publication_recovers_after_database_rollback(
    engine, tmp_path, monkeypatch, failure
):  # pylint: disable=too-many-locals,too-many-statements
    """A durable local-file receipt permits retry after a real transaction rolls back."""
    library = os.getenv("DLM_RCLONE_LIBRARY_PATH", "/usr/local/lib/librclone.so")
    if not os.path.isfile(library):
        pytest.skip("librclone is not installed")
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    location_id, source_id, destination_id, source_uid, destination_uid = (
        uuid.uuid4() for _ in range(5)
    )
    execution_id = uuid.uuid4()
    migration_id = None
    staging_uri = rclone_worker._migration_stage_path("/destination", destination_uid)
    stage = tmp_path / staging_uri.lstrip("/")
    final = tmp_path / "destination"
    stage.parent.mkdir(parents=True, exist_ok=True)
    stage.write_bytes(b"publication-recovery")
    config = {
        "name": f"recovery-{destination_id}",
        "type": "local",
        "root_path": str(tmp_path),
        "parameters": {},
    }
    worker_state = {
        "staging_path": staging_uri,
        "publication_pending": True,
        "snapshot_ready": True,
        "item_type": "file",
    }
    status = {"finished": True, "success": True, "_dlm_worker": worker_state}
    rclone = embedded_rclone.Rclone(library)
    original_config_path = rclone.rpc("config/paths")["config"]
    try:
        rclone.rpc("config/setpath", path=str(tmp_path / "rclone.conf"))
        async with factory() as db_session:
            async with db_session.begin():
                db_session.add(
                    Location(
                        location_id=location_id,
                        location_name=f"recovery-{location_id}",
                        location_type=LocationType.LOCAL_DEV,
                    )
                )
                await db_session.flush()
                db_session.add_all(
                    [
                        Storage(
                            storage_id=storage_id,
                            location_id=location_id,
                            storage_name=f"recovery-{storage_id}",
                            storage_type=StorageType.FILESYSTEM,
                            storage_interface=StorageInterface.POSIX,
                            root_directory="/",
                        )
                        for storage_id in (source_id, destination_id)
                    ]
                )
                await db_session.flush()
                db_session.add_all(
                    [
                        StorageConfig(
                            storage_id=destination_id, config_type=ConfigType.RCLONE, config=config
                        ),
                        DataItem(
                            UID=source_uid,
                            storage_id=source_id,
                            uri="/source",
                            item_type="file",
                            item_state=ItemState.READY,
                            deleted=False,
                        ),
                        DataItem(
                            UID=destination_uid,
                            storage_id=destination_id,
                            uri="/destination",
                            item_type="file",
                            item_state=ItemState.INITIALISED,
                            deleted=False,
                        ),
                    ]
                )
                migration = Migration(
                    uid=source_uid,
                    destination_uid=destination_uid,
                    source_storage_id=source_id,
                    destination_storage_id=destination_id,
                    destination_path="/destination",
                    execution_id=execution_id,
                    job_status=status,
                )
                db_session.add(migration)
                await db_session.flush()
                migration_id = migration.migration_id
                await rclone_worker._capture_source_snapshot(db_session, migration)
        async with factory() as db_session:
            async with db_session.begin():
                migration = await db_session.get(Migration, migration_id)
                await rclone_worker._finish_migration(
                    db_session, migration, rclone, migration.job_status, None, success=True
                )
        assert stage.exists()
        assert not final.exists()
        async with factory() as db_session:
            migration = await db_session.get(Migration, migration_id)
            receipt = migration.job_status["_dlm_worker"]["publication_receipt"]
            assert receipt["stage_identity"]["inode"]

        publication_execution_id = str(uuid.uuid4())
        publication_job_id, _ = rclone_worker._publish_staged(
            rclone,
            config,
            "/",
            "/destination",
            staging_uri,
            "file",
            publication_execution_id,
        )
        deadline = asyncio.get_running_loop().time() + 30
        while True:
            publication_status, _ = rclone_worker._poll_rclone_job(
                rclone, publication_job_id, publication_execution_id
            )
            if publication_status["finished"]:
                assert publication_status["success"] is True
                break
            if asyncio.get_running_loop().time() >= deadline:
                pytest.fail("Rclone publication did not finish")
            await asyncio.sleep(0.05)

        async with factory() as db_session:
            async with db_session.begin():
                migration = await db_session.get(Migration, migration_id)
                state = dict(migration.job_status["_dlm_worker"])
                state["publication_job_id"] = publication_job_id
                state["publication_execution_id"] = publication_execution_id
                state["publication_status"] = publication_status
                migration.job_status = {**migration.job_status, "_dlm_worker": state}
        assert not stage.exists()
        assert final.read_bytes() == b"publication-recovery"
        async with factory() as db_session:
            migration = await db_session.get(Migration, migration_id)
            assert migration.complete is False
            assert migration.job_status["_dlm_worker"]["publication_receipt"]["stage_identity"][
                "inode"
            ]

        if failure == "replacement":
            other = tmp_path / "unrelated"
            other.write_bytes(b"unrelated destination")
            other.replace(final)
            async with factory() as db_session:
                async with db_session.begin():
                    migration = await db_session.get(Migration, migration_id)
                    reservation = await db_session.get(DataItem, destination_uid)
                    await rclone_worker._finish_migration(
                        db_session, migration, rclone, migration.job_status, None, success=True
                    )
                    assert migration.complete is False
                    assert migration.job_status["reconciliation_required"] is True
                    assert reservation.item_state == ItemState.IRRECONCILABLE
                    assert reservation.deleted is False
            assert final.read_bytes() == b"unrelated destination"
            return

        async def fail(*_args, **_kwargs):
            raise RuntimeError("injected database failure")

        target = "_create_destination_tree" if failure == "tree" else "add_outbox_event"
        original = getattr(rclone_worker, target)
        monkeypatch.setattr(rclone_worker, target, fail)
        with pytest.raises(RuntimeError, match="injected"):
            async with factory() as db_session:
                async with db_session.begin():
                    migration = await db_session.get(Migration, migration_id)
                    await rclone_worker._finish_migration(
                        db_session, migration, rclone, migration.job_status, None, success=True
                    )
        monkeypatch.setattr(rclone_worker, target, original)
        async with factory() as db_session:
            async with db_session.begin():
                migration = await db_session.get(Migration, migration_id)
                reservation = await db_session.get(DataItem, destination_uid)
                assert reservation.item_state == ItemState.INITIALISED
                await rclone_worker._finish_migration(
                    db_session, migration, rclone, migration.job_status, None, success=True
                )
                assert migration.complete is True
                assert reservation.item_state == ItemState.READY
    finally:
        rclone.rpc("config/setpath", path=original_config_path)
        rclone.close()
        async with factory() as db_session:
            async with db_session.begin():
                if migration_id is not None:
                    await db_session.execute(
                        text("DELETE FROM dlm.outbox WHERE payload ->> 'migration_id' = :id"),
                        {"id": str(migration_id)},
                    )
                    await db_session.execute(
                        delete(Migration).where(Migration.migration_id == migration_id)
                    )
                await db_session.execute(
                    delete(DataItem).where(DataItem.UID.in_([source_uid, destination_uid]))
                )
                await db_session.execute(
                    delete(StorageConfig).where(StorageConfig.storage_id == destination_id)
                )
                await db_session.execute(
                    delete(Storage).where(Storage.storage_id.in_([source_id, destination_id]))
                )
                await db_session.execute(
                    delete(Location).where(Location.location_id == location_id)
                )


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_concurrent_migrations_reserve_overlapping_destinations(engine):
    """Competing migration requests cannot reserve overlapping paths on one storage."""
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    location_id, source_id, destination_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    source_uids = [uuid.uuid4(), uuid.uuid4()]

    async def request_copy(source_uid, path):
        async with factory() as db_session:
            try:
                return await _copy_data_item(
                    db_session, uid=str(source_uid), destination_id=str(destination_id), path=path
                )
            except UnmetPreconditionForOperation as exc:
                return exc

    try:
        async with factory() as db_session:
            async with db_session.begin():
                db_session.add(
                    Location(
                        location_id=location_id,
                        location_name=f"migration-test-{location_id}",
                        location_type=LocationType.LOCAL_DEV,
                    )
                )
                await db_session.flush()
                db_session.add_all(
                    [
                        Storage(
                            storage_id=storage_id,
                            location_id=location_id,
                            storage_name=f"migration-test-{storage_id}",
                            storage_type=StorageType.FILESYSTEM,
                            storage_interface=StorageInterface.POSIX,
                            root_directory="/",
                        )
                        for storage_id in (source_id, destination_id)
                    ]
                )
                await db_session.flush()
                db_session.add_all(
                    [
                        StorageConfig(
                            storage_id=storage_id,
                            config_type=ConfigType.RCLONE,
                            config={"name": str(storage_id), "type": "alias", "parameters": {}},
                        )
                        for storage_id in (source_id, destination_id)
                    ]
                    + [
                        DataItem(
                            UID=uid,
                            storage_id=source_id,
                            uri=f"/source/{uid}",
                            item_state=ItemState.READY,
                        )
                        for uid in source_uids
                    ]
                )
        results = await asyncio.gather(
            request_copy(source_uids[0], "/destination"),
            request_copy(source_uids[1], "/destination/child"),
        )
        assert sum(isinstance(result, dict) for result in results) == 1
        assert sum(isinstance(result, UnmetPreconditionForOperation) for result in results) == 1
    finally:
        async with factory() as db_session:
            async with db_session.begin():
                await db_session.execute(
                    delete(Migration).where(Migration.destination_storage_id == destination_id)
                )
                await db_session.execute(
                    delete(DataItem).where(DataItem.storage_id.in_([source_id, destination_id]))
                )
                await db_session.execute(
                    delete(StorageConfig).where(
                        StorageConfig.storage_id.in_([source_id, destination_id])
                    )
                )
                await db_session.execute(
                    delete(Storage).where(Storage.storage_id.in_([source_id, destination_id]))
                )
                await db_session.execute(
                    delete(Location).where(Location.location_id == location_id)
                )


@pytest.fixture(name="engine")
async def engine_fixture() -> AsyncGenerator[AsyncEngine, None]:
    """Create an async SQLAlchemy engine for the test database.

    Uses the DATABASE_URL environment variable if set.
    """
    db_url = os.getenv(
        "DATABASE_URL", "postgresql+asyncpg://ska_dlm_admin:password@dlm_db:5432/ska_dlm_testing"
    )

    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://")

    engine = create_async_engine(db_url)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture(name="connection")
async def connection_fixture(engine):
    """Create test suite scope db connection."""
    async with engine.connect() as connection:
        yield connection


@pytest.fixture(scope="function", name="session")
async def session(connection) -> AsyncGenerator[AsyncSession, None]:
    """Create an async session for testing."""
    # pylint: disable=redefined-outer-name
    async with connection.begin() as outer_txn:
        async with connection.begin_nested():
            async with sessionmaker(
                bind=connection,
                class_=AsyncSession,
                expire_on_commit=False,
            )() as session:  # type: ignore
                yield session

        await outer_txn.rollback()  # rolls back everything created during the test


# pylint: disable=too-few-public-methods, redefined-outer-name
@pytest.mark.integration_test
class TestLocation:
    """Test Location model."""

    @pytest.mark.asyncio
    async def test_create_location(self, session):
        """Test creating a Location."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
            location_city="Test City",
        )
        session.add(location)
        await session.commit()

        assert location.location_name == "test-location"
        assert location.location_type == LocationType.LOCAL_DEV
        assert location.location_country == LocationCountry.UK
        assert location.location_city == "Test City"
        assert isinstance(location.location_id, uuid.UUID)


# pylint: disable=too-few-public-methods
@pytest.mark.integration_test
class TestStorage:
    """Test Storage model."""

    @pytest.mark.asyncio
    async def test_create_storage(self, session):
        """Test creating a Storage."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
        )
        session.add(location)
        await session.commit()

        print(f"Created location with ID: {location.location_id}")

        storage = Storage(
            location_id=location.location_id,
            storage_name="test-storage",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
            storage_phase=PhaseType.GAS,
        )
        session.add(storage)
        await session.commit()

        assert storage.storage_name == "test-storage"
        assert storage.storage_type == StorageType.FILESYSTEM
        assert storage.storage_interface == StorageInterface.POSIX
        assert storage.storage_phase == PhaseType.GAS
        assert storage.location_id == location.location_id


# pylint: disable=too-few-public-methods
@pytest.mark.integration_test
class TestStorageConfig:
    """Test StorageConfig model."""

    @pytest.mark.asyncio
    async def test_create_storage_config(self, session):
        """Test creating a StorageConfig."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
        )
        session.add(location)
        await session.commit()

        storage = Storage(
            location_id=location.location_id,
            storage_name="test-storage",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
        )
        session.add(storage)
        await session.commit()

        config = StorageConfig(
            storage_id=storage.storage_id,
            config_type=ConfigType.RCLONE,
            config={"key": "value"},
        )
        session.add(config)
        await session.commit()

        assert config.config_type == ConfigType.RCLONE
        assert config.config == {"key": "value"}
        assert config.storage_id == storage.storage_id


# pylint: disable=too-few-public-methods
@pytest.mark.integration_test
class TestDataItem:
    """Test DataItem model."""

    @pytest.mark.asyncio
    async def test_create_data_item(self, session):
        """Test creating a DataItem."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
        )
        session.add(location)
        await session.commit()

        storage = Storage(
            location_id=location.location_id,
            storage_name="test-storage",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
        )
        session.add(storage)
        await session.commit()

        item = DataItem(
            OID=uuid.uuid4(),
            uri="test-uri",
            item_name="test-item",
            storage_id=storage.storage_id,
            item_mime_type=MimeType.APPLICATION_FITS,
            UID_phase=PhaseType.GAS,
            OID_phase=PhaseType.GAS,
            item_state=ItemState.INITIALISED,
            target_phase=PhaseType.SOLID,
        )
        session.add(item)
        await session.commit()

        assert item.item_name == "test-item"
        assert item.item_mime_type == MimeType.APPLICATION_FITS
        assert item.item_state == ItemState.INITIALISED
        assert item.storage_id == storage.storage_id


# pylint: disable=too-few-public-methods
@pytest.mark.integration_test
class TestMigration:
    """Test Migration model."""

    @pytest.mark.asyncio
    async def test_create_migration(self, session):
        """Test creating a Migration."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
        )
        session.add(location)
        await session.commit()

        source_storage = Storage(
            location_id=location.location_id,
            storage_name="source-storage",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
        )
        dest_storage = Storage(
            location_id=location.location_id,
            storage_name="dest-storage",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
        )
        session.add_all([source_storage, dest_storage])
        await session.commit()

        migration = Migration(
            job_id=123,
            uid=uuid.uuid4(),
            url="test-url",
            source_storage_id=source_storage.storage_id,
            destination_storage_id=dest_storage.storage_id,
        )
        session.add(migration)
        await session.commit()

        assert migration.job_id == 123
        assert migration.source_storage_id == source_storage.storage_id
        assert migration.destination_storage_id == dest_storage.storage_id


@pytest.mark.integration_test
class TestRelationships:
    """Test relationships between models."""

    @pytest.mark.asyncio
    async def test_location_has_storages(self, session):
        """Test Location to Storage relationship."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
        )
        session.add(location)
        await session.commit()

        storage1 = Storage(
            location_id=location.location_id,
            storage_name="storage1",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
        )
        storage2 = Storage(
            location_id=location.location_id,
            storage_name="storage2",
            storage_type=StorageType.OBJECTSTORE,
            storage_interface=StorageInterface.S3,
        )
        session.add_all([storage1, storage2])
        await session.commit()

        # Check storages
        result = await session.execute(
            Storage.__table__.select().where(Storage.location_id == location.location_id)
        )
        storages = result.fetchall()
        assert len(storages) == 2

    @pytest.mark.asyncio
    async def test_storage_has_data_items(self, session):
        """Test Storage to DataItem relationship."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
        )
        session.add(location)
        await session.commit()

        storage = Storage(
            location_id=location.location_id,
            storage_name="test-storage",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
        )
        session.add(storage)
        await session.commit()

        data_item1 = DataItem(
            OID=uuid.uuid4(),
            item_name="item1",
            storage_id=storage.storage_id,
            item_state=ItemState.READY,
        )
        data_item2 = DataItem(
            OID=uuid.uuid4(),
            item_name="item2",
            storage_id=storage.storage_id,
            item_state=ItemState.INITIALISED,
        )
        session.add_all([data_item1, data_item2])
        await session.commit()

        # Check data items
        result = await session.execute(
            DataItem.__table__.select().where(DataItem.storage_id == storage.storage_id)
        )
        data_items = result.fetchall()
        assert len(data_items) == 2

    @pytest.mark.asyncio
    async def test_storage_has_config(self, session):
        """Test Storage to StorageConfig relationship."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
        )
        session.add(location)
        await session.commit()

        storage = Storage(
            location_id=location.location_id,
            storage_name="test-storage",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
        )
        session.add(storage)
        await session.commit()

        config = StorageConfig(
            storage_id=storage.storage_id,
            config_type=ConfigType.RCLONE,
            config={"rclone_config": "data"},
        )
        session.add(config)
        await session.commit()

        # Check config
        result = await session.execute(
            StorageConfig.__table__.select().where(StorageConfig.storage_id == storage.storage_id)
        )
        storage_config = result.first()
        assert storage_config is not None
        assert storage_config.config_type == ConfigType.RCLONE

    @pytest.mark.asyncio
    async def test_location_facility_has_locations(self, session):
        """Test LocationFacility to Location relationship."""
        facility = LocationFacility(id="test-facility")
        session.add(facility)
        await session.commit()

        location1 = Location(
            location_name="loc1",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
            location_facility=facility.id,
        )
        location2 = Location(
            location_name="loc2",
            location_type=LocationType.MID_INTEGRATION,
            location_country=LocationCountry.AU,
            location_facility=facility.id,
        )
        session.add_all([location1, location2])
        await session.commit()

        # Check locations
        result = await session.execute(
            Location.__table__.select().where(Location.location_facility == facility.id)
        )
        locations = result.fetchall()
        assert len(locations) == 2

    @pytest.mark.asyncio
    async def test_migration_has_storages(self, session):
        """Test Migration relationships to storages."""
        location = Location(
            location_name="test-location",
            location_type=LocationType.LOCAL_DEV,
            location_country=LocationCountry.UK,
        )
        session.add(location)
        await session.commit()

        source = Storage(
            location_id=location.location_id,
            storage_name="source",
            storage_type=StorageType.FILESYSTEM,
            storage_interface=StorageInterface.POSIX,
        )
        dest = Storage(
            location_id=location.location_id,
            storage_name="dest",
            storage_type=StorageType.OBJECTSTORE,
            storage_interface=StorageInterface.S3,
        )
        session.add_all([source, dest])
        await session.commit()

        migration = Migration(
            job_id=456,
            uid=uuid.uuid4(),
            url="migration-url",
            source_storage_id=source.storage_id,
            destination_storage_id=dest.storage_id,
        )
        session.add(migration)
        await session.commit()

        # Check migration storages
        result = await session.execute(Migration.__table__.select().where(Migration.job_id == 456))
        mig = result.first()
        assert mig.source_storage_id == source.storage_id
        assert mig.destination_storage_id == dest.storage_id
