"""Worker that dispatches and tracks Rclone-backed data-item migrations."""

# pylint: disable=too-many-lines

import asyncio
import hashlib
import logging
import os
import posixpath
import random
import socket
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Protocol

from sqlalchemy import and_, delete, literal, or_, select, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import aliased, sessionmaker

from ska_dlm.common_types import ConfigType, ItemState
from ska_dlm.dlm_db import (
    DataItem,
    DataItemChildren,
    Migration,
    MigrationSnapshotEdge,
    MigrationSnapshotItem,
    Storage,
    StorageConfig,
    get_async_database_url,
)
from ska_dlm.dlm_outbox.outbox import add_outbox_event

from ..embedded_rclone import Rclone, RcloneException, rclone_config_for_process
from .dlm_migration_requests import _migration_to_dict, _storage_remote_path
from .rclone_worker_constants import RCLONE_WORKER_APPLICATION_NAME

logger = logging.getLogger(__name__)
_BATCH_SIZE = 50
_EDGE_INSERT_BATCH_SIZE = 10_000
_MAX_COPY_ATTEMPTS = 5
_RETRY_BASE_SECONDS = 10
_RETRY_MAX_SECONDS = 300


class WorkerLeaseLost(RuntimeError):
    """The worker no longer owns its database-fenced execution lease."""


@dataclass(frozen=True)
class _JobSubmission:
    """A committed claim for an asynchronous copy or publication job."""

    kind: Literal["copy", "publication"]
    execution_id: uuid.UUID
    arguments: tuple[Any, ...]


@dataclass(frozen=True)
class _WorkerLeaseIdentity:
    """Values that identify one exact PostgreSQL lease generation."""

    lock_ids: tuple[int, int]
    owner_id: str
    backend_pid: int


class _WorkerLease:
    """Hold a PostgreSQL advisory lock for one worker process."""

    def __init__(self, engine, connection, identity: _WorkerLeaseIdentity):
        self._engine = engine
        self._connection = connection
        self._identity = identity
        self._connection_lock = asyncio.Lock()
        self._lost = False
        self._closed = False

    @property
    def owner_id(self) -> str:
        """Return the unique owner ID for this lease generation."""
        return self._identity.owner_id

    @staticmethod
    def _key_for_worker(worker_id: str) -> int:
        key = f"ska-dlm-rclone-worker:{worker_id}".encode()
        return int.from_bytes(hashlib.sha256(key).digest()[:8], "big", signed=True)

    @classmethod
    async def acquire(cls, engine, worker_id: str) -> "_WorkerLease":
        """Acquire the worker's PostgreSQL advisory lock."""
        owner_id = f"{worker_id}:{uuid.uuid4().hex}"
        lock_ids = (cls._key_for_worker(worker_id), cls._key_for_worker(owner_id))
        connection = await engine.connect()
        try:
            stable_lock_acquired = await connection.scalar(
                text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": lock_ids[0]}
            )
            if not stable_lock_acquired:
                raise RuntimeError(f"Rclone worker ID {worker_id!r} is already active")
            owner_lock_acquired = await connection.scalar(
                text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": lock_ids[1]}
            )
            if not owner_lock_acquired:
                raise RuntimeError(f"Rclone worker generation {owner_id!r} is already active")
            backend_pid = await connection.scalar(text("SELECT pg_backend_pid()"))
            await connection.commit()
            identity = _WorkerLeaseIdentity(lock_ids, owner_id, backend_pid)
            return cls(engine, connection, identity)
        except (SQLAlchemyError, RuntimeError):
            await connection.close()
            raise

    async def ensure_active(self) -> None:
        """Fail closed if the pinned PostgreSQL session no longer owns the lease."""
        async with self._connection_lock:
            if self._closed or self._lost:
                raise WorkerLeaseLost(f"Rclone worker lease {self.owner_id!r} is no longer active")
            try:
                backend_pid = await self._connection.scalar(text("SELECT pg_backend_pid()"))
                await self._connection.commit()
            except SQLAlchemyError as exc:
                self._lost = True
                raise WorkerLeaseLost(
                    f"Unable to verify Rclone worker lease {self.owner_id!r}"
                ) from exc
            if backend_pid != self._identity.backend_pid:
                self._lost = True
                raise WorkerLeaseLost(
                    f"PostgreSQL session changed for Rclone worker lease {self.owner_id!r}"
                )

    async def owner_is_live(self, worker_id: str) -> bool:
        """Check liveness without polling a job owned by another Rclone process."""
        async with self._engine.connect() as connection:
            lock_id = self._key_for_worker(worker_id)
            async with connection.begin():
                acquired = await connection.scalar(
                    text("SELECT pg_try_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id}
                )
            return not acquired

    async def close(self) -> None:
        """Release the worker lease before closing its database connection."""
        async with self._connection_lock:
            if self._closed:
                return
            try:
                for lock_id in reversed(self._identity.lock_ids):
                    await self._connection.scalar(
                        text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": lock_id}
                    )
                await self._connection.commit()
            finally:
                self._closed = True
                await self._connection.close()


class RcloneRPCClient(Protocol):  # pylint: disable=too-few-public-methods
    """The embedded Rclone RPC surface used by the migration worker."""

    def rpc(self, method: str, **parameters: Any) -> dict[str, Any]:
        """Invoke an Rclone remote-control method."""
        ...  # pylint: disable=unnecessary-ellipsis


async def _emit_migration_update(session: AsyncSession, migration: Migration) -> None:
    """Persist the standard migration-update outbox event."""
    await add_outbox_event(
        session=session,
        event_type="dlm.migration.update",
        payload=_migration_to_dict(migration),
    )


def _migration_database_url() -> str:
    """Return the database URL configured for the Rclone worker."""
    return get_async_database_url("DLM_RCLONE_WORKER_DATABASE_URL")


def _destination_uri(source_uri: str, source_root_uri: str, destination_root_uri: str) -> str:
    """Map a source tree URI to the corresponding destination URI."""
    relative_uri = posixpath.relpath(
        posixpath.normpath(source_uri),
        posixpath.normpath(source_root_uri),
    )
    if relative_uri == ".." or relative_uri.startswith(f"..{posixpath.sep}"):
        raise ValueError(
            f"Data item URI {source_uri!r} is outside source root {source_root_uri!r}"
        )
    if relative_uri == ".":
        return posixpath.normpath(destination_root_uri)
    return posixpath.normpath(posixpath.join(destination_root_uri, relative_uri))


def _rclone_backend(config: dict) -> str:
    """Build the Rclone backend path stored in a storage configuration."""
    name = config.get("name")
    if not name:
        raise ValueError("Rclone storage configuration has no backend name")
    return f"{name}:{config.get('root_path', '/')}"


def _migration_stage_path(
    destination_path: str, destination_uid: uuid.UUID, execution_id: uuid.UUID | None = None
) -> str:
    """Return an attempt-isolated stage, or the legacy reservation-owned path."""
    suffix = f"-{execution_id.hex}" if execution_id is not None else ""
    return f"{destination_path.rstrip('/')}.dlm-staging-{destination_uid.hex}{suffix}"


def _owned_staging_path(migration: Migration, worker_state: dict) -> str:
    """Validate a persisted stage against its reservation and attempt identity."""
    if migration.destination_uid is None or not migration.destination_path:
        raise ValueError("Migration destination reservation is missing")
    stage_execution = worker_state.get("stage_execution_id")
    if stage_execution is not None and not isinstance(stage_execution, str):
        raise ValueError("Migration stage execution ID is invalid")
    execution_id = uuid.UUID(stage_execution) if stage_execution is not None else None
    if (
        execution_id is not None
        and migration.execution_id is not None
        and execution_id != migration.execution_id
    ):
        raise ValueError("Migration stage belongs to a different copy execution")
    expected = _migration_stage_path(
        migration.destination_path, migration.destination_uid, execution_id
    )
    if worker_state.get("staging_path") != expected:
        raise ValueError("Migration staging path is not owned by its destination reservation")
    return expected


def _utc_now() -> datetime:
    """Return the current UTC time for persisted retry scheduling."""
    return datetime.now(timezone.utc)


def _transient_rpc_error(exc: RcloneException) -> bool:
    """Recognize transport outages without retrying definitive validation failures."""
    return exc.status >= 500 and any(
        message in str(exc).lower()
        for message in ("connection", "timeout", "timed out", "network", "temporarily")
    )


def _remote_retry_enabled(source_config: dict, destination_config: dict) -> bool:
    """Return whether either endpoint uses an S3 or SFTP backend."""
    return any(
        config.get("type") in {"s3", "sftp"} for config in (source_config, destination_config)
    )


def _stat_remote(rclone: RcloneRPCClient, fs: str, remote: str, description: str) -> dict | None:
    """Read a remote path, distinguishing an absent item from an invalid response."""
    response = rclone.rpc("operations/stat", fs=fs, remote=remote.lstrip("/"))
    if "item" not in response:
        raise ValueError(f"Rclone returned an invalid {description} stat response")
    return response["item"]


def _submit_rclone_job(
    rclone: RcloneRPCClient, method: str, parameters: dict, execution_id: str
) -> tuple[int, str]:
    """Submit a grouped asynchronous RPC and validate its job ID."""
    parameters = {**parameters, "_async": True, "_group": execution_id}
    response = rclone.rpc(method, **parameters)
    job_id = response.get("jobid")
    if not isinstance(job_id, int) or isinstance(job_id, bool):
        raise ValueError(f"Rclone {method} did not return a valid job ID")
    return job_id, f"{method} {parameters}"


def _validate_publication_paths(
    rclone: RcloneRPCClient, destination_fs: str, destination_path: str, staging_path: str
) -> None:
    """Require an existing stage and an absent destination before publication."""
    if _stat_remote(rclone, destination_fs, staging_path, "staging") is None:
        raise ValueError("Migration staging data is missing; publication requires reconciliation")
    if _stat_remote(rclone, destination_fs, destination_path, "destination") is not None:
        raise ValueError("Destination already exists; refusing to overwrite it")


# pylint: disable=too-many-arguments,too-many-positional-arguments
def _publish_staged(
    rclone: RcloneRPCClient,
    destination_config: dict,
    destination_storage_root: str,
    destination_uri: str,
    staging_uri: str,
    item_type: str,
    execution_id: str,
) -> tuple[int, str]:
    """Submit an asynchronous move for staged data."""
    destination_fs = _rclone_backend(destination_config)
    destination_path = _storage_remote_path(destination_storage_root, destination_uri)
    staging_path = _storage_remote_path(destination_storage_root, staging_uri)
    is_container = item_type == "container"

    rclone.rpc(
        "config/create",
        **_copy_backend_config(destination_config, preserve_empty_dirs=is_container),
    )
    _validate_publication_paths(rclone, destination_fs, destination_path, staging_path)

    parameters: dict[str, Any]
    if is_container:
        method = "sync/move"
        parameters = {
            "srcFs": f"{destination_fs}{staging_path}",
            "dstFs": f"{destination_fs}{destination_path}",
            "createEmptySrcDirs": True,
            "deleteEmptySrcDirs": True,
            "_config": {"NoCheckDest": True},
        }
    else:
        method = "operations/movefile"
        parameters = {
            "srcFs": destination_fs,
            "srcRemote": staging_path,
            "dstFs": destination_fs,
            "dstRemote": destination_path,
        }
    return _submit_rclone_job(rclone, method, parameters, execution_id)


async def _prepare_remote_retry(
    session: AsyncSession,
    migration: Migration,
    rclone: Rclone,
    worker_id: str,
    worker_state: dict,
) -> _JobSubmission | None:
    """Prepare a durable claim for an S3 or SFTP retry."""
    del rclone
    source_item = await _lock_source_item(session, migration)
    if source_item is None:
        return None
    try:
        config_rows = await _load_copy_context(session, migration)
        (
            _,
            source_config,
            destination_storage,
            destination_config,
        ) = config_rows
        source_config_data = source_config.config
        destination_config_data = destination_config.config
        if not _remote_retry_enabled(source_config_data, destination_config_data):
            return None

        _owned_staging_path(migration, worker_state)
        if not source_item.uri or not source_item.uri.strip():
            raise ValueError("Remote retry is missing its source URI")
        if not migration.destination_path:
            raise ValueError("Remote retry is missing its destination path")
        _storage_remote_path(destination_storage.root_directory or "/", migration.destination_path)
        await _validated_source_snapshot(session, migration)

        # Each attempt recopies into an isolated stage, never an old multipart upload.
        worker_state = {**worker_state, "retry_count": worker_state.get("retry_count", 0) + 1}
        logger.warning(
            "Retrying failed remote migration %s against its existing staging key (attempt %s)",
            migration.migration_id,
            worker_state["retry_count"] + 1,
        )
        return _claim_staged_copy(migration, worker_id, source_item, config_rows, worker_state)
    except (OSError, RcloneException, RuntimeError, TypeError, ValueError) as exc:
        logger.exception("Unable to safely retry remote migration %s", migration.migration_id)
        migration.job_id = None
        await _require_reconciliation(
            session,
            migration,
            {"finished": False, "_dlm_worker": worker_state},
            f"Remote retry stopped: {exc}",
        )
        return None


# pylint: disable=too-many-arguments,too-many-positional-arguments
def _copy_request(
    src_fs: str,
    src_remote: str,
    src_root_dir: str,
    dst_fs: str,
    dst_remote: str,
    dest_root_dir: str,
    item_type: str,
) -> tuple[str, dict]:
    """Build the Rclone RPC request for a file or container."""
    dest_abs_path = _storage_remote_path(dest_root_dir, dst_remote)
    if item_type == "container":
        return "sync/copy", {
            "srcFs": f"{src_fs}{src_root_dir}/{src_remote}",
            "dstFs": f"{dst_fs}{dest_abs_path}",
            "createEmptySrcDirs": True,
            "_config": {"NoCheckDest": True},
        }
    return "operations/copyfile", {
        "srcFs": f"{src_fs}{src_root_dir}",
        "srcRemote": src_remote,
        "dstFs": dst_fs,
        "dstRemote": dest_abs_path,
    }


def _copy_backend_config(config: dict, *, preserve_empty_dirs: bool = False) -> dict:
    """Apply copy-specific backend options without modifying the database config."""
    config = rclone_config_for_process(config)
    if config.get("type") == "s3":
        parameters = {**config.get("parameters", {}), "no_check_bucket": True}
        if preserve_empty_dirs:
            parameters["directory_markers"] = True
        return {**config, "parameters": parameters}
    return config


class _CopyPreparationError(ValueError):
    """A copy failed before its transfer RPC could be submitted."""


# pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
def _execute_rclone_copy(
    rclone: RcloneRPCClient,
    source_config: dict,
    destination_config: dict,
    src_fs: str,
    src_remote: str,
    src_root_dir: str,
    dst_fs: str,
    dst_remote: str,
    dest_root_dir: str,
    item_type: str,
    execution_id: str,
) -> tuple[int, str]:
    """Create the required remotes and submit one asynchronous Rclone copy."""
    try:
        rclone.rpc("config/create", **_copy_backend_config(source_config))
        rclone.rpc(
            "config/create",
            **_copy_backend_config(
                destination_config, preserve_empty_dirs=item_type == "container"
            ),
        )
        if (
            _stat_remote(
                rclone, dst_fs, _storage_remote_path(dest_root_dir, dst_remote), "staging"
            )
            is not None
        ):
            raise ValueError("Copy staging path already exists; refusing to overwrite it")
        method, parameters = _copy_request(
            src_fs,
            src_remote,
            src_root_dir,
            dst_fs,
            dst_remote,
            dest_root_dir,
            item_type,
        )
    except (RcloneException, OSError, TypeError, ValueError) as exc:
        raise _CopyPreparationError(str(exc)) from exc
    return _submit_rclone_job(rclone, method, parameters, execution_id)


def _poll_rclone_job(
    rclone: RcloneRPCClient, job_id: int, execution_id: str
) -> tuple[dict, dict | None]:
    """Read an asynchronous Rclone job's status and grouped transfer statistics."""
    status = rclone.rpc("job/status", jobid=job_id)
    if not isinstance(status.get("finished"), bool):
        raise ValueError(f"Rclone job {job_id} returned an invalid status")
    if not status["finished"]:
        return status, None
    if not isinstance(status.get("success"), bool):
        raise ValueError(f"Rclone job {job_id} returned an invalid completion status")
    try:
        stats = rclone.rpc("core/stats", group=execution_id)
    except RcloneException:
        logger.exception("Unable to retrieve Rclone statistics for job %s", job_id)
        if not status["success"]:
            raise
        stats = None
    return status, stats


# pylint: disable=too-many-arguments,too-many-positional-arguments
def _item_copy_values(
    source_item: DataItem,
    destination_uid: uuid.UUID,
    destination_storage_id: uuid.UUID,
    destination_phase,
    destination_uri: str,
    uid_mapping: dict[uuid.UUID, uuid.UUID],
) -> dict:
    """Prepare a destination data-item row from its source row."""
    values = {
        attribute.key: getattr(source_item, attribute.key)
        for attribute in DataItem.__mapper__.column_attrs
        if attribute.key not in {"UID", "UID_creation", "UID_deletion"}
    }
    values["UID"] = destination_uid
    values["UID_deletion"] = None
    values["storage_id"] = destination_storage_id
    values["UID_phase"] = destination_phase
    values["item_state"] = ItemState.READY
    values["uri"] = destination_uri
    for relation in ("parents", "children"):
        related_uid = values.get(relation)
        if related_uid is not None:
            values[relation] = uid_mapping.get(related_uid)
    return values


async def _load_source_tree(
    session: AsyncSession, root_uid: uuid.UUID
) -> tuple[dict[uuid.UUID, DataItem], list[tuple[uuid.UUID, uuid.UUID]]]:
    """Load reachable items and edges in one consistent database statement."""
    links = (
        select(
            DataItemChildren.parent_data_item_uid.label("parent_uid"),
            DataItemChildren.data_item_uid.label("child_uid"),
        )
        .union(select(DataItem.parents, DataItem.UID).where(DataItem.parents.is_not(None)))
        .cte("source_links")
    )
    tree = select(literal(root_uid, type_=PG_UUID(as_uuid=True)).label("uid")).cte(
        "source_tree", recursive=True
    )
    tree = tree.union(select(links.c.child_uid).join(tree, links.c.parent_uid == tree.c.uid))
    result = await session.execute(
        select(DataItem, links.c.parent_uid, links.c.child_uid)
        .join(tree, DataItem.UID == tree.c.uid)
        .outerjoin(links, links.c.parent_uid == DataItem.UID)
        .execution_options(populate_existing=True)
    )
    items = {}
    edges = set()
    for item, parent_uid, child_uid in result:
        items[item.UID] = item
        if parent_uid is not None:
            edges.add((parent_uid, child_uid))
    missing = {child for _, child in edges} - items.keys()
    if missing:
        raise ValueError(f"Data-item tree contains missing children: {missing}")
    return items, list(edges)


async def _capture_source_snapshot(session: AsyncSession, migration: Migration) -> None:
    """Persist the item and edge metadata belonging to this copy."""
    items, edges = await _load_source_tree(session, migration.uid)
    root = items.get(migration.uid)
    if root is None or not root.uri:
        raise ValueError("Source snapshot has no root URI")
    if root.item_type == "file" and len(items) != 1:
        raise ValueError("A file source cannot contain child data items")
    seen_paths = set()
    for item in items.values():
        if any(
            (
                not item.uri or not item.uri.strip(),
                item.storage_id != migration.source_storage_id,
                item.item_type not in {"file", "container"},
                item.item_state != ItemState.READY,
                item.deleted,
            )
        ):
            raise ValueError(f"Source snapshot contains an invalid item {item.UID}")
        relative = _destination_uri(item.uri, root.uri, ".")
        if relative in seen_paths:
            raise ValueError(f"Source snapshot contains duplicate URI {item.uri!r}")
        seen_paths.add(relative)
        session.add(
            MigrationSnapshotItem(
                migration_id=migration.migration_id,
                source_uid=item.UID,
                uri=item.uri,
                item_type=item.item_type,
                storage_id=item.storage_id,
            )
        )
    session.add_all(
        MigrationSnapshotEdge(
            migration_id=migration.migration_id, parent_uid=parent, child_uid=child
        )
        for parent, child in edges
    )


async def _validated_source_snapshot(
    session: AsyncSession, migration: Migration
) -> tuple[dict[uuid.UUID, DataItem], list[tuple[uuid.UUID, uuid.UUID]]]:
    """Check that the current tree still matches the previously copied metadata."""
    snapshot = (
        await session.scalars(
            select(MigrationSnapshotItem).where(
                MigrationSnapshotItem.migration_id == migration.migration_id
            )
        )
    ).all()
    saved_edges = (
        await session.scalars(
            select(MigrationSnapshotEdge).where(
                MigrationSnapshotEdge.migration_id == migration.migration_id
            )
        )
    ).all()
    if not snapshot:
        raise ValueError("Migration has no source snapshot; reconciliation is required")
    items, edges = await _load_source_tree(session, migration.uid)
    saved = {row.source_uid: (row.uri, row.item_type, row.storage_id) for row in snapshot}
    current = {uid: (item.uri, item.item_type, item.storage_id) for uid, item in items.items()}
    if (
        current != saved
        or set(edges) != {(row.parent_uid, row.child_uid) for row in saved_edges}
        or any(item.item_state != ItemState.READY or item.deleted for item in items.values())
    ):
        raise ValueError("Source data-item tree changed after the copy was started")
    return items, edges


def _verify_staging_tree(
    rclone: RcloneRPCClient,
    destination_config: dict,
    storage_root: str,
    staging_uri: str,
    source_items: dict[uuid.UUID, DataItem],
    root_uid: uuid.UUID,
) -> None:
    """Check staged paths and types against the copied snapshot without reading payloads."""
    _verify_remote_tree(
        rclone, destination_config, storage_root, staging_uri, source_items, root_uid
    )


def _expected_remote_tree_paths(
    source_items: dict[uuid.UUID, DataItem], root_uri: str
) -> tuple[set[str], set[str]]:
    """Build the expected file and directory paths from the source snapshot."""
    expected_files = set()
    expected_dirs = {""}
    for item in source_items.values():
        relative = _destination_uri(item.uri, root_uri, ".")
        relative = "" if relative == "." else relative
        if item.item_type == "file":
            expected_files.add(relative)
        else:
            expected_dirs.add(relative)
        parent = posixpath.dirname(relative)
        while parent and parent not in expected_dirs:
            expected_dirs.add(parent)
            parent = posixpath.dirname(parent)
    return expected_files, expected_dirs


def _record_remote_tree_entry(
    entry: Any,
    directory: str,
    expected_files: set[str],
    expected_dirs: set[str],
    found_files: set[str],
    found_dirs: set[str],
) -> str | None:
    """Track a registered entry and return its directory when it needs validation."""
    if not isinstance(entry, dict):
        raise ValueError("Rclone returned an invalid staging entry")
    name, is_dir = entry.get("Name"), entry.get("IsDir")
    if not isinstance(name, str) or name in {"", ".", ".."} or "/" in name:
        raise ValueError("Rclone returned an unsafe staging entry")
    if not isinstance(is_dir, bool):
        raise ValueError("Rclone returned a staging entry without a type")
    relative = posixpath.join(directory, name)
    if is_dir:
        if relative in expected_files:
            raise ValueError(f"Staged file {relative!r} has the wrong type")
        if relative not in expected_dirs:
            return None
        if relative in found_dirs:
            raise ValueError(f"Unexpected staged directory {relative!r}")
        found_dirs.add(relative)
        return relative
    if relative in expected_dirs:
        raise ValueError(f"Staged directory {relative!r} has the wrong type")
    if relative not in expected_files:
        return None
    if relative in found_files:
        raise ValueError(f"Unexpected staged file {relative!r}")
    found_files.add(relative)
    return None


def _remote_child_directories(
    rclone: RcloneRPCClient,
    stage_fs: str,
    directory: str,
    expected_files: set[str],
    expected_dirs: set[str],
    found_files: set[str],
    found_dirs: set[str],
) -> list[str]:
    """List and validate one remote directory, returning its child directories."""
    result = rclone.rpc("operations/list", fs=stage_fs, remote=directory, opt={"noModTime": True})
    entries = result.get("list")
    if not isinstance(entries, list):
        raise ValueError("Rclone returned an invalid staging listing")
    children = []
    for entry in entries:
        child = _record_remote_tree_entry(
            entry, directory, expected_files, expected_dirs, found_files, found_dirs
        )
        if child is not None:
            children.append(child)
    return children


def _verify_remote_tree(
    rclone: RcloneRPCClient,
    destination_config: dict,
    storage_root: str,
    remote_uri: str,
    source_items: dict[uuid.UUID, DataItem],
    root_uid: uuid.UUID,
) -> None:
    """Check registered paths while allowing other copied container contents."""
    root = source_items[root_uid]
    fs = _rclone_backend(destination_config)
    remote_path = _storage_remote_path(storage_root, remote_uri).lstrip("/")
    rclone.rpc(
        "config/create",
        **_copy_backend_config(
            destination_config, preserve_empty_dirs=root.item_type == "container"
        ),
    )
    root_info = rclone.rpc("operations/stat", fs=fs, remote=remote_path)
    root_item = root_info.get("item")
    if not isinstance(root_item, dict) or root_item.get("IsDir") is not (
        root.item_type == "container"
    ):
        raise ValueError("Remote tree root is missing or has the wrong type")
    if root.item_type == "file":
        return
    expected_files, expected_dirs = _expected_remote_tree_paths(source_items, root.uri)
    found_files = set()
    found_dirs = {""}
    pending = [""]
    stage_fs = f"{fs}{_storage_remote_path(storage_root, remote_uri)}"
    while pending:
        directory = pending.pop()
        pending.extend(
            _remote_child_directories(
                rclone,
                stage_fs,
                directory,
                expected_files,
                expected_dirs,
                found_files,
                found_dirs,
            )
        )
    if not expected_files.issubset(found_files) or found_dirs != expected_dirs:
        raise ValueError("Staged payload does not match the source snapshot")


def _local_file_identity(config: dict, storage_root: str, uri: str) -> dict[str, int] | None:
    """Return file identity only for an explicitly local absolute backend."""
    backend_root = config.get("root_path", "/")
    if config.get("type") != "local" or not isinstance(backend_root, str):
        return None
    if not posixpath.isabs(backend_root):
        return None
    path = posixpath.join(backend_root, _storage_remote_path(storage_root, uri).lstrip("/"))
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Local publication proof requires a regular file")
    return {
        "device": info.st_dev,
        "inode": info.st_ino,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
    }


# pylint: disable=too-many-locals
async def _create_destination_tree(
    session: AsyncSession,
    migration: Migration,
    source_item: DataItem,
    destination_storage: Storage,
    source_items: dict[uuid.UUID, DataItem] | None = None,
    edges: list[tuple[uuid.UUID, uuid.UUID]] | None = None,
) -> None:
    """Create destination data-item rows and child edges in the active transaction."""
    if source_items is None or edges is None:
        source_items, edges = await _validated_source_snapshot(session, migration)
    if not source_items:
        raise ValueError(f"Source data item {source_item.UID} no longer exists")

    destination_root_uid = migration.destination_uid or uuid.uuid4()
    migration.destination_uid = destination_root_uid
    uid_mapping = {
        source_uid: destination_root_uid if source_uid == source_item.UID else uuid.uuid4()
        for source_uid in source_items
    }
    # Keep the UID reserved when the migration was requested; derive child UIDs separately.
    existing_destination = await session.scalar(
        select(DataItem).where(DataItem.UID == destination_root_uid).with_for_update()
    )
    source_root_uri = source_item.uri or migration.destination_path or ""
    destination_root_uri = (
        migration.destination_path
        or (existing_destination.uri if existing_destination is not None else None)
        or source_root_uri
    )

    for source_uid, source_node in source_items.items():
        destination_uri = _destination_uri(
            source_node.uri or source_root_uri,
            source_root_uri,
            destination_root_uri,
        )
        copy_values = _item_copy_values(
            source_node,
            uid_mapping[source_uid],
            destination_storage.storage_id,
            destination_storage.storage_phase,
            destination_uri,
            uid_mapping,
        )
        if existing_destination is not None and source_uid == source_item.UID:
            for key, value in copy_values.items():
                if key != "UID":
                    setattr(existing_destination, key, value)
        else:
            session.add(DataItem(**copy_values))
    await session.flush()

    await _insert_destination_edges(session, uid_mapping, edges)


async def _insert_destination_edges(
    session: AsyncSession,
    uid_mapping: dict[uuid.UUID, uuid.UUID],
    edges: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    """Insert destination edges in bounded statements within the active transaction."""
    for offset in range(0, len(edges), _EDGE_INSERT_BATCH_SIZE):
        batch = edges[offset : offset + _EDGE_INSERT_BATCH_SIZE]
        await session.execute(
            pg_insert(DataItemChildren)
            .values(
                [
                    {
                        "parent_data_item_uid": uid_mapping[parent_uid],
                        "data_item_uid": uid_mapping[child_uid],
                    }
                    for parent_uid, child_uid in batch
                ]
            )
            .on_conflict_do_nothing(constraint="uq_data_item_children_parent_child")
        )


async def _lock_source_item(session: AsyncSession, migration: Migration) -> DataItem | None:
    """Lock and load the source item without changing its state."""
    if migration.uid is None:
        return None
    source_item = await session.scalar(
        select(DataItem).where(DataItem.UID == migration.uid).with_for_update()
    )
    return source_item


async def _load_copy_context(
    session: AsyncSession, migration: Migration
) -> tuple[Storage, StorageConfig, Storage, StorageConfig]:
    """Load source and destination storage configurations for one migration."""
    source_storage = aliased(Storage)
    destination_storage = aliased(Storage)
    source_config = aliased(StorageConfig)
    destination_config = aliased(StorageConfig)
    config_rows = (
        await session.execute(
            select(
                source_storage,
                source_config,
                destination_storage,
                destination_config,
            )
            .join(source_config, source_config.storage_id == source_storage.storage_id)
            .join(
                destination_storage,
                destination_storage.storage_id == migration.destination_storage_id,
            )
            .join(
                destination_config,
                destination_config.storage_id == destination_storage.storage_id,
            )
            .where(source_storage.storage_id == migration.source_storage_id)
            .where(source_config.config_type == ConfigType.RCLONE)
            .where(destination_config.config_type == ConfigType.RCLONE)
            .order_by(source_config.config_date, destination_config.config_date)
            .limit(1)
        )
    ).first()
    if config_rows is None:
        raise ValueError("Storage Rclone configuration not found")
    source, source_options, destination, destination_options = config_rows
    return source, source_options, destination, destination_options


def _claim_staged_copy(
    migration: Migration,
    worker_id: str,
    source_item: DataItem,
    config_rows: tuple[Storage, StorageConfig, Storage, StorageConfig],
    worker_state: dict,
) -> _JobSubmission:
    """Record an uncertain copy claim that must commit before its RPC is submitted."""
    source_storage, source_config, destination_storage, destination_config = config_rows
    execution_id = uuid.uuid4()
    if migration.destination_uid is None or not migration.destination_path:
        raise ValueError("Migration destination reservation is missing")
    retry_count = worker_state.get("retry_count", 0)
    if (
        not isinstance(retry_count, int)
        or isinstance(retry_count, bool)
        or not 0 <= retry_count < _MAX_COPY_ATTEMPTS
    ):
        raise ValueError("Copy attempt count is invalid or exhausted")
    if not isinstance(worker_state.get("abandoned_staging_paths", []), list):
        raise ValueError("Migration abandoned staging paths are invalid")
    abandoned = list(worker_state.get("abandoned_staging_paths", []))
    legacy_stage = _migration_stage_path(migration.destination_path, migration.destination_uid)
    if len(abandoned) > retry_count or any(
        not isinstance(path, str) or not path.startswith(legacy_stage) for path in abandoned
    ):
        raise ValueError("Migration abandoned staging history is invalid")
    for path in abandoned:
        if path != legacy_stage:
            execution = uuid.UUID(path.removeprefix(f"{legacy_stage}-"))
            if path != _migration_stage_path(
                migration.destination_path, migration.destination_uid, execution
            ):
                raise ValueError("Migration abandoned staging path is not owned")
    previous_stage = worker_state.get("staging_path")
    if previous_stage is not None:
        _owned_staging_path(migration, worker_state)
    if previous_stage is not None and previous_stage not in abandoned:
        abandoned.append(previous_stage)
    if len(abandoned) > retry_count:
        raise ValueError("Migration staging history exceeds its copy attempt budget")
    worker_state = {
        **worker_state,
        "staging_path": _migration_stage_path(
            migration.destination_path, migration.destination_uid, execution_id
        ),
        "stage_execution_id": str(execution_id),
        "abandoned_staging_paths": abandoned,
    }
    migration.job_id = None
    migration.execution_id = execution_id
    migration.host_id = worker_id
    migration.command = None
    migration.job_stats = None
    migration.job_status = {
        "finished": False,
        "reconciliation_required": True,
        "error": (
            "Rclone submission may be in progress; stop the worker and inspect the "
            "destination before manual reconciliation."
        ),
        "_dlm_worker": worker_state,
    }
    return _JobSubmission(
        "copy",
        execution_id,
        (
            source_config.config,
            destination_config.config,
            _rclone_backend(source_config.config),
            source_item.uri,
            source_storage.root_directory or "/",
            _rclone_backend(destination_config.config),
            worker_state["staging_path"],
            destination_storage.root_directory or "/",
            source_item.item_type,
            str(execution_id),
        ),
    )


async def _load_destination_config(session: AsyncSession, migration: Migration) -> StorageConfig:
    """Load the destination config needed to publish a completed copy."""
    config = await session.scalar(
        select(StorageConfig)
        .where(
            StorageConfig.storage_id == migration.destination_storage_id,
            StorageConfig.config_type == ConfigType.RCLONE,
        )
        .order_by(StorageConfig.config_date)
        .limit(1)
    )
    if config is None:
        raise ValueError("Destination Rclone configuration not found")
    return config


async def _cleanup_partial_destination(
    session: AsyncSession, migration: Migration, rclone: Rclone | None
) -> None:
    """Record retained staging paths; migration failures never delete payloads."""
    del session, rclone
    status = dict(migration.job_status or {})
    worker_state = status.get("_dlm_worker", {})
    staging_path = worker_state.get("staging_path") if isinstance(worker_state, dict) else None
    if not isinstance(staging_path, str) or not staging_path:
        return
    abandoned = worker_state.get("abandoned_staging_paths", [])
    cleanup_error = "Payload retained for explicit inspection and cleanup."
    if not isinstance(abandoned, list):
        logger.error("Migration %s has invalid abandoned staging history", migration.migration_id)
        cleanup_error = (
            "Invalid staging history; inspect the retained worker state before cleanup."
        )
        abandoned = []
    status.update(
        staging_cleanup_required=True,
        staging_cleanup_path=staging_path,
        staging_cleanup_paths=[*abandoned, staging_path],
        staging_cleanup_error=cleanup_error,
    )
    migration.job_status = status
    logger.warning("Migration %s retains staging data at %s", migration.migration_id, staging_path)


async def _require_reconciliation(
    session: AsyncSession, migration: Migration, status: dict, error: str
) -> None:
    """Persist an unsafe outcome and its retained destination atomically."""
    migration.job_status = {**status, "reconciliation_required": True, "error": error}
    try:
        await _resolve_failed_reservation(session, migration)
    except ValueError:
        logger.exception(
            "Migration %s has no safe destination reservation", migration.migration_id
        )
    await _cleanup_partial_destination(session, migration, None)
    await _emit_migration_update(session, migration)


async def _resolve_failed_reservation(session: AsyncSession, migration: Migration) -> None:
    """Retain an unsuccessful destination reservation for explicit reconciliation."""
    if migration.destination_uid is None:
        return
    destination = await session.scalar(
        select(DataItem).where(DataItem.UID == migration.destination_uid).with_for_update()
    )
    if destination is None:
        logger.error("Migration %s destination reservation is missing", migration.migration_id)
        return
    if (
        destination.UID == migration.uid
        or destination.storage_id != migration.destination_storage_id
        or destination.item_state
        not in {ItemState.INITIALISED, ItemState.CONSTRUCTING, ItemState.IRRECONCILABLE}
    ):
        raise ValueError("Failed migration destination is not its unused reservation")
    destination.item_state = ItemState.IRRECONCILABLE
    destination.deleted = False
    destination.UID_deletion = None


async def _prepare_publication_receipt(
    migration: Migration,
    rclone: Rclone,
    status_json: dict,
    source_item: DataItem,
    source_items: dict[uuid.UUID, DataItem],
    destination_storage: Storage,
    destination_config_row: StorageConfig,
    worker_state: dict,
) -> None:
    """Validate staged data and commit durable ownership evidence before moving it."""
    if migration.execution_id is None or migration.destination_uid is None:
        raise ValueError("Migration publication has no execution or destination UID")
    destination_path = migration.destination_path or source_item.uri or ""
    staging_path = worker_state.get("staging_path")
    if not isinstance(staging_path, str) or not staging_path:
        raise ValueError("Migration staging path is missing")
    _owned_staging_path(migration, worker_state)
    storage_root = destination_storage.root_directory or "/"
    _storage_remote_path(storage_root, destination_path)
    _storage_remote_path(storage_root, staging_path)
    config = destination_config_row.config
    await asyncio.to_thread(
        _verify_staging_tree,
        rclone,
        config,
        storage_root,
        staging_path,
        source_items,
        source_item.UID,
    )
    destination_fs = _rclone_backend(config)
    destination_remote = _storage_remote_path(storage_root, destination_path).lstrip("/")
    await asyncio.to_thread(
        rclone.rpc,
        "config/create",
        **_copy_backend_config(config, preserve_empty_dirs=source_item.item_type == "container"),
    )
    destination_item = await asyncio.to_thread(
        _stat_remote, rclone, destination_fs, destination_remote, "destination"
    )
    if destination_item is not None:
        raise ValueError("Destination already exists; refusing to overwrite it")
    stage_identity = None
    if source_item.item_type == "file":
        stage_identity = await asyncio.to_thread(
            _local_file_identity, config, storage_root, staging_path
        )
    receipt = {
        "version": 2 if worker_state.get("stage_execution_id") else 1,
        "execution_id": str(migration.execution_id),
        "destination_uid": str(migration.destination_uid),
        "source_uid": str(source_item.UID),
        "item_type": source_item.item_type,
        "destination_path": destination_path,
        "staging_path": staging_path,
        "stage_identity": stage_identity,
        "stage_execution_id": worker_state.get("stage_execution_id"),
    }
    worker_state = {
        **worker_state,
        "item_type": source_item.item_type,
        "publication_receipt": receipt,
    }
    migration.job_status = {**status_json, "_dlm_worker": worker_state}
    migration.complete = False
    migration.completion_date = None


def _validate_publication_receipt(
    receipt: dict, migration: Migration, source_item: DataItem, destination_path: str, stage: str
) -> bool:
    """Confirm persisted publication evidence belongs to this migration."""
    if migration.execution_id is None or receipt.get("execution_id") != str(
        migration.execution_id
    ):
        return False
    if receipt.get("destination_path") != destination_path or receipt.get("staging_path") != stage:
        return False
    if "version" not in receipt:
        return source_item.item_type == "file" and isinstance(receipt.get("identity"), dict)
    if receipt.get("version") == 2 and receipt.get("stage_execution_id") != str(
        migration.execution_id
    ):
        return False
    try:
        _owned_staging_path(migration, {**receipt, "staging_path": stage})
    except (TypeError, ValueError, AttributeError):
        return False
    return (
        receipt.get("version") in {1, 2}
        and migration.destination_uid is not None
        and receipt.get("destination_uid") == str(migration.destination_uid)
        and receipt.get("source_uid") == str(source_item.UID)
        and receipt.get("item_type") == source_item.item_type
    )


async def _verify_local_publication_identity(
    destination_config: dict,
    storage_root: str,
    destination_path: str,
    staging_path: str,
    receipt: dict,
) -> None:
    """Verify local file ownership evidence when the receipt contains it."""
    if "version" not in receipt:
        identity = await asyncio.to_thread(
            _local_file_identity, destination_config, storage_root, destination_path
        )
        if identity is None or identity != receipt.get("identity"):
            raise ValueError("Published destination no longer matches its ownership proof")
    elif receipt.get("stage_identity") is not None:
        identity = await asyncio.to_thread(
            _local_file_identity, destination_config, storage_root, destination_path
        )
        stage_identity = receipt["stage_identity"]
        if identity is None or any(
            stage_identity.get(field) != identity.get(field)
            for field in ("device", "inode", "size", "mtime_ns")
        ):
            raise ValueError("Published file no longer matches its ownership proof")
        try:
            await asyncio.to_thread(
                _local_file_identity, destination_config, storage_root, staging_path
            )
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Staging file still exists after publication")


def _verify_staging_absent(
    rclone: RcloneRPCClient,
    destination_config: dict,
    storage_root: str,
    staging_path: str,
    *,
    preserve_empty_dirs: bool,
) -> None:
    """Require the migration-owned staging path to be absent after publication."""
    rclone.rpc(
        "config/create",
        **_copy_backend_config(destination_config, preserve_empty_dirs=preserve_empty_dirs),
    )
    if (
        _stat_remote(
            rclone,
            _rclone_backend(destination_config),
            _storage_remote_path(storage_root, staging_path),
            "staging",
        )
        is not None
    ):
        raise ValueError("Migration staging data remains after publication")


async def _verify_publication(
    rclone: Rclone,
    migration: Migration,
    source_item: DataItem,
    source_items: dict[uuid.UUID, DataItem],
    destination_config: dict,
    storage_root: str,
    destination_path: str,
    staging_path: str,
    worker_state: dict,
    receipt: Any,
) -> None:
    """Validate publication receipt, remote tree, and any local ownership proof."""
    if not isinstance(receipt, dict) or not _validate_publication_receipt(
        receipt, migration, source_item, destination_path, staging_path
    ):
        raise ValueError("Migration publication receipt is invalid")
    publication_status = worker_state.get("publication_status")
    if (
        isinstance(publication_status, dict)
        and publication_status.get("finished") is True
        and publication_status.get("success") is False
    ):
        raise ValueError("Rclone reported that staged payload publication failed")
    has_local_file_proof = (
        receipt.get("version") in {1, 2} and isinstance(receipt.get("stage_identity"), dict)
    ) or ("version" not in receipt and isinstance(receipt.get("identity"), dict))
    if (
        not (
            isinstance(publication_status, dict)
            and publication_status.get("finished") is True
            and publication_status.get("success") is True
        )
        and not has_local_file_proof
    ):
        raise ValueError(
            "Published destination has no successful Rclone job or local ownership proof"
        )
    await asyncio.to_thread(
        _verify_remote_tree,
        rclone,
        destination_config,
        storage_root,
        destination_path,
        source_items,
        source_item.UID,
    )
    await asyncio.to_thread(
        _verify_staging_absent,
        rclone,
        destination_config,
        storage_root,
        staging_path,
        preserve_empty_dirs=source_item.item_type == "container",
    )
    await _verify_local_publication_identity(
        destination_config, storage_root, destination_path, staging_path, receipt
    )


async def _finish_migration(  # pylint: disable=too-many-statements
    session: AsyncSession,
    migration: Migration,
    rclone: Rclone,
    status_json: dict,
    stats_json: dict | None,
    *,
    success: bool,
) -> None:
    """Persist terminal job status and its transactional data-item changes."""
    migration.job_status = status_json
    migration.job_stats = stats_json
    migration.complete = not success and status_json.get("reconciliation_required") is not True
    migration.completion_date = datetime.now() if migration.complete else None
    source_item = await _lock_source_item(session, migration)
    if success and source_item is None:
        status_json = dict(status_json)
        status_json.update(
            success=False,
            reconciliation_required=True,
            error="Source data item no longer exists after the copy",
        )
        migration.job_status = status_json
        migration.complete = False
        migration.completion_date = None
        success = False
    if success and source_item is not None:
        destination_storage = None
        worker_state = status_json.get("_dlm_worker", {})
        source_items: dict[uuid.UUID, DataItem] = {}
        source_edges: list[tuple[uuid.UUID, uuid.UUID]] = []
        try:
            destination_storage = await session.scalar(
                select(Storage).where(Storage.storage_id == migration.destination_storage_id)
            )
            if destination_storage is None:
                raise ValueError(
                    f"Destination storage {migration.destination_storage_id} no longer exists"
                )
            if not isinstance(worker_state, dict):
                raise ValueError("Migration worker state is invalid")
            destination_config_row = await _load_destination_config(session, migration)
            staging_path = worker_state.get("staging_path")
            if not isinstance(staging_path, str) or not staging_path:
                raise ValueError("Migration staging path is missing")
            source_items, source_edges = await _validated_source_snapshot(session, migration)
            destination_path = migration.destination_path or source_item.uri or ""
            storage_root = destination_storage.root_directory or "/"
            _storage_remote_path(storage_root, destination_path)
            _storage_remote_path(storage_root, staging_path)
            receipt = worker_state.get("publication_receipt")
            if receipt is None:
                await _prepare_publication_receipt(
                    migration,
                    rclone,
                    status_json,
                    source_item,
                    source_items,
                    destination_storage,
                    destination_config_row,
                    worker_state,
                )
                await _emit_migration_update(session, migration)
                return
            await _verify_publication(
                rclone,
                migration,
                source_item,
                source_items,
                destination_config_row.config,
                storage_root,
                destination_path,
                staging_path,
                worker_state,
                receipt,
            )
        except (OSError, RcloneException, RuntimeError, TypeError, ValueError) as exc:
            if isinstance(exc, RcloneException) and _transient_rpc_error(exc):
                logger.warning(
                    "Migration %s verification unavailable: %s", migration.migration_id, exc
                )
                migration.job_status = {**status_json, "verification_error": str(exc)}
                await _emit_migration_update(session, migration)
                return
            logger.exception(
                "Publication of migration %s requires reconciliation", migration.migration_id
            )
            status_json = dict(status_json)
            status_json.update(success=False, reconciliation_required=True, error=str(exc))
            migration.job_status = status_json
            migration.complete = False
            migration.completion_date = None
            success = False
        if success:
            if destination_storage is None:
                raise ValueError("Destination storage disappeared during publication")
            await _create_destination_tree(
                session, migration, source_item, destination_storage, source_items, source_edges
            )
            migration.complete = True
            migration.completion_date = datetime.now()
    if not success:
        await _cleanup_partial_destination(session, migration, rclone)
        await _resolve_failed_reservation(session, migration)
    if migration.complete and success:
        await session.flush()
        await session.execute(
            delete(MigrationSnapshotEdge).where(
                MigrationSnapshotEdge.migration_id == migration.migration_id
            )
        )
        await session.execute(
            delete(MigrationSnapshotItem).where(
                MigrationSnapshotItem.migration_id == migration.migration_id
            )
        )
    await _emit_migration_update(session, migration)


def _dispatchable_migrations(worker_id: str):
    """Select queued copies and this worker's jobs, excluding uncertain outcomes."""
    return and_(
        Migration.complete.is_(False),
        Migration.job_status["reconciliation_required"].as_boolean().is_not(True),
        or_(
            and_(Migration.job_id.is_(None), Migration.execution_id.is_(None)),
            and_(Migration.job_id.is_not(None), Migration.host_id == worker_id),
            and_(
                Migration.job_id.is_not(None),
                Migration.host_id.is_(None),
                Migration.execution_id.is_(None),
            ),
        ),
    )


async def _migration_ids(session_factory, worker_id: str, after_id: int = 0) -> list[int]:
    """Find queued migrations and active jobs owned by this worker."""
    async with session_factory() as session:
        result = await session.scalars(
            select(Migration.migration_id)
            .where(_dispatchable_migrations(worker_id), Migration.migration_id > after_id)
            .order_by(Migration.migration_id)
            .limit(_BATCH_SIZE)
        )
        return list(result.all())


def _has_matching_publication_receipt(migration: Migration, status: dict) -> bool:
    """Identify durable publication evidence that can be verified without a new move."""
    worker_state = status.get("_dlm_worker")
    receipt = worker_state.get("publication_receipt") if isinstance(worker_state, dict) else None
    if not isinstance(worker_state, dict) or not isinstance(receipt, dict):
        return False
    matches = (
        status.get("finished") is True
        and status.get("success") is True
        and status.get("reconciliation_required") is not True
        and migration.job_id is not None
        and migration.execution_id is not None
        and worker_state.get("publication_pending") is True
        and isinstance(worker_state.get("staging_path"), str)
        and receipt.get("execution_id") == str(migration.execution_id)
        and receipt.get("staging_path") == worker_state["staging_path"]
        and receipt.get("destination_path") == migration.destination_path
    )
    if not matches:
        return False
    if "version" not in receipt:
        return isinstance(receipt.get("identity"), dict)
    return (
        receipt.get("version") in {1, 2}
        and migration.destination_uid is not None
        and receipt.get("destination_uid") == str(migration.destination_uid)
        and receipt.get("source_uid") == str(migration.uid)
    )


async def _recover_owned_migrations(
    session_factory,
    rclone: Rclone,
    worker_id: str,
    *,
    lease: _WorkerLease | None = None,
) -> int:
    """Recover completed publications and quarantine jobs whose previous worker may operate."""
    del rclone
    async with session_factory() as session:
        async with session.begin():
            migrations = (
                await session.scalars(
                    select(Migration)
                    .where(
                        Migration.complete.is_(False),
                        Migration.host_id == worker_id,
                    )
                    .order_by(Migration.date)
                    .with_for_update()
                )
            ).all()
            for migration in migrations:
                status = dict(migration.job_status or {})
                if _has_matching_publication_receipt(migration, status):
                    worker_state = dict(status["_dlm_worker"])
                    receipt = worker_state["publication_receipt"]
                    if (
                        "version" not in receipt
                        or worker_state.get("publication_submission_pending") is True
                        or worker_state.get("publication_job_id") is not None
                    ):
                        worker_state["publication_recovery_pending"] = True
                        status["_dlm_worker"] = worker_state
                        migration.job_status = status
                    continue
                worker_state = status.get("_dlm_worker", {})
                if (
                    status.get("finished") is True
                    and status.get("success") is True
                    and status.get("reconciliation_required") is not True
                    and isinstance(worker_state, dict)
                ):
                    if (
                        worker_state.get("publication_pending") is True
                        and worker_state.get("publication_receipt") is None
                    ):
                        continue
                if migration.execution_id is not None:
                    status["previous_execution_id"] = str(migration.execution_id)
                    migration.execution_id = uuid.uuid4()
                status["reconciliation_required"] = True
                status["error"] = (
                    "Worker restarted with an unfinished job; stop any old worker and "
                    "inspect its destination before manually reconciling this migration"
                )
                migration.job_status = status
            if lease is not None:
                await lease.ensure_active()
            return len(migrations)


async def _reconcile_orphaned_migrations(
    session_factory, lease: _WorkerLease, worker_id: str
) -> int:
    """Fence vanished owners and recover only provably isolated executions."""
    async with session_factory() as session:
        async with session.begin():
            eligible = (
                Migration.complete.is_(False),
                or_(
                    Migration.host_id.is_(None),
                    Migration.host_id != worker_id,
                    Migration.job_status["reconciliation_required"].as_boolean().is_(True),
                ),
                or_(Migration.job_id.is_not(None), Migration.execution_id.is_not(None)),
                ~select(DataItem.UID)
                .where(
                    DataItem.UID == Migration.destination_uid,
                    DataItem.item_state == ItemState.IRRECONCILABLE,
                )
                .exists(),
            )
            owner_ids = (
                await session.scalars(
                    select(Migration.host_id)
                    .where(*eligible)
                    .distinct()
                    .order_by(Migration.host_id)
                )
            ).all()
            reconciled = 0
            for owner_id in owner_ids:
                if (
                    owner_id is not None
                    and owner_id != worker_id
                    and await lease.owner_is_live(owner_id)
                ):
                    continue
                owner_filter = (
                    Migration.host_id.is_(None)
                    if owner_id is None
                    else Migration.host_id == owner_id
                )
                migrations = (
                    await session.scalars(
                        select(Migration)
                        .where(*eligible, owner_filter)
                        .order_by(Migration.date)
                        .limit(_BATCH_SIZE)
                        .with_for_update(skip_locked=True)
                    )
                ).all()
                for migration in migrations:
                    if migration.host_id != owner_id:
                        continue
                    if await _recover_interrupted_migration(session, migration, worker_id):
                        reconciled += 1
            await lease.ensure_active()
            return reconciled


async def _recover_interrupted_migration(  # pylint: disable=too-many-branches
    session: AsyncSession, migration: Migration, worker_id: str
) -> bool:
    """Recover a copy into a new stage, or verify a possibly published payload."""
    destination = await session.scalar(
        select(DataItem).where(DataItem.UID == migration.destination_uid).with_for_update()
    )
    if destination is not None and destination.item_state == ItemState.IRRECONCILABLE:
        return False
    status = dict(migration.job_status or {})
    worker_state = status.get("_dlm_worker")
    try:
        if not isinstance(worker_state, dict) or worker_state.get("snapshot_ready") is not True:
            raise ValueError("Interrupted migration has no proven source snapshot")
        if (
            destination is None
            or destination.UID == migration.uid
            or destination.storage_id != migration.destination_storage_id
            or destination.item_state not in {ItemState.CONSTRUCTING, ItemState.INITIALISED}
        ):
            raise ValueError("Interrupted migration has no proven destination and source snapshot")
        if migration.execution_id is None:
            raise ValueError("Interrupted migration has no fenced execution ID")
        _owned_staging_path(migration, worker_state)
        await _validated_source_snapshot(session, migration)
        publication_started = (
            any(
                worker_state.get(field) is not None
                for field in ("publication_execution_id", "publication_job_id")
            )
            or worker_state.get("publication_submission_pending") is True
        )
        receipt = worker_state.get("publication_receipt")
        if publication_started or receipt is not None or status.get("success") is True:
            if (
                status.get("finished") is not True
                or status.get("success") is not True
                or migration.job_id is None
            ):
                raise ValueError("Publication has no recorded successful copy")
        if publication_started:
            if not isinstance(receipt, dict):
                raise ValueError("Interrupted publication has no ownership receipt")
            worker_state = {**worker_state, "publication_recovery_pending": True}
        elif receipt is not None or status.get("success") is True:
            worker_state = {**worker_state, "publication_pending": True}
        else:
            retry_count = worker_state.get("retry_count", 0)
            if (
                not isinstance(retry_count, int)
                or isinstance(retry_count, bool)
                or not 0 <= retry_count < _MAX_COPY_ATTEMPTS
            ):
                raise ValueError("Interrupted migration has an invalid attempt count")
            failed = status.get("finished") is True and status.get("success") is False
            retryable = _retryable_copy_failure(status, migration.job_stats) if failed else True
            if retry_count >= _MAX_COPY_ATTEMPTS - 1 or retryable is False:
                await _finish_migration(
                    session,
                    migration,
                    None,
                    {
                        **status,
                        "finished": True,
                        "success": False,
                        "reconciliation_required": False,
                        "error": (
                            "Interrupted copy exhausted its five attempts"
                            if retry_count >= _MAX_COPY_ATTEMPTS - 1
                            else status.get("error") or "Copy failed permanently before restart"
                        ),
                    },
                    migration.job_stats,
                    success=False,
                )
                return True
            if retryable is None:
                raise ValueError("Interrupted copy failure has no retry classification")
            delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * 2**retry_count)
            worker_state = {
                **worker_state,
                "retry_count": retry_count + 1,
                "retry_after": (_utc_now() + timedelta(seconds=delay)).isoformat(),
            }
            status = {
                "finished": False,
                "previous_execution_id": str(migration.execution_id),
            }
            migration.execution_id = None
            migration.job_id = None
        destination.item_state = ItemState.CONSTRUCTING
        migration.host_id = worker_id
        status.pop("error", None)
        migration.job_status = {
            **status,
            "reconciliation_required": False,
            "_dlm_worker": worker_state,
        }
        await _emit_migration_update(session, migration)
        return True
    except (TypeError, ValueError) as exc:
        await _require_reconciliation(session, migration, status, str(exc))
        migration.host_id = worker_id
        return True


def _retryable_copy_failure(status: dict, stats: dict | None) -> bool | None:
    """Classify transfer failures without guessing when statistics are unavailable."""
    if not isinstance(stats, dict) or not isinstance(stats.get("retryError"), bool):
        return None
    return stats.get("fatalError") is not True and (
        stats["retryError"]
        or "connect: connection refused" in str(status.get("error", "")).lower()
    )


# pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-return-statements
async def _handle_remote_failure(
    session: AsyncSession,
    migration: Migration,
    rclone: Rclone,
    worker_id: str,
    migration_id: int,
    status_json: dict,
    stats_json: dict | None,
    worker_state: dict,
) -> bool | _JobSubmission:
    """Classify a finished remote failure and either schedule or finish it."""
    retry_count = worker_state.get("retry_count", 0)
    retryable = _retryable_copy_failure(status_json, stats_json)
    if retry_count >= _MAX_COPY_ATTEMPTS - 1:
        status_json["error"] = (
            "Remote copy failed after five attempts: "
            f"{status_json.get('error') or 'Rclone reported failure'}"
        )
        logger.error("Migration %s exhausted its remote copy attempts", migration_id)
    elif retryable is None:
        status_json = {
            **status_json,
            "reconciliation_required": True,
            "error": (
                "Rclone failure cannot be classified for retry: "
                f"{status_json.get('error') or 'statistics unavailable'}"
            ),
            "_dlm_worker": worker_state,
        }
        logger.error("Migration %s has an unclassified remote failure", migration_id)
        await _require_reconciliation(session, migration, status_json, status_json["error"])
        return True
    elif retryable is False:
        logger.error("Migration %s encountered a non-retryable remote failure", migration_id)
    else:
        retry_after = worker_state.get("retry_after")
        if retry_after is None:
            delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * 2**retry_count)
            retry_time = _utc_now() + timedelta(seconds=delay * random.uniform(0.5, 1.0))
            worker_state = {**worker_state, "retry_after": retry_time.isoformat()}
            status_json["_dlm_worker"] = worker_state
            migration.job_status = status_json
            return True
        try:
            retry_time = datetime.fromisoformat(retry_after)
            if retry_time.tzinfo is None:
                raise ValueError("retry deadline has no timezone")
        except (TypeError, ValueError) as exc:
            status_json = {
                **status_json,
                "reconciliation_required": True,
                "error": f"Invalid persisted retry deadline: {exc}",
                "_dlm_worker": worker_state,
            }
            logger.error("Migration %s has an invalid retry deadline", migration_id)
            await _require_reconciliation(session, migration, status_json, status_json["error"])
            return True
        if _utc_now() < retry_time:
            status_json["_dlm_worker"] = worker_state
            migration.job_status = status_json
            migration.host_id = worker_id
            return True
        worker_state = {key: value for key, value in worker_state.items() if key != "retry_after"}
        submission = await _prepare_remote_retry(
            session, migration, rclone, worker_id, worker_state
        )
        if submission is not None:
            return submission
        if migration.job_status.get("reconciliation_required"):
            return True

    status_json["_dlm_worker"] = worker_state
    await _finish_migration(session, migration, rclone, status_json, stats_json, success=False)
    return True


def _is_unknown_rclone_job(exc: RcloneException) -> bool:
    """Recognize only Rclone's explicit unknown-job response as non-retryable."""
    message = str(exc).lower()
    return "job" in message and "not found" in message


async def _dispatch_publication(
    session: AsyncSession,
    migration: Migration,
    rclone: Rclone,
    migration_id: int,
    status_json: dict,
    stats_json: dict | None,
    worker_state: dict,
) -> bool | _JobSubmission:
    """Submit or poll a publication without blocking polling of other Rclone jobs."""
    receipt = worker_state.get("publication_receipt")
    if (
        worker_state.get("publication_recovery_pending") is True
        or worker_state.get("publication_submission_pending") is True
    ):
        await _finish_migration(session, migration, rclone, status_json, stats_json, success=True)
        return True

    if receipt is None:
        await _finish_migration(session, migration, rclone, status_json, stats_json, success=True)
        status_json = migration.job_status
        worker_state = status_json.get("_dlm_worker", {})
        if (
            status_json.get("reconciliation_required") is True
            or not isinstance(worker_state, dict)
            or worker_state.get("publication_receipt") is None
        ):
            return True
        receipt = worker_state["publication_receipt"]

    source_item = await _lock_source_item(session, migration)
    destination_path = migration.destination_path or (
        source_item.uri if source_item is not None else ""
    )
    staging_path = worker_state.get("staging_path")
    if (
        source_item is None
        or not isinstance(receipt, dict)
        or not isinstance(staging_path, str)
        or not _validate_publication_receipt(
            receipt, migration, source_item, destination_path, staging_path
        )
    ):
        await _finish_migration(session, migration, rclone, status_json, stats_json, success=True)
        return True

    publication_job_id = worker_state.get("publication_job_id")
    publication_execution_id = worker_state.get("publication_execution_id")
    if publication_job_id is None:
        destination_storage = await session.scalar(
            select(Storage).where(Storage.storage_id == migration.destination_storage_id)
        )
        if destination_storage is None:
            await _finish_migration(
                session, migration, rclone, status_json, stats_json, success=True
            )
            return True
        destination_config_row = await _load_destination_config(session, migration)
        publication_execution_id = uuid.uuid4()
        worker_state = {
            **worker_state,
            "publication_execution_id": str(publication_execution_id),
            "publication_submission_pending": True,
        }
        migration.job_status = {**status_json, "_dlm_worker": worker_state}
        return _JobSubmission(
            kind="publication",
            execution_id=publication_execution_id,
            arguments=(
                destination_config_row.config,
                destination_storage.root_directory or "/",
                destination_path,
                staging_path,
                source_item.item_type,
                str(publication_execution_id),
            ),
        )

    if (
        not isinstance(publication_job_id, int)
        or isinstance(publication_job_id, bool)
        or not isinstance(publication_execution_id, str)
    ):
        await _finish_migration(session, migration, rclone, status_json, stats_json, success=True)
        return True
    try:
        publication_status = await asyncio.to_thread(
            rclone.rpc, "job/status", jobid=publication_job_id
        )
        if not isinstance(publication_status.get("finished"), bool):
            raise ValueError(f"Rclone job {publication_job_id} returned an invalid status")
    except RcloneException as exc:
        if _is_unknown_rclone_job(exc):
            logger.warning(
                "Publication job %s for migration %s is no longer known; verifying its payload",
                publication_job_id,
                migration_id,
            )
            await _finish_migration(
                session, migration, rclone, status_json, stats_json, success=True
            )
            return True
        logger.exception("Failed to poll publication job %s", publication_job_id)
        return False
    except (OSError, RuntimeError, TypeError, ValueError):
        logger.exception("Failed to poll publication job %s", publication_job_id)
        return False

    worker_state = {**worker_state, "publication_status": publication_status}
    migration.job_status = {**status_json, "_dlm_worker": worker_state}
    if publication_status["finished"]:
        await _finish_migration(
            session, migration, rclone, migration.job_status, stats_json, success=True
        )
    return True


async def _dispatch_active_job(
    session: AsyncSession,
    migration: Migration,
    rclone: Rclone,
    worker_id: str,
    migration_id: int,
) -> bool | _JobSubmission:
    """Poll a claimed job, retry it when allowed, or persist its terminal state."""
    if migration.execution_id is None:
        await _finish_migration(
            session,
            migration,
            rclone,
            {
                "finished": True,
                "success": False,
                "error": "Rclone job has no execution ID",
            },
            None,
            success=False,
        )
        return True

    stored_status = migration.job_status or {}
    worker_state = stored_status.get("_dlm_worker", {})
    if not isinstance(worker_state, dict):
        worker_state = {}
    if (
        stored_status.get("finished") is True
        and stored_status.get("success") is True
        and worker_state.get("publication_pending") is True
    ):
        return await _dispatch_publication(
            session,
            migration,
            rclone,
            migration_id,
            stored_status,
            migration.job_stats,
            worker_state,
        )
    if stored_status.get("finished") is True:
        status_json, stats_json = stored_status, migration.job_stats
    else:
        try:
            status_json, stats_json = await asyncio.to_thread(
                _poll_rclone_job,
                rclone,
                migration.job_id,
                str(migration.execution_id),
            )
        except RcloneException as exc:
            if _is_unknown_rclone_job(exc):
                status_json = {
                    **stored_status,
                    "reconciliation_required": True,
                    "error": (
                        f"Rclone no longer knows job {migration.job_id}; the payload must "
                        "be inspected and manually reconciled."
                    ),
                    "_dlm_worker": worker_state,
                }
                await _recover_interrupted_migration(session, migration, worker_id)
                return True
            logger.exception(
                "Failed to poll Rclone job %s for migration %s",
                migration.job_id,
                migration_id,
            )
            return False
        except (OSError, RuntimeError, TypeError, ValueError):
            logger.exception(
                "Failed to poll Rclone job %s for migration %s",
                migration.job_id,
                migration_id,
            )
            return False

    migration.job_status = status_json
    migration.job_stats = stats_json
    if not status_json["finished"]:
        status_json["_dlm_worker"] = worker_state
        migration.job_status = status_json
        return True
    if (
        status_json.get("success") is True
        and isinstance(worker_state, dict)
        and worker_state.get("publication_pending") is not True
    ):
        # Commit intent in this iteration before the next one touches destination data.
        worker_state = {**worker_state, "publication_pending": True}
        status_json["_dlm_worker"] = worker_state
        migration.job_status = status_json
        return True
    if (
        status_json.get("success") is not True
        and isinstance(worker_state, dict)
        and worker_state.get("retry_enabled", worker_state.get("s3_retry_enabled")) is True
    ):
        return await _handle_remote_failure(
            session,
            migration,
            rclone,
            worker_id,
            migration_id,
            status_json,
            stats_json,
            worker_state,
        )

    status_json["_dlm_worker"] = worker_state
    await _finish_migration(
        session,
        migration,
        rclone,
        status_json,
        stats_json,
        success=status_json.get("success") is True,
    )
    return True


async def _dispatch_migration(
    session_factory,
    migration_id: int,
    rclone: Rclone,
    worker_id: str,
    *,
    lease: _WorkerLease | None = None,
) -> bool:
    """Submit queued migrations and poll Rclone jobs owned by this worker."""
    if lease is not None:
        await lease.ensure_active()
    async with session_factory() as session:
        async with session.begin():
            # Locking with skip_locked lets another worker claim a different migration
            # instead of blocking behind this one.
            migration = await session.scalar(
                select(Migration)
                .where(
                    Migration.migration_id == migration_id,
                    _dispatchable_migrations(worker_id),
                )
                .with_for_update(skip_locked=True)
            )
            if migration is None:
                return False

            if (migration.job_status or {}).get("reconciliation_required"):
                return False

            if migration.job_id is not None and migration.host_id is None:
                migration.job_status = {
                    **(migration.job_status or {}),
                    "reconciliation_required": True,
                    "error": (
                        "Legacy Rclone daemon job has no worker owner. Stop the old daemon, "
                        "inspect its payload, and manually reconcile the migration."
                    ),
                }
                await _require_reconciliation(
                    session, migration, migration.job_status, migration.job_status["error"]
                )
                if lease is not None:
                    await lease.ensure_active()
                return True

            if migration.job_id is not None:
                active_result = await _dispatch_active_job(
                    session, migration, rclone, worker_id, migration_id
                )
                if isinstance(active_result, bool):
                    if lease is not None:
                        await lease.ensure_active()
                    return active_result
                submission = active_result
            else:
                submission = await _dispatch_queued_migration(
                    session, migration, rclone, worker_id
                )
            if lease is not None:
                await lease.ensure_active()

    if submission is not None:
        await _submit_claimed_job(
            session_factory, migration_id, rclone, worker_id, submission, lease=lease
        )
    return True


async def _queued_source_item(
    session: AsyncSession, migration: Migration, rclone: Rclone
) -> DataItem | None:
    """Load a queued source and handle states that cannot start a copy."""
    source_item = await _lock_source_item(session, migration)
    if source_item is None:
        worker_state = (migration.job_status or {}).get("_dlm_worker", {})
        if isinstance(worker_state, dict) and worker_state.get("staging_path"):
            migration.job_status = {
                **(migration.job_status or {}),
                "reconciliation_required": True,
                "error": "Source data item is missing after staging was prepared",
            }
            await _require_reconciliation(
                session, migration, migration.job_status, migration.job_status["error"]
            )
        else:
            await _finish_migration(
                session,
                migration,
                rclone,
                {"finished": True, "success": False, "error": "Source data item not found"},
                None,
                success=False,
            )
        return None

    worker_state = dict((migration.job_status or {}).get("_dlm_worker", {}))
    retry_after = worker_state.get("retry_after")
    if retry_after is not None:
        try:
            deadline = datetime.fromisoformat(retry_after)
            if deadline.tzinfo is None:
                raise ValueError("retry deadline has no timezone")
        except (TypeError, ValueError) as exc:
            await _require_reconciliation(
                session, migration, migration.job_status, f"Invalid retry deadline: {exc}"
            )
            return None
        if _utc_now() < deadline:
            return None
        worker_state.pop("retry_after")
    if worker_state.get("publication_pending") is True:
        await _finish_migration(
            session,
            migration,
            rclone,
            {"finished": True, "success": True, "_dlm_worker": worker_state},
            migration.job_stats,
            success=True,
        )
        return None
    return source_item


async def _dispatch_queued_migration(
    session: AsyncSession,
    migration: Migration,
    rclone: Rclone,
    worker_id: str,
) -> _JobSubmission | None:
    """Prepare a staged copy and persist an uncertain submission claim."""
    source_item = await _queued_source_item(session, migration, rclone)
    if source_item is None:
        return None
    worker_state = dict((migration.job_status or {}).get("_dlm_worker", {}))

    try:
        config_rows = await _load_copy_context(session, migration)
        _, source_config_row, destination_storage_row, destination_config_row = config_rows
        source_config_data = source_config_row.config
        destination_config_data = destination_config_row.config
        destination_path = migration.destination_path or source_item.uri or ""
        if not source_item.uri or not source_item.uri.strip():
            raise ValueError("Source URI is missing")
        if not destination_path or migration.destination_uid is None:
            raise ValueError("Destination path or UID missing")
    except ValueError as exc:
        if worker_state.get("staging_path") or worker_state.get("abandoned_staging_paths"):
            await _require_reconciliation(
                session,
                migration,
                {**(migration.job_status or {}), "_dlm_worker": worker_state},
                f"Unable to load migration configuration for retained staging: {exc}",
            )
            return None
        await _finish_migration(
            session,
            migration,
            rclone,
            {"finished": True, "success": False, "error": str(exc)},
            None,
            success=False,
        )
        return None

    try:
        _storage_remote_path(destination_storage_row.root_directory or "/", destination_path)
        if worker_state.get("staging_path") and not worker_state.get("snapshot_ready"):
            await _require_reconciliation(
                session,
                migration,
                migration.job_status or {},
                "Persisted staging path has no source snapshot",
            )
            return None
        if not worker_state.get("snapshot_ready"):
            await _capture_source_snapshot(session, migration)
            worker_state["snapshot_ready"] = True
        else:
            _owned_staging_path(migration, worker_state)
            await _validated_source_snapshot(session, migration)
        worker_state.update(
            destination_uid=str(migration.destination_uid),
            item_type=source_item.item_type,
            retry_enabled=_remote_retry_enabled(source_config_data, destination_config_data),
            retry_count=worker_state.get("retry_count", 0),
        )
        return _claim_staged_copy(migration, worker_id, source_item, config_rows, worker_state)
    except (OSError, RcloneException, RuntimeError, TypeError, ValueError) as exc:
        if worker_state.get("staging_path") or worker_state.get("abandoned_staging_paths"):
            await _require_reconciliation(
                session,
                migration,
                {**(migration.job_status or {}), "_dlm_worker": worker_state},
                f"Unable to validate retained migration staging: {exc}",
            )
            return None
        await _finish_migration(
            session,
            migration,
            rclone,
            {
                "finished": True,
                "success": False,
                "error": f"Unable to prepare migration staging: {exc}",
                "_dlm_worker": worker_state,
            },
            None,
            success=False,
        )
        return None


async def _submit_claimed_job(  # pylint: disable=too-many-branches,too-many-statements
    session_factory,
    migration_id: int,
    rclone: Rclone,
    worker_id: str,
    submission: _JobSubmission,
    *,
    lease: _WorkerLease | None = None,
) -> None:
    """Submit a committed copy or publication claim and persist its result."""
    if lease is not None:
        await lease.ensure_active()
    operation = "publication" if submission.kind == "publication" else "migration"
    preparation_failed = False
    try:
        if submission.kind == "publication":
            job_id, command = await asyncio.to_thread(
                _publish_staged, rclone, *submission.arguments
            )
        else:
            job_id, command = await asyncio.to_thread(
                _execute_rclone_copy, rclone, *submission.arguments
            )
    except WorkerLeaseLost:
        raise
    except (RcloneException, OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.exception("Failed to submit %s %s to Rclone", operation, migration_id)
        preparation_failed = isinstance(exc, _CopyPreparationError) and not (
            isinstance(exc.__cause__, RcloneException) and _transient_rpc_error(exc.__cause__)
        )
        job_id = None
        command = None
        submission_error = str(exc)
    else:
        submission_error = None

    if lease is not None:
        await lease.ensure_active()
    async with session_factory() as session:
        async with session.begin():
            claim = select(Migration).where(
                Migration.migration_id == migration_id,
                Migration.complete.is_(False),
                Migration.host_id == worker_id,
            )
            if submission.kind == "copy":
                claim = claim.where(
                    Migration.execution_id == submission.execution_id,
                    Migration.job_id.is_(None),
                )
            migration = await session.scalar(claim.with_for_update())
            if migration is None:
                logger.error("%s claim for migration %s changed", operation, migration_id)
                return
            if submission.kind == "publication":
                status = dict(migration.job_status or {})
                worker_state = dict(status.get("_dlm_worker", {}))
                if worker_state.get("publication_execution_id") != str(submission.execution_id):
                    logger.error("Publication claim for migration %s changed", migration_id)
                    return
                worker_state.pop("publication_submission_pending", None)
                if submission_error is not None:
                    worker_state["publication_recovery_pending"] = True
                    worker_state["publication_submission_error"] = submission_error
                else:
                    worker_state["publication_job_id"] = job_id
                    worker_state["publication_command"] = command
                status["_dlm_worker"] = worker_state
                migration.job_status = status
            else:
                worker_state = (migration.job_status or {}).get("_dlm_worker", {})
                if preparation_failed:
                    await _finish_migration(
                        session,
                        migration,
                        rclone,
                        {
                            "finished": True,
                            "success": False,
                            "error": f"Copy preparation failed: {submission_error}",
                            "_dlm_worker": worker_state,
                        },
                        None,
                        success=False,
                    )
                elif submission_error is not None:
                    migration.job_status = {
                        "finished": False,
                        "reconciliation_required": True,
                        "error": f"Rclone submission outcome is uncertain: {submission_error}",
                        "_dlm_worker": worker_state,
                    }
                else:
                    migration.job_id = job_id
                    migration.command = command
                    migration.job_status = {"finished": False, "_dlm_worker": worker_state}
            if lease is not None:
                await lease.ensure_active()


async def _run_worker_iteration(
    session_factory,
    rclone: Rclone,
    worker_id: str,
    after_id: int,
    *,
    lease: _WorkerLease | None = None,
) -> int:
    """Submit or poll a batch, rotating through migrations to avoid starvation."""
    migration_ids = await _migration_ids(session_factory, worker_id, after_id)
    if not migration_ids and after_id:
        migration_ids = await _migration_ids(session_factory, worker_id)

    async def dispatch(migration_id: int) -> None:
        try:
            if lease is None:
                await _dispatch_migration(session_factory, migration_id, rclone, worker_id)
            else:
                await _dispatch_migration(
                    session_factory, migration_id, rclone, worker_id, lease=lease
                )
        except WorkerLeaseLost:
            raise
        except (
            SQLAlchemyError,
            OSError,
            RcloneException,
            KeyError,
            TypeError,
            ValueError,
            RuntimeError,
        ):
            logger.exception("Failed to process migration %s", migration_id)

    await asyncio.gather(*(dispatch(migration_id) for migration_id in migration_ids))
    return migration_ids[-1] if migration_ids else 0


async def run_worker() -> None:
    """Run the Rclone migration worker until shutdown."""
    poll_interval = int(
        os.getenv(
            "DLM_RCLONE_WORKER_POLL_INTERVAL",
            "10",
        )
    )
    worker_name = os.getenv("DLM_RCLONE_WORKER_ID", socket.gethostname())
    rclone = Rclone()
    engine = create_async_engine(
        _migration_database_url(),
        future=True,
        pool_pre_ping=True,
        connect_args={"server_settings": {"application_name": RCLONE_WORKER_APPLICATION_NAME}},
    )
    session_factory = sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
        future=True,
    )
    logger.info("Starting Rclone migration worker %s", worker_name)
    lease = None
    last_migration_id = 0
    try:
        lease = await _WorkerLease.acquire(engine, worker_name)
        worker_id = lease.owner_id
        logger.info("Rclone worker acquired generation lease %s", worker_id)
        while True:
            try:
                await lease.ensure_active()
                orphaned_count = await _reconcile_orphaned_migrations(
                    session_factory, lease, worker_id
                )
                if orphaned_count:
                    logger.warning(
                        "Recovered or quarantined %s interrupted migrations",
                        orphaned_count,
                    )
                last_migration_id = await _run_worker_iteration(
                    session_factory, rclone, worker_id, last_migration_id, lease=lease
                )
            except WorkerLeaseLost:
                logger.exception("Rclone worker lost its database lease; stopping")
                break
            except (
                SQLAlchemyError,
                OSError,
                RcloneException,
                KeyError,
                TypeError,
                ValueError,
                RuntimeError,
            ):
                logger.exception("Unexpected migration worker failure")
            await asyncio.sleep(poll_interval)
    finally:
        try:
            if lease is not None:
                await lease.close()
        finally:
            try:
                await engine.dispose()
            finally:
                rclone.close()


def main() -> None:
    """Run the Rclone migration worker entry point."""
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
