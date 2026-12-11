# pylint: disable=too-many-lines

"""Tests for Rclone migration-worker helpers."""

# pylint: disable=protected-access

import logging
import os
import time
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ska_dlm import embedded_rclone
from ska_dlm.common_types import ItemState, PhaseType
from ska_dlm.dlm_db import DataItem, Migration
from ska_dlm.dlm_migration import dlm_migration_requests, rclone_worker
from ska_dlm.dlm_migration.rclone_worker import (
    _copy_request,
    _destination_uri,
    _dispatch_migration,
    _execute_rclone_copy,
    _item_copy_values,
    _migration_stage_path,
    _poll_rclone_job,
    _publish_staged,
    _recover_owned_migrations,
    _remote_retry_enabled,
    _storage_remote_path,
)
from ska_dlm.exceptions import InvalidQueryParameters, UnmetPreconditionForOperation


class _Transaction:
    """Minimal async transaction context manager."""

    async def __aenter__(self):
        """Enter the fake transaction."""
        return self

    async def __aexit__(self, *_exc_info):
        """Leave the fake transaction."""
        return False


class _MigrationSession:
    """Capture the source query and return a configured source item."""

    def __init__(self, source_item, active_migration_id=None, storage_rows=None):
        self.source_item = source_item
        self.statement = None
        self.statements = []
        self.active_migration_id = active_migration_id
        self.scalar_calls = 0
        self.storage_rows = storage_rows
        self.added = []

    async def scalars(self, _statement):
        """Return no conflicting destination reservations."""
        return SimpleNamespace(all=lambda: [])

    def in_transaction(self):
        """Report that the session has not started a transaction."""
        return False

    def begin(self):
        """Start a fake transaction."""
        return _Transaction()

    async def scalar(self, statement):
        """Return the configured source or active-migration row."""
        self.statement = statement
        self.statements.append(statement)
        self.scalar_calls += 1
        return self.source_item if self.scalar_calls == 1 else self.active_migration_id

    async def execute(self, _statement):
        """Return configured storage and Rclone configuration rows."""
        return SimpleNamespace(first=lambda: self.storage_rows)

    def add(self, value):
        """Capture a pending ORM row."""
        self.added.append(value)

    async def flush(self):
        """Accept pending ORM rows."""

    async def refresh(self, migration):
        """Populate the generated migration ID."""
        migration.migration_id = 1


def test_destination_uri_maps_relative_tree_paths():
    """Child URIs retain their path relative to the copied container root."""
    assert (
        _destination_uri(
            "/source/container/dir/file",
            "/source/container/",
            "/destination/container",
        )
        == "/destination/container/dir/file"
    )


def test_destination_uri_rejects_paths_outside_the_root():
    """The worker must not map an unrelated source path into the destination tree."""
    with pytest.raises(ValueError, match="outside source root"):
        _destination_uri("/source/other/file", "/source/container", "/destination/container")


def test_storage_remote_path_includes_storage_root():
    """Copies and failure cleanup address paths beneath the storage root."""
    assert _storage_remote_path("/archive/root", "/destination/file") == (
        "/archive/root/destination/file"
    )


@pytest.mark.parametrize("root", ["/archive/root", "archive/root", "/", "."])
@pytest.mark.parametrize("path", ["../outside", "a/../../outside", "/../../outside"])
def test_storage_remote_path_rejects_traversal(root, path):
    """Traversal cannot escape the configured storage root."""
    with pytest.raises(ValueError, match="outside storage root"):
        _storage_remote_path(root, path)


@pytest.mark.parametrize("root", ["/archive/root", "archive/root", "/", "."])
def test_storage_remote_path_accepts_in_root_normalization(root):
    """A parent component may normalize within the storage root."""
    assert _storage_remote_path(root, "/directory/../file") == _storage_remote_path(root, "file")


@pytest.mark.parametrize(
    "case",
    ["valid", "extra_file", "extra_directory", "missing", "wrong_type", "unsafe"],
)
def test_staging_tree_matches_snapshot(case):
    """Container publication requires registered paths but permits unregistered contents."""
    root_uid, child_uid = uuid.uuid4(), uuid.uuid4()
    items = {
        root_uid: DataItem(UID=root_uid, uri="/source", item_type="container"),
        child_uid: DataItem(UID=child_uid, uri="/source/file", item_type="file"),
    }
    entries = {
        "valid": [{"Name": "file", "IsDir": False}],
        "extra_file": [
            {"Name": "file", "IsDir": False},
            {"Name": "unregistered", "IsDir": False},
        ],
        "extra_directory": [
            {"Name": "file", "IsDir": False},
            {"Name": "unregistered", "IsDir": True},
        ],
        "missing": [],
        "wrong_type": [{"Name": "file", "IsDir": True}],
        "unsafe": [{"Name": "../other", "IsDir": False}],
    }
    rclone = mock.Mock()
    rclone.rpc.side_effect = lambda method, **_kwargs: (
        {"item": {"IsDir": True}} if method == "operations/stat" else {"list": entries[case]}
    )
    if case in {"valid", "extra_file", "extra_directory"}:
        rclone_worker._verify_staging_tree(
            rclone, {"name": "destination"}, "/", "/stage", items, root_uid
        )
    else:
        with pytest.raises(ValueError):
            rclone_worker._verify_staging_tree(
                rclone, {"name": "destination"}, "/", "/stage", items, root_uid
            )
    assert all(call.args[0] != "operations/hashsum" for call in rclone.rpc.call_args_list)
    if case == "extra_directory":
        assert all(
            call.kwargs.get("remote") != "unregistered"
            for call in rclone.rpc.call_args_list
            if call.args[0] == "operations/list"
        )


def test_staging_tree_ignores_unregistered_measurement_set_contents():
    """Registered measurement-set containers need not catalog their internal tables."""
    root_uid, ms_uid, file_uid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    items = {
        root_uid: DataItem(UID=root_uid, uri="/source", item_type="container"),
        ms_uid: DataItem(UID=ms_uid, uri="/source/scan.ms", item_type="container"),
        file_uid: DataItem(UID=file_uid, uri="/source/registered.txt", item_type="file"),
    }

    def rpc(method, **kwargs):
        if method == "config/create":
            return {}
        if method == "operations/stat":
            return {"item": {"IsDir": True}}
        if kwargs["remote"] == "":
            return {
                "list": [
                    {"Name": "scan.ms", "IsDir": True},
                    {"Name": "registered.txt", "IsDir": False},
                    {"Name": "unregistered.txt", "IsDir": False},
                ]
            }
        if kwargs["remote"] == "scan.ms":
            return {
                "list": [
                    {"Name": "ANTENNA", "IsDir": True},
                    {"Name": "table.dat", "IsDir": False},
                ]
            }
        raise AssertionError(
            f"Verifier descended into unregistered directory {kwargs['remote']!r}"
        )

    rclone = mock.Mock()
    rclone.rpc.side_effect = rpc
    rclone_worker._verify_staging_tree(
        rclone, {"name": "destination"}, "/", "/stage", items, root_uid
    )


@pytest.mark.asyncio
async def test_terminal_failure_resolves_only_the_reserved_destination():
    """A permanent failure marks its unused reservation as deleted."""
    destination_id, uid = uuid.uuid4(), uuid.uuid4()
    reservation = DataItem(
        UID=uid, storage_id=destination_id, item_state=ItemState.INITIALISED, deleted=False
    )
    migration = SimpleNamespace(destination_uid=uid, destination_storage_id=destination_id)
    migration.uid = uuid.uuid4()

    class Session:  # pylint: disable=too-few-public-methods
        """Return the matching reservation."""

        async def scalar(self, _statement):
            """Load the reserved data item."""
            return reservation

    await rclone_worker._resolve_failed_reservation(Session(), migration)
    assert reservation.item_state == ItemState.IRRECONCILABLE
    assert reservation.deleted is False
    assert reservation.UID_deletion is None

    reservation = DataItem(
        UID=uid,
        storage_id=destination_id,
        item_state=ItemState.READY,
        deleted=False,
        UID_deletion=None,
    )
    with pytest.raises(ValueError, match="not its unused reservation"):
        await rclone_worker._resolve_failed_reservation(Session(), migration)
    assert reservation.deleted is False
    assert reservation.item_state == ItemState.READY
    assert reservation.UID_deletion is None


def test_stage_path_is_stable_and_separate_from_destination():
    """Retries use the same path without targeting the final destination."""
    destination_uid = uuid.uuid4()

    first = _migration_stage_path("/destination/file", destination_uid)
    second = _migration_stage_path("/destination/file", destination_uid)

    assert first == second
    assert first != "/destination/file"
    assert first.endswith(destination_uid.hex)


@pytest.mark.parametrize(
    ("source", "destination", "expected"),
    [
        ({"type": "alias"}, {"type": "s3"}, True),
        ({"type": "sftp"}, {"type": "alias"}, True),
        ({"type": "s3"}, {"type": "sftp"}, True),
        ({"type": "alias"}, {"type": "alias"}, False),
    ],
)
def test_remote_retry_supports_s3_and_sftp(source, destination, expected):
    """Retry eligibility includes S3 or SFTP on either side of the transfer."""
    assert _remote_retry_enabled(source, destination) is expected


def test_s3_container_copy_config_enables_directory_markers():
    """Container copies preserve empty directories without mutating stored config."""
    config = {"name": "destination", "type": "s3", "parameters": {"provider": "Other"}}

    copy_config = rclone_worker._copy_backend_config(config, preserve_empty_dirs=True)

    assert copy_config["parameters"] == {
        "provider": "Other",
        "no_check_bucket": True,
        "directory_markers": True,
    }
    assert config["parameters"] == {"provider": "Other"}


@pytest.mark.parametrize("backend", ["s3", "sftp", "alias"])
@pytest.mark.parametrize("item_type", ["file", "container"])
def test_publication_moves_staged_data_when_destination_absent(backend, item_type):
    """Publication submits the appropriate asynchronous move for files and containers."""
    destination_config = {"name": "destination", "type": backend, "parameters": {}}
    rclone = mock.Mock()
    rclone.rpc.side_effect = lambda method, **kwargs: (
        {"item": {"Name": "stage"} if kwargs["remote"].endswith("staging") else None}
        if method == "operations/stat"
        else {"jobid": 42}
    )
    job_id, _ = _publish_staged(
        rclone,
        destination_config,
        "/",
        "/destination/file",
        "/destination/file.staging",
        item_type,
        "publication-execution",
    )
    assert job_id == 42
    methods = [call.args[0] for call in rclone.rpc.call_args_list]
    assert methods.count("sync/move" if item_type == "container" else "operations/movefile") == 1
    stat_remotes = [
        call.kwargs["remote"]
        for call in rclone.rpc.call_args_list
        if call.args[0] == "operations/stat"
    ]
    assert stat_remotes == ["destination/file.staging", "destination/file"]
    assert "operations/hashsum" not in methods
    move_call = next(
        call
        for call in rclone.rpc.call_args_list
        if call.args[0] == ("sync/move" if item_type == "container" else "operations/movefile")
    )
    if item_type == "container":
        assert move_call.kwargs["_config"] == {"NoCheckDest": True}
        assert move_call.kwargs["createEmptySrcDirs"] is True
        assert move_call.kwargs["deleteEmptySrcDirs"] is True
    assert move_call.kwargs["_async"] is True
    assert move_call.kwargs["_group"] == "publication-execution"


@pytest.mark.parametrize(
    "case",
    ["existing", "missing_stage", "invalid_destination"],
)
def test_publication_refuses_unsafe_preconditions(case):
    """Existing destinations and missing stages are not moved."""
    rclone = mock.Mock()
    rclone.rpc.side_effect = lambda method, **kwargs: (
        {}
        if method == "operations/stat"
        and not kwargs["remote"].endswith("staging")
        and case == "invalid_destination"
        else (
            {
                "item": (
                    None
                    if kwargs["remote"].endswith("staging") and case == "missing_stage"
                    else (
                        {"Name": "existing"}
                        if kwargs["remote"].endswith("staging") or case == "existing"
                        else None
                    )
                )
            }
            if method == "operations/stat"
            else {}
        )
    )
    with pytest.raises(ValueError):
        _publish_staged(
            rclone,
            {"name": "destination", "type": "s3"},
            "/",
            "/destination/file",
            "/destination/file.staging",
            "file",
            "publication-execution",
        )
    assert not any(call.args[0] == "operations/movefile" for call in rclone.rpc.call_args_list)


# pylint: disable=protected-access
def test_real_rclone_stages_and_publishes_file(tmp_path):
    """Exercise staging and best-effort publication against librclone when available."""
    library_path = os.getenv("DLM_RCLONE_LIBRARY_PATH", "/usr/local/lib/librclone.so")
    if not os.path.isfile(library_path):
        pytest.skip("librclone is not installed")
    source_root = tmp_path / "source"
    destination_root = tmp_path / "destination"
    source_root.mkdir()
    destination_root.mkdir()
    source_file = source_root / "data.bin"
    source_file.write_bytes(b"staged-data-" * 64)
    source_config = {
        "name": "migration-test-source",
        "type": "alias",
        "parameters": {"remote": str(source_root)},
    }
    destination_config = {
        "name": "migration-test-destination",
        "type": "alias",
        "parameters": {"remote": str(destination_root)},
    }
    rclone = embedded_rclone.Rclone(library_path)
    original_config_path = None
    try:
        original_config_path = rclone.rpc("config/paths")["config"]
        rclone.rpc("config/setpath", path=str(tmp_path / "rclone.conf"))
        rclone.rpc("config/create", **source_config)
        rclone.rpc("config/create", **destination_config)
        execution_id = str(uuid.uuid4())
        job_id, _ = _execute_rclone_copy(
            rclone,
            source_config,
            destination_config,
            f"{source_config['name']}:/",
            "/data.bin",
            "/",
            f"{destination_config['name']}:/",
            "/.data.bin.staging",
            "/",
            "file",
            execution_id,
        )
        deadline = time.monotonic() + 30
        while True:
            status, _ = _poll_rclone_job(rclone, job_id, execution_id)
            if status["finished"]:
                assert status["success"] is True
                break
            if time.monotonic() >= deadline:
                pytest.fail("Rclone staging copy did not finish")
            time.sleep(0.05)

        publication_execution_id = str(uuid.uuid4())
        publication_job_id, _ = _publish_staged(
            rclone,
            destination_config,
            "/",
            "/data.bin",
            "/.data.bin.staging",
            "file",
            publication_execution_id,
        )
        deadline = time.monotonic() + 30
        while True:
            status, _ = _poll_rclone_job(rclone, publication_job_id, publication_execution_id)
            if status["finished"]:
                assert status["success"] is True
                break
            if time.monotonic() >= deadline:
                pytest.fail("Rclone publication did not finish")
            time.sleep(0.05)
        assert (destination_root / "data.bin").read_bytes() == source_file.read_bytes()
        assert not (destination_root / ".data.bin.staging").exists()
    finally:
        try:
            if original_config_path is not None:
                rclone.rpc("config/setpath", path=original_config_path)
        finally:
            rclone.close()


def test_real_rclone_container_retry_preserves_unregistered_files(
    tmp_path,
):  # pylint: disable=too-many-locals,too-many-statements
    """Container retries copy unregistered source files through publication."""
    library_path = os.getenv("DLM_RCLONE_LIBRARY_PATH", "/usr/local/lib/librclone.so")
    if not os.path.isfile(library_path):
        pytest.skip("librclone is not installed")
    source_root = tmp_path / "source"
    destination_root = tmp_path / "destination"
    (source_root / "container").mkdir(parents=True)
    (destination_root / "stage").mkdir(parents=True)
    source = source_root / "container" / "data"
    staged = destination_root / "stage" / "data"
    unregistered = source_root / "container" / "unregistered.txt"
    source.write_text("new content", encoding="utf-8")
    unregistered.write_text("unregistered content", encoding="utf-8")
    (source_root / "container" / "nested").mkdir()
    (source_root / "container" / "empty").mkdir()
    (source_root / "container" / "nested" / "deep").write_text("deep", encoding="utf-8")
    staged.write_text("old content", encoding="utf-8")
    os.utime(staged, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
    name = uuid.uuid4().hex
    source_config = {
        "name": f"source-{name}",
        "type": "alias",
        "parameters": {"remote": str(source_root)},
    }
    destination_config = {
        "name": f"destination-{name}",
        "type": "alias",
        "parameters": {"remote": str(destination_root)},
    }
    rclone = embedded_rclone.Rclone(library_path)
    original_config_path = None
    try:
        original_config_path = rclone.rpc("config/paths")["config"]
        rclone.rpc("config/setpath", path=str(tmp_path / "rclone.conf"))
        rclone.rpc("config/create", **source_config)
        rclone.rpc("config/create", **destination_config)
        rclone.rpc(
            "sync/copy",
            srcFs=f"{source_config['name']}:/container",
            dstFs=f"{destination_config['name']}:/stage",
        )
        assert staged.read_text(encoding="utf-8") == "old content"
        staged = destination_root / "stage-retry" / "data"
        execution_id = str(uuid.uuid4())
        job_id, _ = _execute_rclone_copy(
            rclone,
            source_config,
            destination_config,
            f"{source_config['name']}:/",
            "/container",
            "/",
            f"{destination_config['name']}:/",
            "/stage-retry",
            "/",
            "container",
            execution_id,
        )
        deadline = time.monotonic() + 30
        while True:
            status, _ = _poll_rclone_job(rclone, job_id, execution_id)
            if status["finished"]:
                assert status["success"] is True
                break
            if time.monotonic() >= deadline:
                pytest.fail("Rclone container retry did not finish")
            time.sleep(0.05)
        assert staged.read_text(encoding="utf-8") == "new content"
        assert (destination_root / "stage-retry" / "unregistered.txt").read_text(
            encoding="utf-8"
        ) == "unregistered content"
        root_uid, child_uid, nested_uid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        empty_uid = uuid.uuid4()
        items = {
            root_uid: DataItem(UID=root_uid, uri="/container", item_type="container"),
            child_uid: DataItem(UID=child_uid, uri="/container/data", item_type="file"),
            nested_uid: DataItem(UID=nested_uid, uri="/container/nested/deep", item_type="file"),
            empty_uid: DataItem(UID=empty_uid, uri="/container/empty", item_type="container"),
        }
        rclone_worker._verify_staging_tree(
            rclone, destination_config, "/", "/stage-retry", items, root_uid
        )
        publication_execution_id = str(uuid.uuid4())
        publication_job_id, _ = _publish_staged(
            rclone,
            destination_config,
            "/",
            "/published",
            "/stage-retry",
            "container",
            publication_execution_id,
        )
        deadline = time.monotonic() + 30
        while True:
            status, _ = _poll_rclone_job(rclone, publication_job_id, publication_execution_id)
            if status["finished"]:
                assert status["success"] is True
                break
            if time.monotonic() >= deadline:
                pytest.fail("Rclone container publication did not finish")
            time.sleep(0.05)
        assert (destination_root / "published" / "empty").is_dir()
        assert (destination_root / "published" / "unregistered.txt").read_text(
            encoding="utf-8"
        ) == "unregistered content"
        assert not (destination_root / "stage-retry").exists()
        assert (destination_root / "stage" / "data").read_text(encoding="utf-8") == "old content"
    finally:
        try:
            if original_config_path is not None:
                rclone.rpc("config/setpath", path=original_config_path)
        finally:
            rclone.close()


def test_real_rclone_accepts_s3_backend_copy_option(tmp_path):
    """Rclone stores the bucket option as S3 backend configuration."""
    library_path = os.getenv("DLM_RCLONE_LIBRARY_PATH", "/usr/local/lib/librclone.so")
    if not os.path.isfile(library_path):
        pytest.skip("librclone is not installed")
    config = {
        "name": f"s3-{uuid.uuid4().hex}",
        "type": "s3",
        "parameters": {"provider": "Other"},
    }
    rclone = embedded_rclone.Rclone(library_path)
    original_config_path = None
    try:
        original_config_path = rclone.rpc("config/paths")["config"]
        rclone.rpc("config/setpath", path=str(tmp_path / "rclone.conf"))
        rclone.rpc("config/create", **rclone_worker._copy_backend_config(config))
        registered = rclone.rpc("config/get", name=config["name"])
        assert registered["no_check_bucket"] == "true"
    finally:
        try:
            if original_config_path is not None:
                rclone.rpc("config/setpath", path=original_config_path)
        finally:
            rclone.close()


def test_item_copy_values_rewrites_tree_links():
    """Copied items point at destination UIDs and storage, not source records."""
    source_parent_uid = uuid.uuid4()
    source_uid = uuid.uuid4()
    destination_parent_uid = uuid.uuid4()
    destination_uid = uuid.uuid4()
    destination_storage_id = uuid.uuid4()
    source_item = DataItem(
        UID=source_uid,
        parents=source_parent_uid,
        children=uuid.uuid4(),
        item_state=ItemState.READY,
        item_checksum="existing-checksum",
        checksum_method="md5",
    )

    values = _item_copy_values(
        source_item,
        destination_uid,
        destination_storage_id,
        PhaseType.SOLID,
        "/destination/item",
        {
            source_parent_uid: destination_parent_uid,
            source_uid: destination_uid,
        },
    )

    assert values["UID"] == destination_uid
    assert values["UID_deletion"] is None
    assert values["storage_id"] == destination_storage_id
    assert values["item_state"] == ItemState.READY
    assert values["parents"] == destination_parent_uid
    assert values["children"] is None
    assert values["uri"] == "/destination/item"
    assert values["item_checksum"] == "existing-checksum"
    assert values["checksum_method"] == "md5"


def test_copy_request_builds_file_rpc():
    """Files use copyfile RPC."""
    method, parameters = _copy_request(
        "source:/",
        "/source/file",
        "/",
        "destination:/",
        "/destination/file",
        "/",
        "file",
    )

    assert method == "operations/copyfile"
    assert parameters == {
        "srcFs": "source://",
        "srcRemote": "/source/file",
        "dstFs": "destination:/",
        "dstRemote": "/destination/file",
    }


def test_copy_request_builds_container_rpc():
    """Container copies preserve their source and destination roots."""
    method, parameters = _copy_request(
        "source:/",
        "/source/container",
        "/",
        "destination:/",
        "/destination/container",
        "/",
        "container",
    )

    assert method == "sync/copy"
    assert parameters == {
        "srcFs": "source:////source/container",
        "dstFs": "destination://destination/container",
        "_config": {"NoCheckDest": True},
        "createEmptySrcDirs": True,
    }


def test_execute_rclone_copy_creates_remotes_and_submits_embedded_async_job():
    """Embedded RPC registers both backends and returns an asynchronous job ID."""

    class FakeRclone:  # pylint: disable=too-few-public-methods
        """Record embedded RPC calls and return test transfer statistics."""

        def __init__(self):
            self.calls = []

        def rpc(self, method, **parameters):
            """Record the call and return a job ID for file copies."""
            self.calls.append((method, parameters))
            if method == "operations/copyfile":
                return {"jobid": 42}
            if method == "operations/stat":
                return {"item": None}
            return {}

    rclone = FakeRclone()
    source_config = {"name": "source", "type": "alias", "parameters": {"remote": "/"}}
    destination_config = {
        "name": "destination",
        "type": "alias",
        "parameters": {"remote": "/"},
    }
    execution_id = str(uuid.uuid4())

    job_id, command = _execute_rclone_copy(
        rclone,
        source_config,
        destination_config,
        "source:/",
        "/source/file",
        "/",
        "destination:/",
        "/destination/file",
        "/",
        "file",
        execution_id,
    )

    assert [call[0] for call in rclone.calls] == [
        "config/create",
        "config/create",
        "operations/stat",
        "operations/copyfile",
    ]
    assert rclone.calls[0][1] == source_config
    assert rclone.calls[1][1] == destination_config
    assert rclone.calls[3][1]["_group"] == execution_id
    assert rclone.calls[3][1]["_async"] is True
    assert job_id == 42
    assert command.startswith("operations/copyfile")


@pytest.mark.parametrize("item_type", ["file", "container"])
def test_execute_copy_configures_s3_on_both_endpoints_without_mutating_config(item_type):
    """S3 bucket options belong to backend parameters, not top-level RPC arguments."""
    rclone = mock.Mock()
    rclone.rpc.side_effect = lambda method, **_params: (
        {"jobid": 42}
        if method in {"operations/copyfile", "sync/copy"}
        else {"item": None} if method == "operations/stat" else {}
    )
    source = {"name": "source", "type": "s3", "parameters": {"no_check_bucket": False}}
    destination = {"name": "destination", "type": "s3", "parameters": {"provider": "Other"}}

    _, command = _execute_rclone_copy(
        rclone,
        source,
        destination,
        "source:/",
        "/src",
        "/",
        "destination:/",
        "/dst",
        "/",
        item_type,
        "execution",
    )

    calls = rclone.rpc.call_args_list
    assert calls[0].kwargs["parameters"] == {"no_check_bucket": True}
    expected_destination_parameters = {"provider": "Other", "no_check_bucket": True}
    if item_type == "container":
        expected_destination_parameters["directory_markers"] = True
    assert calls[1].kwargs["parameters"] == expected_destination_parameters
    assert source["parameters"] == {"no_check_bucket": False}
    assert destination["parameters"] == {"provider": "Other"}
    assert "s3-no-check-bucket" not in calls[2].kwargs
    assert "provider" not in command


@pytest.mark.asyncio
async def test_destination_tree_preserves_existing_file_checksums(monkeypatch):
    """Both root and child metadata retain their pre-existing checksums."""
    root_uid, child_uid = uuid.uuid4(), uuid.uuid4()
    root = DataItem(
        UID=root_uid,
        uri="/source",
        item_type="container",
        item_checksum="root",
        checksum_method="md5",
    )
    child = DataItem(
        UID=child_uid,
        uri="/source/file",
        item_type="file",
        item_checksum="child",
        checksum_method="sha256",
    )
    migration = SimpleNamespace(destination_uid=uuid.uuid4(), destination_path="/destination")
    storage = SimpleNamespace(storage_id=uuid.uuid4(), storage_phase=PhaseType.SOLID)
    added = []

    class Session:
        """Capture created data items and relationships."""

        async def scalar(self, _statement):
            """Return no existing destination."""
            return None

        def add(self, item):
            """Capture a created item."""
            added.append(item)

        async def flush(self):
            """Accept pending items."""

        async def execute(self, _statement):
            """Accept the relationship insert."""

    async def load_tree(_session, _uid):
        return {root_uid: root, child_uid: child}, [(root_uid, child_uid)]

    monkeypatch.setattr(rclone_worker, "_validated_source_snapshot", load_tree)
    await rclone_worker._create_destination_tree(Session(), migration, root, storage)

    assert {(item.uri, item.item_checksum, item.checksum_method) for item in added} == {
        ("/destination", "root", "md5"),
        ("/destination/file", "child", "sha256"),
    }


@pytest.mark.asyncio
async def test_destination_edges_are_inserted_in_bounded_batches():
    """Large snapshots stay below PostgreSQL's bind-parameter limit."""
    source_uids = [uuid.uuid4() for _ in range(40_001)]
    uid_mapping = {source_uid: uuid.uuid4() for source_uid in source_uids}
    edges = list(zip(source_uids[:-1], source_uids[1:]))
    statements = []

    class Session:  # pylint: disable=too-few-public-methods
        """Capture each bounded relationship insert."""

        async def execute(self, statement):
            """Record the generated statement."""
            statements.append(statement)

    await rclone_worker._insert_destination_edges(Session(), uid_mapping, edges)

    assert len(statements) == 4
    parameter_counts = [
        len(statement.compile(dialect=postgresql.dialect()).params) for statement in statements
    ]
    assert parameter_counts == [20_000, 20_000, 20_000, 20_000]
    assert all(
        "ON CONFLICT ON CONSTRAINT uq_data_item_children_parent_child DO NOTHING"
        in str(statement.compile(dialect=postgresql.dialect()))
        for statement in statements
    )


@pytest.mark.parametrize(
    ("status", "expected_calls", "expected_stats"),
    [
        ({"finished": False}, ["job/status"], None),
        (
            {"finished": True, "success": True},
            ["job/status", "core/stats"],
            {"bytes": 15},
        ),
    ],
)
def test_poll_rclone_job_reads_status_and_grouped_stats(status, expected_calls, expected_stats):
    """Polls an embedded job and only loads stats after it finishes."""

    class FakeRclone:  # pylint: disable=too-few-public-methods
        """Return a configured status and grouped stats."""

        def __init__(self):
            self.calls = []

        def rpc(self, method, **parameters):
            """Record the call and return the configured status or stats."""
            self.calls.append((method, parameters))
            return status if method == "job/status" else {"bytes": 15}

    execution_id = str(uuid.uuid4())
    rclone = FakeRclone()

    result_status, stats = _poll_rclone_job(rclone, 42, execution_id)

    assert result_status == status
    assert stats == expected_stats
    assert [call[0] for call in rclone.calls] == expected_calls
    if expected_stats is not None:
        assert rclone.calls[1][1] == {"group": execution_id}


@pytest.mark.parametrize("success", [True, False])
def test_poll_rclone_job_handles_unavailable_stats(success):
    """Keep a successful status, but do not classify a failure without stats."""
    status = {"finished": True, "success": success}

    class FakeRclone:  # pylint: disable=too-few-public-methods
        """Return a finished job whose stats are unavailable."""

        def rpc(self, method, **_parameters):
            """Return status or raise for statistics."""
            if method == "job/status":
                return status
            raise embedded_rclone.RcloneException({"error": "stats unavailable"}, 503)

    if success:
        assert _poll_rclone_job(FakeRclone(), 42, "execution") == (status, None)
    else:
        with pytest.raises(embedded_rclone.RcloneException, match="stats unavailable"):
            _poll_rclone_job(FakeRclone(), 42, "execution")


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_dispatch_with_unavailable_stats_preserves_job_outcome(success):
    """Successful jobs advance to publication; failed jobs remain pending."""
    migration = SimpleNamespace(
        job_id=42,
        execution_id=uuid.uuid4(),
        job_status={"finished": False, "_dlm_worker": {"retry_enabled": True}},
        job_stats=None,
    )

    class FakeRclone:  # pylint: disable=too-few-public-methods
        """Return a completed status but fail the grouped statistics call."""

        def rpc(self, method, **_parameters):
            """Return status or raise for statistics."""
            if method == "job/status":
                return {"finished": True, "success": success}
            raise embedded_rclone.RcloneException({"error": "stats unavailable"}, 503)

    processed = await rclone_worker._dispatch_active_job(
        None, migration, FakeRclone(), "worker-1", 1
    )

    assert processed is success
    assert migration.job_stats is None
    if success:
        assert migration.job_status["finished"] is True
        assert migration.job_status["success"] is True
        assert migration.job_status["_dlm_worker"]["publication_pending"] is True
    else:
        assert migration.job_status == {
            "finished": False,
            "_dlm_worker": {"retry_enabled": True},
        }


@pytest.mark.asyncio
async def test_copy_rejects_item_with_active_migration_under_for_update_lock():
    # pylint: disable=protected-access
    """A second copy cannot queue while another migration is incomplete."""
    source_item = DataItem(
        UID=uuid.uuid4(),
        storage_id=uuid.uuid4(),
        item_state=ItemState.READY,
    )
    session = _MigrationSession(source_item, active_migration_id=1)

    with pytest.raises(UnmetPreconditionForOperation, match="active migration"):
        await dlm_migration_requests._copy_data_item(
            session,
            uid=str(source_item.UID),
            destination_id=str(uuid.uuid4()),
        )

    assert session.statements[0]._for_update_arg is not None


@pytest.mark.asyncio
async def test_copy_api_redacts_unexpected_error_but_logs_diagnostic(monkeypatch, caplog):
    """Unexpected copy failures retain server diagnostics without exposing details to callers."""

    class SessionContext:
        """Provide the session context used by the API route."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    async def fail_copy(**_kwargs):
        raise RuntimeError("SQL parameters contain private-item-value")

    monkeypatch.setattr(dlm_migration_requests, "_open_migration_session", SessionContext)
    monkeypatch.setattr(dlm_migration_requests, "_copy_data_item", fail_copy)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(HTTPException) as exc_info:
            await dlm_migration_requests.copy_data_item(
                uid=str(uuid.uuid4()), destination_id=str(uuid.uuid4())
            )

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == {
        "exec": "InternalServerError",
        "message": "An unexpected error occurred while copying the data item",
    }
    assert "private-item-value" not in repr(exc_info.value.detail)
    assert "private-item-value" in caplog.text


@pytest.mark.asyncio
async def test_copy_does_not_change_source_item_state():
    # pylint: disable=protected-access
    """Queued copies leave the source state unchanged."""
    source_storage_id = uuid.uuid4()
    destination_storage_id = uuid.uuid4()
    source_item = DataItem(
        UID=uuid.uuid4(),
        storage_id=source_storage_id,
        uri="/source/file",
        item_type="file",
        item_state=ItemState.READY,
    )
    storage_rows = (
        SimpleNamespace(storage_id=source_storage_id, root_directory="/"),
        SimpleNamespace(config_id=1),
        SimpleNamespace(
            storage_id=destination_storage_id, storage_phase=PhaseType.SOLID, root_directory="/"
        ),
        SimpleNamespace(config_id=2),
    )
    session = _MigrationSession(source_item, storage_rows=storage_rows)

    await dlm_migration_requests._copy_data_item(
        session,
        uid=str(source_item.UID),
        destination_id=str(destination_storage_id),
        path="/destination//folder/../file",
    )

    assert source_item.item_state == ItemState.READY
    migration = next(value for value in session.added if isinstance(value, Migration))
    destination_item = next(value for value in session.added if isinstance(value, DataItem))
    assert migration.destination_path == "/destination/file"
    assert destination_item.uri == "/destination/file"


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", [None, "", "   "])
@pytest.mark.parametrize("path", ["", "/destination"])
async def test_copy_rejects_missing_source_uri_even_with_destination_override(uri, path):
    """A destination override cannot substitute for an absent source URI."""
    source = DataItem(
        UID=uuid.uuid4(), storage_id=uuid.uuid4(), uri=uri, item_state=ItemState.READY
    )
    session = _MigrationSession(source)
    with pytest.raises(UnmetPreconditionForOperation, match="no URI"):
        await dlm_migration_requests._copy_data_item(
            session, uid=str(source.UID), destination_id=str(uuid.uuid4()), path=path
        )
    assert not session.added


@pytest.mark.asyncio
async def test_copy_rejects_escaping_destination_without_reservations():
    """Containment is checked even when no migration has reserved a path."""
    source = DataItem(
        UID=uuid.uuid4(), storage_id=uuid.uuid4(), uri="/file", item_state=ItemState.READY
    )
    destination_id = uuid.uuid4()
    session = _MigrationSession(
        source,
        storage_rows=(
            SimpleNamespace(storage_id=source.storage_id),
            SimpleNamespace(config_id=1),
            SimpleNamespace(storage_id=destination_id, root_directory="/root"),
            SimpleNamespace(config_id=2),
        ),
    )
    with pytest.raises(UnmetPreconditionForOperation, match="outside storage root"):
        await dlm_migration_requests._copy_data_item(
            session, uid=str(source.UID), destination_id=str(destination_id), path="../outside"
        )
    assert not session.added


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["uid", "oid", "item_name"])
async def test_copy_filters_source_by_identifier_and_ready_state(selector):
    """Source selection requires the requested identifier, READY state and not-deleted flag."""
    identifier = "source-item" if selector == "item_name" else str(uuid.uuid4())
    session = _MigrationSession(None)
    with pytest.raises(UnmetPreconditionForOperation, match="No READY data item"):
        await dlm_migration_requests._copy_data_item(
            session, destination_id=str(uuid.uuid4()), **{selector: identifier}
        )

    query = session.statements[0].compile(dialect=postgresql.dialect())
    sql = str(query)
    assert f"dlm.data_item.{selector} = %({selector}_1)" in sql
    assert "dlm.data_item.deleted IS false" in sql
    assert "dlm.data_item.item_state = %(item_state_1)" in sql
    assert query.params["item_state_1"] == ItemState.READY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_selector", "destination_id", "parameter"),
    [
        ({"uid": "not-a-uuid"}, str(uuid.uuid4()), "uid"),
        ({"oid": "not-a-uuid"}, str(uuid.uuid4()), "oid"),
        ({"item_name": "source-item"}, "not-a-uuid", "destination_id"),
    ],
)
async def test_copy_rejects_malformed_uuid_parameters(source_selector, destination_id, parameter):
    """Malformed selected UUIDs are reported as request validation errors."""
    source = DataItem(
        UID=uuid.uuid4(),
        storage_id=uuid.uuid4(),
        uri="/source/file",
        item_type="file",
        item_state=ItemState.READY,
    )
    session = _MigrationSession(source)

    with pytest.raises(InvalidQueryParameters, match=f"Invalid {parameter}"):
        await dlm_migration_requests._copy_data_item(
            session,
            destination_id=destination_id,
            **source_selector,
        )

    assert not session.added


@pytest.mark.parametrize(
    ("left", "right", "overlap"),
    [
        ("/dir/file", "dir/file", True),
        ("/dir", "/dir/file", True),
        ("/dir/file", "/dir", True),
        ("/dir", "/directory/file", False),
        ("/", "/other", True),
    ],
)
def test_destination_path_overlap(left, right, overlap):
    """Reservations compare normalized path components, not string prefixes."""
    assert dlm_migration_requests._destination_paths_overlap(left, right, "/storage") is overlap


@pytest.mark.asyncio
async def test_recovery_preserves_uncertain_jobs_and_reserved_destination(monkeypatch):
    """Restart does not delete the destination or automatically resubmit an uncertain job."""
    source_uid = uuid.uuid4()
    source_storage_id = uuid.uuid4()
    destination_storage_id = uuid.uuid4()
    stale_execution_id = uuid.uuid4()
    migration = SimpleNamespace(
        migration_id=1,
        complete=False,
        host_id="worker-1",
        job_id=27,
        execution_id=stale_execution_id,
        command="old command",
        job_status={"finished": False},
        job_stats={"bytes": 10},
        uid=source_uid,
        destination_uid=uuid.uuid4(),
        destination_path="/destination/file",
        source_storage_id=source_storage_id,
        destination_storage_id=destination_storage_id,
    )

    class Session:
        """Return configured rows for recovery and migration dispatch."""

        def __init__(self):
            self.scalar_calls = 0
            self.statement = None

        async def __aenter__(self):
            """Enter the fake session context."""
            return self

        async def __aexit__(self, *_exc_info):
            """Leave the fake session context."""
            return False

        def begin(self):
            """Start a fake transaction."""
            return _Transaction()

        async def scalars(self, statement):
            """Return the configured migrations and capture the query."""
            self.statement = statement
            return SimpleNamespace(all=lambda: [migration])

        async def scalar(self, _statement):
            """Return the migration first, then its source item."""
            self.scalar_calls += 1
            return migration if self.scalar_calls == 1 else source_item

        async def execute(self, _statement):
            """Return source/destination storage and Rclone configurations."""
            return SimpleNamespace(
                first=lambda: (
                    SimpleNamespace(root_directory="/"),
                    SimpleNamespace(
                        config={
                            "name": "source",
                            "type": "alias",
                            "parameters": {"remote": "/"},
                        }
                    ),
                    SimpleNamespace(
                        root_directory="/",
                        storage_id=destination_storage_id,
                        storage_phase=PhaseType.SOLID,
                    ),
                    SimpleNamespace(
                        config={
                            "name": "destination",
                            "type": "alias",
                            "parameters": {"remote": "/"},
                        }
                    ),
                )
            )

    class FakeRclone:  # pylint: disable=too-few-public-methods
        """Return an Rclone job ID and capture the asynchronous copy request."""

        def __init__(self):
            self.calls = []

        def rpc(self, method, **parameters):
            """Capture the copy request and provide a job ID."""
            self.calls.append((method, parameters))
            return {"jobid": 1} if method == "operations/copyfile" else {}

    source_item = DataItem(
        UID=source_uid,
        storage_id=source_storage_id,
        uri="/source/file",
        item_type="file",
    )
    recovery_session = Session()
    cleaned = []

    async def cleanup(_session, migration_to_clean, _rclone):
        cleaned.append(migration_to_clean)

    monkeypatch.setattr(rclone_worker, "_cleanup_partial_destination", cleanup)

    assert await _recover_owned_migrations(lambda: recovery_session, object(), "worker-1") == 1

    assert not cleaned
    assert "migration.host_id = :host_id_1" in str(recovery_session.statement)
    assert migration.job_id == 27
    assert migration.execution_id != stale_execution_id
    assert migration.job_status["previous_execution_id"] == str(stale_execution_id)
    assert migration.host_id == "worker-1"
    assert migration.command == "old command"
    assert migration.job_status["reconciliation_required"] is True
    assert migration.job_stats == {"bytes": 10}

    dispatch_session = Session()
    rclone = FakeRclone()
    destination_uid = migration.destination_uid
    assert not await _dispatch_migration(
        lambda: dispatch_session, migration.migration_id, rclone, "worker-1"
    )
    assert migration.destination_uid == destination_uid
    assert not rclone.calls


@pytest.mark.asyncio
async def test_recovery_quarantines_opted_in_s3_migration():
    """A replacement worker cannot assume that the old worker has stopped."""
    worker_state = {
        "staging_path": "/destination/file.stage",
        "source_fingerprint": "source-digest",
        "s3_retry_enabled": True,
        "retry_count": 4,
    }
    migration = SimpleNamespace(
        migration_id=1,
        complete=False,
        host_id="worker-1",
        job_id=27,
        execution_id=uuid.uuid4(),
        command="old command",
        job_status={"finished": False, "_dlm_worker": worker_state},
        job_stats={"bytes": 7},
    )
    previous_execution_id = migration.execution_id

    class Session:
        """Provide the transaction and migration lookup used by recovery."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Return a fake database transaction."""
            return _Transaction()

        async def scalars(self, _statement):
            """Return the migration being recovered."""
            return SimpleNamespace(all=lambda: [migration])

    assert await _recover_owned_migrations(Session, object(), "worker-1") == 1
    assert migration.job_id == 27
    assert migration.execution_id != previous_execution_id
    assert migration.job_status["previous_execution_id"] == str(previous_execution_id)
    assert migration.host_id == "worker-1"
    assert migration.job_status["finished"] is False
    assert migration.job_status["reconciliation_required"] is True
    assert migration.job_status["_dlm_worker"] == worker_state


@pytest.mark.asyncio
async def test_recovery_quarantines_malformed_worker_state():
    """Malformed worker metadata is quarantined instead of crashing recovery."""
    migration = SimpleNamespace(
        migration_id=1,
        complete=False,
        host_id="worker-1",
        job_id=27,
        execution_id=uuid.uuid4(),
        job_status={"finished": True, "success": True, "_dlm_worker": []},
    )

    class Session:
        """Return the migration with malformed worker metadata."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Start a fake recovery transaction."""
            return _Transaction()

        async def scalars(self, _statement):
            """Return the malformed migration."""
            return SimpleNamespace(all=lambda: [migration])

    assert await _recover_owned_migrations(Session, object(), "worker-1") == 1
    assert migration.job_status["reconciliation_required"] is True


@pytest.mark.asyncio
async def test_recovery_preserves_execution_id_for_committed_publication_receipt():
    """A committed receipt can resume identity verification after a worker restart."""
    execution_id = uuid.uuid4()
    worker_state = {
        "publication_pending": True,
        "staging_path": "/destination/file.stage",
        "publication_receipt": {
            "execution_id": str(execution_id),
            "destination_path": "/destination/file",
            "staging_path": "/destination/file.stage",
            "identity": {"device": 1, "inode": 2, "size": 3, "mtime_ns": 4, "ctime_ns": 5},
        },
    }
    migration = SimpleNamespace(
        migration_id=1,
        complete=False,
        host_id="worker-1",
        job_id=27,
        execution_id=execution_id,
        destination_path="/destination/file",
        job_status={"finished": True, "success": True, "_dlm_worker": worker_state},
    )

    class Session:
        """Return the committed migration for startup recovery."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Provide the recovery transaction."""
            return _Transaction()

        async def scalars(self, _statement):
            """Return the migration being recovered."""
            return SimpleNamespace(all=lambda: [migration])

    assert await _recover_owned_migrations(Session, object(), "worker-1") == 1
    assert migration.execution_id == execution_id
    assert migration.job_status["_dlm_worker"]["publication_recovery_pending"] is True
    assert (
        migration.job_status["_dlm_worker"]["publication_receipt"]
        == worker_state["publication_receipt"]
    )


@pytest.mark.asyncio
async def test_recovery_verifies_started_publication_without_rotating_execution_id():
    """A started publication is verified after restart without polling its old job ID."""
    execution_id = uuid.uuid4()
    destination_uid = uuid.uuid4()
    source_uid = uuid.uuid4()
    staging_path = _migration_stage_path("/destination", destination_uid)
    worker_state = {
        "publication_pending": True,
        "staging_path": staging_path,
        "publication_job_id": 42,
        "publication_execution_id": str(uuid.uuid4()),
        "publication_receipt": {
            "version": 1,
            "execution_id": str(execution_id),
            "destination_uid": str(destination_uid),
            "source_uid": str(source_uid),
            "item_type": "container",
            "destination_path": "/destination",
            "staging_path": staging_path,
            "stage_identity": None,
        },
    }
    migration = SimpleNamespace(
        migration_id=1,
        complete=False,
        host_id="worker-1",
        job_id=27,
        execution_id=execution_id,
        uid=source_uid,
        destination_uid=destination_uid,
        destination_path="/destination",
        job_status={"finished": True, "success": True, "_dlm_worker": worker_state},
    )

    class Session:
        """Return the committed migration for startup recovery."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Start a fake transaction."""
            return _Transaction()

        async def scalars(self, _statement):
            """Return the committed migration."""
            return SimpleNamespace(all=lambda: [migration])

    assert await _recover_owned_migrations(Session, object(), "worker-1") == 1
    assert migration.execution_id == execution_id
    assert migration.job_status["_dlm_worker"]["publication_recovery_pending"] is True


@pytest.mark.asyncio
async def test_recovery_quarantines_receipt_for_a_different_execution():
    """A receipt that does not match the claimed execution remains quarantined."""
    execution_id = uuid.uuid4()
    migration = SimpleNamespace(
        migration_id=1,
        complete=False,
        host_id="worker-1",
        job_id=27,
        execution_id=execution_id,
        job_status={
            "finished": True,
            "success": True,
            "_dlm_worker": {
                "publication_pending": True,
                "staging_path": "/destination/file.stage",
                "publication_receipt": {
                    "execution_id": str(uuid.uuid4()),
                    "destination_path": "/destination/file",
                    "staging_path": "/destination/file.stage",
                    "identity": {"device": 1, "inode": 2, "size": 3},
                },
            },
        },
    )

    class Session:
        """Return the migration with an invalid receipt."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Provide the recovery transaction."""
            return _Transaction()

        async def scalars(self, _statement):
            """Return the migration being recovered."""
            return SimpleNamespace(all=lambda: [migration])

    assert await _recover_owned_migrations(Session, object(), "worker-1") == 1
    assert migration.execution_id != execution_id
    assert migration.job_status["reconciliation_required"] is True
    assert migration.job_status["previous_execution_id"] == str(execution_id)


@pytest.mark.asyncio
async def test_cleanup_keeps_unowned_destination_and_reserved_row():
    """A failure cannot delete pre-existing destination data or the reserved UID."""
    destination_uid = uuid.uuid4()
    migration = SimpleNamespace(
        migration_id=1,
        destination_uid=destination_uid,
        destination_path="/destination/file",
        job_status={
            "_dlm_worker": {
                "staging_path": "/unowned-stage",
                "item_type": "file",
            }
        },
    )
    rclone = mock.Mock()

    await rclone_worker._cleanup_partial_destination(None, migration, rclone)

    assert migration.destination_uid is not None
    assert migration.job_status["staging_cleanup_required"] is True
    assert migration.job_status["staging_cleanup_path"] == "/unowned-stage"
    rclone.rpc.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_retains_owned_staging_container(monkeypatch):
    """Terminal failures retain the stage and final destination for inspection."""
    destination_uid = uuid.uuid4()
    destination_path = "/destination/container"
    staging_path = rclone_worker._migration_stage_path(destination_path, destination_uid)
    storage = SimpleNamespace(root_directory="/archive")
    config = SimpleNamespace(config={"name": "destination", "type": "s3", "parameters": {}})
    migration = SimpleNamespace(
        migration_id=9,
        destination_uid=destination_uid,
        destination_path=destination_path,
        destination_storage_id=uuid.uuid4(),
        job_status={
            "_dlm_worker": {
                "staging_path": staging_path,
                "item_type": "container",
            }
        },
    )
    calls = []

    class Session:  # pylint: disable=too-few-public-methods
        """Return the destination storage row."""

        async def scalar(self, _statement):
            """Return the destination storage."""
            return storage

    class Rclone:  # pylint: disable=too-few-public-methods
        """Record backend operations and report an existing staged tree."""

        def rpc(self, method, **parameters):
            """Record a remote call and report the existing stage."""
            calls.append((method, parameters))
            if method == "operations/stat":
                return {"item": {"IsDir": True}}
            return {}

    async def load_destination_config(*_args):
        return config

    monkeypatch.setattr(rclone_worker, "_load_destination_config", load_destination_config)
    await rclone_worker._cleanup_partial_destination(Session(), migration, Rclone())

    assert not calls
    assert migration.job_status["staging_cleanup_required"] is True
    assert migration.job_status["staging_cleanup_path"] == staging_path


@pytest.mark.asyncio
async def test_legacy_job_fails_with_outbox_without_touching_payload(monkeypatch):
    """An ownerless old-daemon job needs operator intervention, not resubmission."""
    migration = SimpleNamespace(
        migration_id=1,
        job_id=27,
        host_id=None,
        execution_id=None,
        uid=None,
        destination_uid=uuid.uuid4(),
        destination_path="/existing",
        destination_storage_id=uuid.uuid4(),
        job_status=None,
        complete=False,
    )
    events = []
    destination = DataItem(
        UID=migration.destination_uid,
        storage_id=migration.destination_storage_id,
        item_state=ItemState.CONSTRUCTING,
    )

    class Session:
        """Provide the transaction and migration lookup used by legacy handling."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Return a fake database transaction."""
            return _Transaction()

        async def scalar(self, _statement):
            """Return the migration record."""
            return migration if "FROM dlm.migration" in str(_statement) else destination

    async def record_event(**kwargs):
        events.append(kwargs)

    monkeypatch.setattr(rclone_worker, "add_outbox_event", record_event)
    monkeypatch.setattr(rclone_worker, "_migration_to_dict", lambda item: dict(item.job_status))
    destination_uid = migration.destination_uid
    assert await _dispatch_migration(Session, 1, object(), "worker-1")
    assert migration.complete is False
    assert migration.job_status["reconciliation_required"] is True
    assert "Stop the old daemon" in migration.job_status["error"]
    assert migration.destination_uid == destination_uid
    assert len(events) == 1
    assert events[0]["event_type"] == "dlm.migration.update"
    assert not await _dispatch_migration(Session, 1, object(), "worker-1")
    assert len(events) == 1


@pytest.mark.asyncio
async def test_poll_error_leaves_job_in_progress(monkeypatch):
    """A temporary polling error must not imply that the external job stopped."""
    migration = SimpleNamespace(
        migration_id=1,
        job_id=27,
        host_id="worker-1",
        execution_id=uuid.uuid4(),
        job_status={"finished": False},
        complete=False,
    )

    class Session:
        """Provide the transaction and migration lookup used by polling."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Return a fake database transaction."""
            return _Transaction()

        async def scalar(self, _statement):
            """Return the migration record."""
            return migration

    def fail_poll(*_args):
        raise RuntimeError("RPC unavailable")

    monkeypatch.setattr(rclone_worker, "_poll_rclone_job", fail_poll)
    assert not await _dispatch_migration(Session, 1, object(), "worker-1")
    assert migration.complete is False
    assert migration.job_status == {"finished": False}


@pytest.mark.asyncio
async def test_expired_rclone_job_is_reconciled_and_emits_outbox_event(monkeypatch):
    """An unknown job ID does not remain in an endless polling loop."""
    migration = SimpleNamespace(
        migration_id=1,
        job_id=27,
        host_id="worker-1",
        execution_id=uuid.uuid4(),
        job_status={"finished": False},
        destination_uid=None,
        destination_storage_id=None,
        uid=None,
        complete=False,
    )
    events = []

    class Session:
        """Provide the transaction and migration lookup used by dispatch."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Start a fake transaction."""
            return _Transaction()

        async def scalar(self, _statement):
            """Return the selected migration."""
            return migration if "FROM dlm.migration" in str(_statement) else None

    async def record_event(**kwargs):
        events.append(kwargs)

    def unknown_job(*_args):
        raise embedded_rclone.RcloneException({"error": "job not found"}, 404)

    monkeypatch.setattr(rclone_worker, "_poll_rclone_job", unknown_job)
    monkeypatch.setattr(rclone_worker, "add_outbox_event", record_event)
    monkeypatch.setattr(rclone_worker, "_migration_to_dict", lambda item: dict(item.job_status))

    assert await _dispatch_migration(Session, 1, object(), "worker-1")
    assert migration.complete is False
    assert migration.job_status["reconciliation_required"] is True
    assert "no proven source snapshot" in migration.job_status["error"]
    assert len(events) == 1
    assert events[0]["event_type"] == "dlm.migration.update"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_live", [True, False])
async def test_removed_worker_jobs_are_quarantined_without_polling(owner_live, monkeypatch):
    """A replacement worker reconciles only after the owner's advisory lease is gone."""
    migrations = [
        SimpleNamespace(
            migration_id=index,
            complete=False,
            host_id="worker-removed",
            job_id=27,
            execution_id=uuid.uuid4(),
            job_status={"finished": False},
            destination_uid=None,
            uid=None,
        )
        for index in (1, 2)
    ]
    events = []

    class Session:
        """Return owners first, then bounded rows for each unavailable owner."""

        def __init__(self):
            self.statements = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Start a fake transaction."""
            return _Transaction()

        async def scalars(self, statement):
            """Return one distinct owner, then that owner's migrations."""
            self.statements.append(statement)
            rows = ["worker-removed"] if len(self.statements) == 1 else migrations
            return SimpleNamespace(all=lambda: rows)

        async def scalar(self, _statement):
            """No reservation exists for this legacy owner."""
            return None

    class Lease:
        """Report whether the previous worker still owns its lease."""

        async def ensure_active(self):
            """Keep the replacement worker lease active."""

        owner_checks = []

        async def owner_is_live(self, _worker_id):
            """Return the selected owner-liveness state."""
            self.owner_checks.append(_worker_id)
            return owner_live

    async def record_event(**kwargs):
        events.append(kwargs)

    monkeypatch.setattr(rclone_worker, "add_outbox_event", record_event)
    monkeypatch.setattr(rclone_worker, "_migration_to_dict", lambda item: dict(item.job_status))

    session = Session()
    lease = Lease()
    count = await rclone_worker._reconcile_orphaned_migrations(lambda: session, lease, "worker-2")

    assert count == (0 if owner_live else len(migrations))
    assert lease.owner_checks == ["worker-removed"]
    assert len(events) == (0 if owner_live else len(migrations))
    assert all(migration.complete is False for migration in migrations)
    assert all(
        migration.host_id == ("worker-removed" if owner_live else "worker-2")
        for migration in migrations
    )
    assert len(session.statements) == (1 if owner_live else 2)
    if not owner_live:
        row_claim = session.statements[1]
        assert row_claim._limit_clause.value == rclone_worker._BATCH_SIZE
        assert row_claim._for_update_arg.skip_locked is True


@pytest.mark.asyncio
async def test_dispatch_stops_before_database_access_after_lease_loss():
    """A worker with a lost lease cannot select or claim migrations."""

    class LostLease:  # pylint: disable=too-few-public-methods
        """Report a lost lease before dispatch begins."""

        async def ensure_active(self):
            """Raise when the lease has expired."""
            raise rclone_worker.WorkerLeaseLost("lease expired")

    def unexpected_session():
        pytest.fail("dispatch accessed the database after lease loss")

    with pytest.raises(rclone_worker.WorkerLeaseLost, match="lease expired"):
        await rclone_worker._dispatch_migration(
            unexpected_session, 1, object(), "worker-generation", lease=LostLease()
        )


@pytest.mark.asyncio
async def test_claimed_job_is_not_submitted_after_lease_loss(monkeypatch):
    """A claim from an expired generation cannot start a new Rclone job."""

    class LostLease:  # pylint: disable=too-few-public-methods
        """Report an expired generation lease."""

        async def ensure_active(self):
            """Raise when submission is no longer authorized."""
            raise rclone_worker.WorkerLeaseLost("lease expired")

    def unexpected_submit(*_args):
        pytest.fail("Rclone job was submitted after lease loss")

    monkeypatch.setattr(rclone_worker, "_execute_rclone_copy", unexpected_submit)
    submission = rclone_worker._JobSubmission("copy", uuid.uuid4(), ())
    with pytest.raises(rclone_worker.WorkerLeaseLost, match="lease expired"):
        await rclone_worker._submit_claimed_job(
            None, 1, object(), "worker-generation", submission, lease=LostLease()
        )


@pytest.mark.asyncio
async def test_worker_lease_rejects_reconnected_postgres_session():
    """A new database session cannot silently inherit a previous session lease."""

    class Connection:
        """Simulate an async PostgreSQL connection and advisory locks."""

        backend_pid = 10

        async def scalar(self, statement, _parameters=None):
            """Return simulated lock acquisition and backend process values."""
            if "pg_try_advisory_lock" in str(statement):
                return True
            if "pg_backend_pid" in str(statement):
                return self.backend_pid
            return True

        async def commit(self):
            """Commit a read-only lease check."""

        async def close(self):
            """Close the fake database connection."""

    class Engine:  # pylint: disable=too-few-public-methods
        """Return one pinned fake connection."""

        connection = Connection()

        async def connect(self):
            """Return the pinned fake connection."""
            return self.connection

    engine = Engine()
    lease = await rclone_worker._WorkerLease.acquire(engine, "worker")
    await lease.ensure_active()
    engine.connection.backend_pid = 11

    with pytest.raises(rclone_worker.WorkerLeaseLost, match="session changed"):
        await lease.ensure_active()
    await lease.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("lock_acquired", [True, False])
async def test_worker_liveness_probe_uses_transaction_scoped_advisory_lock(lock_acquired):
    """A liveness probe releases its advisory lock automatically at transaction end."""

    class Transaction:
        """Track the transaction that scopes the probe lock."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Connection:
        """Record the probe query and provide a transaction context."""

        def __init__(self):
            self.statement = None
            self.begin_calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Start a transaction for the liveness probe."""
            self.begin_calls += 1
            return Transaction()

        async def scalar(self, statement, _parameters=None):
            """Return whether the probe acquired the transaction lock."""
            self.statement = str(statement)
            return lock_acquired

    class Engine:  # pylint: disable=too-few-public-methods
        """Return the fake connection used by the probe."""

        def __init__(self):
            self.connection = Connection()

        def connect(self):
            """Connect to the fake database."""
            return self.connection

    engine = Engine()
    lease = rclone_worker._WorkerLease(
        engine, None, SimpleNamespace(owner_id="worker", lock_ids=(), backend_pid=1)
    )
    is_live = await lease.owner_is_live("worker")

    assert is_live is not lock_acquired
    assert engine.connection.begin_calls == 1
    assert "pg_try_advisory_xact_lock" in engine.connection.statement
    assert "pg_try_advisory_lock(" not in engine.connection.statement


@pytest.mark.asyncio
async def test_worker_iteration_rotates_past_long_running_jobs(monkeypatch):
    """A full batch of active jobs must not starve newer queued migrations."""
    dispatched = []

    async def migration_ids(_session_factory, _worker_id, after_id=0):
        return [migration_id for migration_id in range(1, 53) if migration_id > after_id][:50]

    async def dispatch(_session_factory, migration_id, _rclone, _worker_id):
        dispatched.append(migration_id)
        return True

    monkeypatch.setattr(rclone_worker, "_migration_ids", migration_ids)
    monkeypatch.setattr(rclone_worker, "_dispatch_migration", dispatch)

    cursor = await rclone_worker._run_worker_iteration(None, None, "worker-1", 0)
    assert dispatched == list(range(1, 51))
    cursor = await rclone_worker._run_worker_iteration(None, None, "worker-1", cursor)
    assert dispatched[-2:] == [51, 52]
    cursor = await rclone_worker._run_worker_iteration(None, None, "worker-1", cursor)
    assert cursor == 50
    assert dispatched[-50:] == list(range(1, 51))


@pytest.mark.asyncio
async def test_migration_ids_selects_next_batch_from_database():
    """A later queued migration is returned after a full batch of active jobs."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.execute(text("ATTACH DATABASE ':memory:' AS dlm"))
            await connection.execute(
                text(
                    "CREATE TABLE dlm.migration (migration_id INTEGER PRIMARY KEY, "
                    "complete BOOLEAN, job_id INTEGER, execution_id TEXT, host_id TEXT, "
                    "job_status TEXT)"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO dlm.migration VALUES "
                    "(:id, 0, :job, :execution, :host, :status)"
                ),
                [
                    {
                        "id": migration_id,
                        "job": migration_id if migration_id <= 50 else None,
                        "execution": "execution" if migration_id <= 50 else None,
                        "host": "worker-1" if migration_id <= 50 else None,
                        "status": '{"finished":false}',
                    }
                    for migration_id in range(1, 53)
                ]
                + [
                    {
                        "id": 53,
                        "job": 53,
                        "execution": None,
                        "host": None,
                        "status": '{"reconciliation_required":true}',
                    }
                ],
            )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        first = await rclone_worker._migration_ids(factory, "worker-1")
        second = await rclone_worker._migration_ids(factory, "worker-1", first[-1])
        assert first == list(range(1, 51))
        assert second == [51, 52]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_iteration_continues_after_job_error(monkeypatch):
    """One malformed migration must not prevent later jobs from being processed."""
    dispatched = []

    async def migration_ids(_session_factory, _worker_id, _after_id=0):
        return [1, 2]

    async def dispatch(_session_factory, migration_id, _rclone, _worker_id):
        dispatched.append(migration_id)
        if migration_id == 1:
            raise ValueError("invalid migration")
        return True

    monkeypatch.setattr(rclone_worker, "_migration_ids", migration_ids)
    monkeypatch.setattr(rclone_worker, "_dispatch_migration", dispatch)

    assert await rclone_worker._run_worker_iteration(None, None, "worker-1", 0) == 2
    assert dispatched == [1, 2]
