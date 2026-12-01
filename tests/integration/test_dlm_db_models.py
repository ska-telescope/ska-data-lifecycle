# pylint: disable=too-many-lines

"""Unit tests for DLM SQLAlchemy models."""

# pylint: disable=protected-access

import asyncio
import os
import uuid
from collections.abc import AsyncGenerator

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
from ska_dlm.dlm_migration import rclone_worker
from ska_dlm.dlm_migration.dlm_migration_requests import _copy_data_item
from ska_dlm.exceptions import UnmetPreconditionForOperation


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
                            (destination_uid, ItemState.INITIALISED),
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
                assert reservation.item_state == ItemState.INITIALISED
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
                assert reservation.item_state == ItemState.DELETED
                assert reservation.deleted is True
                assert reservation.UID_deletion is not None
        async with factory() as db_session:
            count = await db_session.scalar(
                select(func.count())  # pylint: disable=not-callable
                .select_from(MigrationSnapshotItem)
                .where(MigrationSnapshotItem.migration_id == migration_id)
            )
            assert count == 0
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
                    assert reservation.item_state == ItemState.INITIALISED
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
