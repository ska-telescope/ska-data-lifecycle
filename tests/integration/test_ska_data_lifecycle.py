#!/usr/bin/env python

"""Tests for `ska_data_lifecycle` module."""

import datetime
import time
from uuid import UUID

import inflect
import pytest

from ska_dlm import CONFIG, data_item
from ska_dlm.common_types import ItemState, PhaseType
from ska_dlm.dlm_db import (
    create_async_sql_engine,
    create_async_sql_session,
    get_async_database_url,
)
from ska_dlm.dlm_db.db_access import DB
from ska_dlm.dlm_heuristics import IncreaseOidPhaseHeuristic
from ska_dlm.dlm_ingest.dlm_ingest_requests import ItemType
from ska_dlm.exceptions import DatabaseOperationError, InvalidQueryParameters, ValueAlreadyInDB
from tests.common_local import DlmTestClientLocal
from tests.integration.client.dlm_gateway_client import get_token
from tests.integration.client.dlm_migration_client import get_migration_record
from tests.test_env import DlmTestClient

ROOT = "/dlm/"
RCLONE_TEST_FILE_PATH = "/dlm/MyDisk/testfile"
TEST_URI = "/dlm/MyDisk/testfile"
ROOT_DIRECTORY1 = "/dlm/MyDisk/"
ROOT_DIRECTORY2 = "/dlm/MyDisk2/"

"""A file that is available locally in the rclone container"""
RCLONE_TEST_FILE_CONTENT = "license content"
RCLONE_TEST_FILE_SIZE = 15  # bytes
TODAY_DATE = datetime.datetime.now()
METADATA_RECEIVED = {
    "execution_block": "eb-meta-20240723-00000",
}


def _clear_database():
    DB.delete(CONFIG.DLM.migration_table)
    DB.delete("data_item_children")
    DB.delete(CONFIG.DLM.dlm_table)


@pytest.fixture(name="auth", scope="session", autouse=True)
def setup_auth(env, request):
    """Initialise Auth per session."""
    # this should only run once per test suite
    if request.config.getoption("--auth") == "1":
        token = get_token("admin", "admin", env.get_gateway_url())
        token = token["access_token"]
        env.request_requests.TOKEN = token
        env.data_item_requests.TOKEN = token
        env.ingest_requests.TOKEN = token
        env.storage_requests.TOKEN = token
        env.migration_requests.TOKEN = token


@pytest.fixture(scope="function", autouse=True)
def setup(env):
    """Initialise test storage and rclone configuration."""
    _clear_database()
    env.clear_rclone_data(ROOT_DIRECTORY1)
    env.clear_rclone_data(ROOT_DIRECTORY2)
    env.create_rclone_directory(ROOT_DIRECTORY1)
    env.create_rclone_directory(ROOT_DIRECTORY2)
    env.write_rclone_file_content(RCLONE_TEST_FILE_PATH, RCLONE_TEST_FILE_CONTENT)

    yield

    _clear_database()
    env.clear_rclone_data(ROOT_DIRECTORY1)
    env.clear_rclone_data(ROOT_DIRECTORY2)


def __initialise_data_item(env):
    """Test data_item init."""
    engine = inflect.engine()
    success = True
    for i in range(1, 51, 1):
        ordinal = engine.number_to_words(engine.ordinal(i))
        uid = env.ingest_requests.init_data_item(f"this/is/the/{ordinal}/test/item")
        if uid is None:
            success = False
    assert success


@pytest.mark.integration_test
def test_register_data_item_with_metadata(env):
    """Test the register_data_item function with provided metadata."""
    uid = env.ingest_requests.register_data_item(
        item_name="/my/ingest/test/item2",
        uri=TEST_URI,
        storage_name="local",
        metadata=METADATA_RECEIVED,
    )
    assert len(uid) == 36
    with pytest.raises(ValueAlreadyInDB, match="Item is already registered"):
        env.ingest_requests.register_data_item(
            item_name="/my/ingest/test/item2",
            uri=TEST_URI,
            storage_name="local",
            metadata=METADATA_RECEIVED,
        )


@pytest.mark.integration_test
def test_query_expired_empty(env):
    """Test the query expired returning an empty set."""
    result = env.request_requests.query_expired()
    assert len(result) == 0


@pytest.mark.integration_test
def test_query_expired(env):
    """Test the query expired returning records."""
    if not isinstance(env, DlmTestClientLocal):
        pytest.skip("Unprocessable Entity")

    __initialise_data_item(env)
    uid = env.data_item_requests.query_data_item()[0]["uid"]
    offset = datetime.timedelta(days=1)
    data_item.set_state(uid=uid, state=ItemState.READY)
    result = env.request_requests.query_expired(offset)
    assert len(result) != 0


@pytest.mark.integration_test
def test_location_init(env, request):
    """Test initialisation on a location."""
    location_id = env.storage_requests.init_location("TestLocation", "low-integration")
    location = env.storage_requests.query_location(location_name="TestLocation")[0]
    assert location["location_type"] == "low-integration"

    def cleanup():
        DB.delete(CONFIG.DLM.location_table, params={"location_id": f"eq.{location_id}"})

    request.addfinalizer(cleanup)


@pytest.mark.integration_test
def test_location_init_with_invalid_facility(env):
    """Test that invalid location_facility raises a DatabaseOperationError."""
    with pytest.raises(DatabaseOperationError) as exc_info:
        env.storage_requests.init_location(
            "TestLocationFailure", "low-integration", location_facility="InvalidFacility"
        )
    assert "foreign key" in str(exc_info.value).lower()


@pytest.mark.integration_test
def test_set_uri_state_phase(env):
    """Update a data_item record with the pointer to a file."""
    uid = env.ingest_requests.init_data_item(item_name="this/is/the/first/test/item")
    storage_id = env.storage_requests.query_storage(storage_name="local")[0]["storage_id"]
    data_item.set_uri(uid, TEST_URI, storage_id)
    assert env.data_item_requests.query_data_item(uid=uid)[0]["uri"] == TEST_URI
    data_item.set_state(uid, ItemState.READY)
    data_item.set_phase(uid, PhaseType.PLASMA)
    items = env.data_item_requests.query_data_item(uid=uid)
    assert len(items) == 1
    assert items[0]["item_state"] == "READY"
    assert items[0]["uid_phase"] == "PLASMA"


# TODO: We don't want RCLONE_TEST_FILE_PATH to disappear after one test run.
@pytest.mark.integration_test
def test_delete_item_payload(env):
    """Delete the payload of a data_item."""
    fpath = TEST_URI
    storage_id = env.storage_requests.query_storage(storage_name="local")[0]["storage_id"]
    uid = env.ingest_requests.register_data_item(item_name=fpath, uri=fpath, storage_name="local")
    data_item.set_state(uid, ItemState.READY)
    data_item.set_uri(uid, fpath, storage_id)
    queried_uid = env.data_item_requests.query_data_item(item_name=fpath)[0]["uid"]
    assert uid == queried_uid

    # TODO: not a client endpoint
    # pylint: disable-next=import-outside-toplevel
    from ska_dlm.dlm_storage.dlm_storage_requests import delete_data_item_payload

    delete_data_item_payload(uid)
    assert env.data_item_requests.query_data_item(item_name=fpath)[0]["uri"] == fpath
    assert env.data_item_requests.query_data_item(item_name=fpath)[0]["item_state"] == "DELETED"


def __get_migration(record, count=100):
    """Wait for migration to complete or timeout."""
    total_count = 0
    while True:
        # check that a query for all migrations returns the details of this single migration
        migration_record = get_migration_record(record["migration_id"])
        # Rclone can finish copying to staging before DLM publishes the result.
        if not migration_record[0]["complete"]:
            total_count += 1
            time.sleep(0.5)
        else:
            break

        if total_count == count:
            raise TimeoutError(f"Migration did not complete: {migration_record[0]['job_status']}")

    return migration_record


@pytest.mark.integration_test
def test_copy(env: DlmTestClient):
    """Copy a test file from one storage to another."""
    # Integration tests like test_copy relies on the DLM manager services running
    # in the background and are therefore skipped when unit tests are executed.
    # The unit tests directly imports the DLM python library and does not start the DLM managers.

    if isinstance(env, DlmTestClientLocal):
        pytest.skip("Unprocessable Entity")

    dest_id = env.storage_requests.query_storage("dlm-archive")[0]["storage_id"]
    uid = env.ingest_requests.register_data_item(
        item_name="/my/ingest/test/item2",
        uri=TEST_URI,
        storage_name="local",
        item_size=RCLONE_TEST_FILE_SIZE,
        decompressed_size=RCLONE_TEST_FILE_SIZE,
    )
    assert len(uid) == 36
    dest = f"{ROOT_DIRECTORY2}/testfile_copy"
    copy_item_record = env.migration_requests.copy_data_item(
        uid=uid, destination_id=dest_id, path=dest
    )
    assert RCLONE_TEST_FILE_CONTENT == env.get_rclone_local_file_content(RCLONE_TEST_FILE_PATH)

    migration_record = __get_migration(copy_item_record)

    assert len(migration_record) == 1
    assert migration_record[0]["destination_storage_id"] == dest_id
    assert migration_record[0]["uid"] == uid
    assert migration_record[0]["complete"] is True
    assert isinstance(migration_record[0]["job_id"], int)
    assert migration_record[0]["job_status"]["finished"] is True
    assert migration_record[0]["job_status"]["success"] is True, migration_record[0]["job_status"]
    assert migration_record[0]["job_stats"]["bytes"] == RCLONE_TEST_FILE_SIZE

    # Check the data item has been set to READY
    dest_data_item = env.data_item_requests.query_data_item(
        uid=migration_record[0]["destination_uid"]
    )
    assert dest_data_item[0]["item_state"] == "READY"
    assert dest_data_item[0]["item_size"] == RCLONE_TEST_FILE_SIZE
    assert dest_data_item[0]["decompressed_size"] == RCLONE_TEST_FILE_SIZE
    assert env.data_item_requests.query_data_item(uid=uid)[0]["item_state"] == "READY"

    # Test the filter on query migrations
    destination_storage_id = migration_record[0]["destination_storage_id"]
    migrations = env.migration_requests.query_migrations(storage_id=destination_storage_id)
    assert len(migrations) == 1

    yesterday = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    migrations = env.migration_requests.query_migrations(start_date=yesterday)
    assert len(migrations) == 1

    tomorrow = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    migrations = env.migration_requests.query_migrations(start_date=tomorrow)
    assert len(migrations) == 0

    migrations = env.migration_requests.query_migrations(end_date=yesterday)
    assert len(migrations) == 0

    migrations = env.migration_requests.query_migrations(end_date=tomorrow)
    assert len(migrations) == 1


@pytest.mark.integration_test
@pytest.mark.asyncio
async def test_increase_oid_phase_heuristic(env, request):  # pylint: disable=too-many-locals
    """Run the OID phase increase heuristic through a real Rclone copy."""
    local_storage = env.storage_requests.query_storage(storage_name="local")[0]
    archive_storage = env.storage_requests.query_storage(storage_name="dlm-archive")[0]
    storage_id = local_storage["storage_id"]
    archive_storage_id = archive_storage["storage_id"]
    original_storage_phase = local_storage["storage_phase"]
    original_archive_root = archive_storage["root_directory"]

    oid = None
    uid = None

    def cleanup():
        if oid:
            DB.delete(CONFIG.DLM.migration_table, params={"uid": f"eq.{uid}"})
            DB.delete(CONFIG.DLM.dlm_table, params={"oid": f"eq.{oid}"})
        DB.update(
            CONFIG.DLM.storage_table,
            params={"storage_id": f"eq.{storage_id}"},
            json={"storage_phase": original_storage_phase},
        )
        DB.update(
            CONFIG.DLM.storage_table,
            params={"storage_id": f"eq.{archive_storage_id}"},
            json={"root_directory": original_archive_root},
        )

    request.addfinalizer(cleanup)

    DB.update(
        CONFIG.DLM.storage_table,
        params={"storage_id": f"eq.{storage_id}"},
        json={"storage_phase": PhaseType.GAS.value},
    )
    DB.update(
        CONFIG.DLM.storage_table,
        params={"storage_id": f"eq.{archive_storage_id}"},
        json={"root_directory": "/dlm/MyDisk2"},
    )
    env.create_rclone_directory(f"{ROOT_DIRECTORY2}dlm/MyDisk")

    uid = env.ingest_requests.register_data_item(
        item_name="/my/ingest/test/heuristic-copy",
        uri=TEST_URI,
        storage_name="local",
        item_size=RCLONE_TEST_FILE_SIZE,
        decompressed_size=RCLONE_TEST_FILE_SIZE,
    )
    item = env.data_item_requests.query_data_item(uid=uid)[0]
    oid = item["oid"]

    async with create_async_sql_engine(
        get_async_database_url("DLM_HEURISTIC_DATABASE_URL")
    ) as engine:
        async with create_async_sql_session(engine) as session:
            result = await IncreaseOidPhaseHeuristic(session).execute(
                UUID(oid), PhaseType.GAS, PhaseType.SOLID
            )
            assert result.success, result.message
            await session.commit()

    assert result.data["new_uid"] != uid
    assert str(result.data["target_storage_id"]) == archive_storage_id
    copied_items = env.data_item_requests.query_data_item(
        oid=oid, storage_id=result.data["target_storage_id"]
    )
    assert [item["uid"] for item in copied_items] == [result.data["new_uid"]]

    migration_record = __get_migration({"migration_id": result.data["migration_id"]})
    assert migration_record[0]["origin"] == "IncreaseOidPhaseHeuristic"
    assert migration_record[0]["complete"] is True
    assert migration_record[0]["job_status"]["finished"] is True
    assert migration_record[0]["job_status"]["success"] is True, migration_record[0]["job_status"]
    assert migration_record[0]["job_stats"]["bytes"] == RCLONE_TEST_FILE_SIZE


@pytest.mark.integration_test
def test_copy_failed(env: DlmTestClient):
    """Keep the reserved destination unpublished on Rclone failure."""
    # NOTE: this test will not work without requests being made via a gateway

    if isinstance(env, DlmTestClientLocal):
        pytest.skip("Unprocessable Entity")

    dest_id = env.storage_requests.query_storage("dlm-archive")[0]["storage_id"]

    uid = env.ingest_requests.register_data_item(
        item_name="/my/ingest/test/item2", uri=TEST_URI, storage_name="local"
    )
    # Copy to an invalid path to trigger a failure in Rclone.
    assert len(uid) == 36
    dest = "/root/testfile_copy"
    copy_item_record = env.migration_requests.copy_data_item(
        uid=uid, destination_id=dest_id, path=dest
    )
    assert RCLONE_TEST_FILE_CONTENT == env.get_rclone_local_file_content(RCLONE_TEST_FILE_PATH)

    migration_record = __get_migration(copy_item_record)

    data_item_record = env.data_item_requests.query_data_item(
        uid=migration_record[0]["destination_uid"]
    )
    assert len(data_item_record) == 1
    assert data_item_record[0]["item_state"] == "IRRECONCILABLE"
    assert data_item_record[0]["deleted"] is False
    assert data_item_record[0]["uid_deletion"] is None
    assert migration_record[0]["job_status"]["success"] is False
    assert env.data_item_requests.query_data_item(uid=uid)[0]["item_state"] == "READY"


@pytest.mark.integration_test
def test_copy_container(env):
    """Copy a container from one storage to another."""
    # NOTE: this test will not work without requests being made via a gateway

    if isinstance(env, DlmTestClientLocal):
        pytest.skip("Unprocessable Entity")

    file1_data = "Some data"
    file2_data = "More data"

    env.create_rclone_directory(f"{ROOT_DIRECTORY1}/container/dir1")
    env.write_rclone_file_content(f"{ROOT_DIRECTORY1}/container/file1", file1_data)
    env.write_rclone_file_content(f"{ROOT_DIRECTORY1}/container/dir1/file2", file2_data)

    dest_id = env.storage_requests.query_storage("dlm-archive")[0]["storage_id"]

    uid_root = env.ingest_requests.register_data_item(
        item_name="container",
        uri=f"{ROOT_DIRECTORY1}/container/",
        item_type=ItemType.CONTAINER,
        storage_name="local",
        parents=None,
    )
    assert len(uid_root) == 36

    dir1_uid = env.ingest_requests.register_data_item(
        item_name="container/dir1",
        uri=f"{ROOT_DIRECTORY1}/container/dir1",
        item_type=ItemType.CONTAINER,
        storage_name="local",
        parents=uid_root,
    )
    assert len(dir1_uid) == 36

    file1_uid = env.ingest_requests.register_data_item(
        item_name="container/file1",
        uri=f"{ROOT_DIRECTORY1}/container/file1",
        item_type=ItemType.FILE,
        storage_name="local",
        parents=uid_root,
    )
    assert len(file1_uid) == 36

    file2_uid = env.ingest_requests.register_data_item(
        item_name="container/dir1/file2",
        uri=f"{ROOT_DIRECTORY1}/container/dir1/file2",
        item_type=ItemType.FILE,
        storage_name="local",
        parents=dir1_uid,
    )
    assert len(file2_uid) == 36

    dest = f"{ROOT_DIRECTORY2}/container-copy"
    result = env.migration_requests.copy_data_item(uid=uid_root, destination_id=dest_id, path=dest)

    # check that a query for all migrations returns the details of this single migration
    result = __get_migration(result)

    assert len(result) == 1
    assert result[0]["destination_storage_id"] == dest_id
    assert result[0]["complete"] is True
    assert result[0]["job_status"]["finished"] is True
    assert result[0]["job_status"]["success"] is True, result[0]["job_status"]
    assert result[0]["job_stats"]["bytes"] == len(file1_data) + len(file2_data)
    destination_items = env.data_item_requests.query_data_item(storage_id=dest_id)
    assert len(destination_items) == 4
    assert all(item["item_state"] == "READY" for item in destination_items)
    copied_root = next(
        item for item in destination_items if item["uid"] == result[0]["destination_uid"]
    )
    copied_dir = next(item for item in destination_items if item["item_name"] == "container/dir1")
    assert copied_dir["parents"] == copied_root["uid"]


@pytest.mark.integration_test
def test_update_item_tags(env):
    """Update the item_tags field of a data_item."""
    _ = env.ingest_requests.register_data_item(
        item_name="/my/ingest/test/item2", uri=TEST_URI, storage_name="local"
    )
    res = env.data_item_requests.update_item_tags(
        "/my/ingest/test/item2", item_tags={"a": "SKA", "b": "DLM", "c": "dummy"}
    )
    assert res
    res = env.data_item_requests.update_item_tags(
        "/my/ingest/test/item2", item_tags={"c": "Hello", "d": "World"}
    )
    assert res
    tags = env.data_item_requests.query_data_item(item_name="/my/ingest/test/item2")[0][
        "item_tags"
    ]
    assert tags == {"a": "SKA", "b": "DLM", "c": "Hello", "d": "World"}


@pytest.mark.integration_test
def test_update_item_tags_exception(env):
    """Update the item_tags field of a data_item."""
    _ = env.ingest_requests.register_data_item(
        item_name="/my/ingest/test/item2", uri=TEST_URI, storage_name="local"
    )
    with pytest.raises(InvalidQueryParameters):
        data_item.update_item_tags(
            "/my/ingest/test/missing", item_tags={"a": "SKA", "b": "DLM", "c": "dummy"}
        )

    assert [] == env.data_item_requests.query_data_item(item_name="/my/ingest/test/missing")


@pytest.mark.integration_test
def test_expired_by_storage_daemon(env):
    """Test an expired data item is deleted by the storage manager."""
    fname = TEST_URI
    # test no expired items were found
    result = env.request_requests.query_expired()
    assert len(result) == 0

    # test no deleted items were found
    result = env.request_requests.query_deleted()
    assert len(result) == 0

    # add an item, and expire immediately
    uid = env.ingest_requests.register_data_item(item_name=fname, uri=fname, storage_name="local")
    data_item.set_state(uid=uid, state=ItemState.READY)
    data_item.set_uid_expiration(uid, "2000-01-01")

    # check the expired item was found
    result = env.request_requests.query_expired()
    assert len(result) == 1

    # TODO: expire uid's and let heuristics delete it
    # pylint: disable-next=import-outside-toplevel
    from ska_dlm.dlm_storage.dlm_storage_requests import delete_uids

    delete_uids()

    # check that the daemon deleted the item
    result = env.request_requests.query_deleted()
    assert result[0]["uid"] == uid


@pytest.mark.integration_test
def test_populate_metadata_col(env):
    """Test that the metadata is correctly saved to the data_item metadata column."""
    # Register data item with metadata
    uid = env.ingest_requests.register_data_item(
        item_name="/my/metadata/test/item",  # item_name
        uri=TEST_URI,  # uri
        storage_name="local",  # storage_name
        metadata=METADATA_RECEIVED,  # metadata
    )

    metadata_str_from_db = env.data_item_requests.query_data_item(uid=uid)
    METADATA_RECEIVED["uid"] = uid
    METADATA_RECEIVED["item_name"] = "/my/metadata/test/item"
    assert metadata_str_from_db[0]["metadata"] == METADATA_RECEIVED

    metadata_dict_from_db = metadata_str_from_db[0]["metadata"]
    assert isinstance(metadata_dict_from_db, dict)  # otherwise the data might be double encoded

    assert isinstance(metadata_dict_from_db["execution_block"], str)


@pytest.mark.integration_test
def test_query_migration(env: DlmTestClient):
    """Test that query migration returns an empty set."""
    result = env.migration_requests.query_migrations()
    assert len(result) == 0
