"""Tests for migration worker publication and durable submission."""

# pylint: disable=protected-access

import uuid
from copy import deepcopy
from types import SimpleNamespace

import pytest

from ska_dlm import embedded_rclone
from ska_dlm.dlm_db import DataItem
from ska_dlm.dlm_migration import rclone_worker
from ska_dlm.dlm_migration.rclone_worker import _dispatch_migration


class _Transaction:
    """Minimal async transaction context manager."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return False


@pytest.mark.asyncio
async def test_successful_job_persists_publication_pending_before_preparing_receipt(monkeypatch):
    """A completed copy commits its publication phase before touching the destination."""
    worker_state = {
        "staging_path": "/destination/file.stage",
        "source_fingerprint": "source-digest",
        "s3_retry_enabled": False,
    }
    migration = SimpleNamespace(
        migration_id=1,
        job_id=27,
        host_id="worker-1",
        execution_id=uuid.uuid4(),
        job_status={"finished": False, "_dlm_worker": worker_state},
        job_stats=None,
        complete=False,
    )
    finished = []
    committed_status = deepcopy(migration.job_status)

    class CommittingTransaction(_Transaction):  # pylint: disable=too-few-public-methods
        """Expose a transaction's writes to later sessions only after commit."""

        def __init__(self, session):
            self.session = session

        async def __aexit__(self, exc_type, *_exc_info):
            if exc_type is None:
                committed_status.clear()
                committed_status.update(deepcopy(self.session.migration.job_status))
            return False

    class Session:
        """Provide the transaction and migration lookup used by publication."""

        def __init__(self):
            self.migration = SimpleNamespace(
                migration_id=migration.migration_id,
                job_id=migration.job_id,
                host_id=migration.host_id,
                execution_id=migration.execution_id,
                job_status=deepcopy(committed_status),
                job_stats=migration.job_stats,
                complete=migration.complete,
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Return a fake database transaction."""
            return CommittingTransaction(self)

        async def scalar(self, _statement):
            """Return the migration record."""
            return self.migration

    async def finish(*_args, **_kwargs):
        finished.append(True)

    monkeypatch.setattr(
        rclone_worker,
        "_poll_rclone_job",
        lambda *_args: ({"finished": True, "success": True}, {"bytes": 7}),
    )
    monkeypatch.setattr(rclone_worker, "_finish_migration", finish)
    assert await _dispatch_migration(Session, 1, object(), "worker-1")
    assert committed_status["_dlm_worker"]["publication_pending"] is True
    assert not finished

    assert await _dispatch_migration(Session, 1, object(), "worker-1")
    assert finished == [True]


@pytest.mark.asyncio
async def test_publication_receipt_is_prepared_before_any_move(monkeypatch):
    """The committed receipt records owned staging and an absent destination."""
    source = DataItem(UID=uuid.uuid4(), uri="/source", item_type="container")
    destination_uid = uuid.uuid4()
    migration = SimpleNamespace(
        execution_id=uuid.uuid4(),
        destination_uid=destination_uid,
        destination_path="/destination",
        job_status=None,
        complete=True,
        completion_date=None,
    )
    storage = SimpleNamespace(root_directory="/")
    config = SimpleNamespace(config={"name": "destination", "type": "s3", "parameters": {}})
    calls = []

    class Rclone:  # pylint: disable=too-few-public-methods
        """Return an absent final destination and record RPCs."""

        def rpc(self, method, **parameters):
            """Record the call and report an absent destination."""
            calls.append((method, parameters))
            return {"item": None} if method == "operations/stat" else {}

    def verify(*_args):
        calls.append(("verify_staging_tree", {}))

    monkeypatch.setattr(rclone_worker, "_verify_staging_tree", verify)
    worker_state = {
        "publication_pending": True,
        "staging_path": rclone_worker._migration_stage_path("/destination", destination_uid),
    }
    status = {"finished": True, "success": True, "_dlm_worker": worker_state}

    await rclone_worker._prepare_publication_receipt(
        migration,
        Rclone(),
        status,
        source,
        {source.UID: source},
        storage,
        config,
        worker_state,
    )

    receipt = migration.job_status["_dlm_worker"]["publication_receipt"]
    assert receipt["destination_uid"] == str(destination_uid)
    assert receipt["source_uid"] == str(source.UID)
    assert receipt["staging_path"] == worker_state["staging_path"]
    assert migration.complete is False
    assert [method for method, _ in calls] == [
        "verify_staging_tree",
        "config/create",
        "operations/stat",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_ready", [True, False])
async def test_publication_claim_submits_move_asynchronously(  # pylint: disable=too-many-locals
    monkeypatch,
    receipt_ready,
):
    """A committed publication claim launches an Rclone job instead of blocking."""
    source_uid = uuid.uuid4()
    destination_uid = uuid.uuid4()
    execution_id = uuid.uuid4()
    stage = rclone_worker._migration_stage_path("/destination", destination_uid)
    source = DataItem(UID=source_uid, uri="/source", item_type="file")
    migration = SimpleNamespace(
        migration_id=1,
        complete=False,
        host_id="worker-1",
        execution_id=execution_id,
        uid=source_uid,
        destination_uid=destination_uid,
        destination_path="/destination",
        destination_storage_id=uuid.uuid4(),
        job_status={
            "finished": True,
            "success": True,
            "_dlm_worker": {
                "publication_pending": True,
                "staging_path": stage,
                "publication_receipt": {
                    "version": 1,
                    "execution_id": str(execution_id),
                    "destination_uid": str(destination_uid),
                    "source_uid": str(source_uid),
                    "item_type": "file",
                    "destination_path": "/destination",
                    "staging_path": stage,
                    "stage_identity": None,
                },
            },
        },
    )
    storage = SimpleNamespace(root_directory="/")
    config = SimpleNamespace(config={"name": "destination", "type": "sftp", "parameters": {}})

    class Session:  # pylint: disable=too-few-public-methods
        """Return destination storage for a publication claim."""

        async def scalar(self, _statement):
            """Return destination storage for the claim."""
            return storage

    class PublicationSession:
        """Return the migration while persisting a submitted job ID."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Start a fake transaction."""
            return _Transaction()

        async def scalar(self, _statement):
            """Return the migration with its committed claim."""
            return migration

    async def load_destination_config(*_args):
        return config

    async def return_source(*_args):
        return source

    monkeypatch.setattr(rclone_worker, "_lock_source_item", return_source)
    monkeypatch.setattr(rclone_worker, "_load_destination_config", load_destination_config)
    monkeypatch.setattr(rclone_worker, "_publish_staged", lambda *_args: (42, "sync/move async"))

    receipt = migration.job_status["_dlm_worker"]["publication_receipt"]
    prepared = []

    async def prepare_receipt(_session, item, _rclone, status, _stats, *, success):
        assert success is True
        prepared.append(True)
        item.job_status = {
            **status,
            "_dlm_worker": {**status["_dlm_worker"], "publication_receipt": receipt},
        }

    if not receipt_ready:
        migration.job_status["_dlm_worker"].pop("publication_receipt")
        monkeypatch.setattr(rclone_worker, "_finish_migration", prepare_receipt)

    claim = await rclone_worker._dispatch_publication(
        Session(),
        migration,
        object(),
        migration.migration_id,
        migration.job_status,
        None,
        migration.job_status["_dlm_worker"],
    )
    assert isinstance(claim, rclone_worker._JobSubmission)
    assert claim.kind == "publication"
    worker_state = migration.job_status["_dlm_worker"]
    assert worker_state["publication_submission_pending"] is True
    assert claim.arguments[-1] == str(claim.execution_id)
    assert prepared == ([] if receipt_ready else [True])

    def session_factory():
        return PublicationSession()

    await rclone_worker._submit_claimed_job(
        session_factory,
        migration.migration_id,
        object(),
        "worker-1",
        claim,
    )

    assert migration.job_status["_dlm_worker"]["publication_job_id"] == 42
    assert "publication_submission_pending" not in migration.job_status["_dlm_worker"]


@pytest.mark.asyncio
async def test_failed_receipt_preparation_does_not_claim_publication(monkeypatch):
    """A receipt validation failure stops before preparing a move claim."""
    migration = SimpleNamespace(job_status={"finished": True, "success": True})
    worker_state = {}

    async def fail_receipt(_session, item, _rclone, status, _stats, *, success):
        assert success is True
        item.job_status = {
            **status,
            "reconciliation_required": True,
            "error": "Source data-item tree changed after the copy was started",
            "_dlm_worker": worker_state,
        }

    monkeypatch.setattr(rclone_worker, "_finish_migration", fail_receipt)
    result = await rclone_worker._dispatch_publication(
        None, migration, None, 1, migration.job_status, None, worker_state
    )
    assert result is True
    assert migration.job_status["reconciliation_required"] is True


@pytest.mark.asyncio
async def test_transient_publication_verification_is_retried(monkeypatch):
    """A transport outage during verification leaves construction recoverable."""
    source = DataItem(UID=uuid.uuid4(), uri="/source", item_type="file")
    migration = SimpleNamespace(
        migration_id=1,
        destination_storage_id=uuid.uuid4(),
        destination_uid=uuid.uuid4(),
        uid=source.UID,
        execution_id=uuid.uuid4(),
        destination_path="/destination",
        job_status=None,
        job_stats=None,
        complete=False,
        completion_date=None,
    )
    storage = SimpleNamespace(root_directory="/")
    config = SimpleNamespace(config={"name": "remote", "type": "sftp", "parameters": {}})
    events = []

    class Session:
        """Return the destination storage."""

        async def scalar(self, _statement):
            """Return the destination storage."""
            return storage

        async def flush(self):
            """Flush the completed migration."""

        async def execute(self, _statement):
            """Accept completed snapshot cleanup."""

    async def lock_source(*_args):
        return source

    async def load_destination_config(*_args):
        return config

    async def validate_snapshot(*_args):
        return {source.UID: source}, []

    async def add_event(**kwargs):
        events.append(kwargs)

    def fail_staging_verification(*_args):
        raise embedded_rclone.RcloneException(
            {"error": "connection lost during verification"}, 500
        )

    monkeypatch.setattr(rclone_worker, "_lock_source_item", lock_source)
    monkeypatch.setattr(rclone_worker, "_load_destination_config", load_destination_config)
    monkeypatch.setattr(rclone_worker, "_validated_source_snapshot", validate_snapshot)
    monkeypatch.setattr(rclone_worker, "_verify_staging_tree", lambda *_args: None)
    monkeypatch.setattr(rclone_worker, "_verify_staging_tree", fail_staging_verification)
    monkeypatch.setattr(rclone_worker, "add_outbox_event", add_event)
    monkeypatch.setattr(rclone_worker, "_migration_to_dict", lambda item: dict(item.job_status))
    status = {
        "finished": True,
        "success": True,
        "_dlm_worker": {
            "staging_path": rclone_worker._migration_stage_path(
                "/destination", migration.destination_uid
            ),
            "source_fingerprint": "digest",
            "source_tree_fingerprint": "tree",
        },
    }

    await rclone_worker._finish_migration(Session(), migration, None, status, None, success=True)

    assert migration.complete is False
    assert migration.completion_date is None
    assert migration.job_status["success"] is True
    assert not migration.job_status.get("reconciliation_required")
    assert "connection lost during verification" in migration.job_status["verification_error"]
    assert len(events) == 1


@pytest.mark.asyncio
async def test_committed_publication_receipt_verifies_payload_before_creating_tree(  # pylint: disable=too-many-locals
    monkeypatch,
):
    """A receipt can finalize an already moved payload without moving it again."""
    source = DataItem(UID=uuid.uuid4(), uri="/source", item_type="container")
    destination_uid = uuid.uuid4()
    execution_id = uuid.uuid4()
    staging_path = rclone_worker._migration_stage_path("/destination", destination_uid)
    migration = SimpleNamespace(
        migration_id=1,
        destination_storage_id=uuid.uuid4(),
        destination_uid=destination_uid,
        uid=source.UID,
        execution_id=execution_id,
        destination_path="/destination",
        job_status=None,
        job_stats=None,
        complete=False,
        completion_date=None,
    )
    storage = SimpleNamespace(root_directory="/")
    config = SimpleNamespace(config={"name": "remote", "type": "sftp", "parameters": {}})
    calls = []

    class Session:
        """Return the destination storage."""

        async def scalar(self, _statement):
            """Return the destination storage."""
            return storage

        async def flush(self):
            """Flush the completed migration."""

        async def execute(self, _statement):
            """Accept completed snapshot cleanup."""

    async def lock_source(*_args):
        return source

    async def load_destination_config(*_args):
        return config

    async def validate_snapshot(*_args):
        return {source.UID: source}, []

    async def create_tree(*_args):
        calls.append("create_destination_tree")

    async def add_event(**_kwargs):
        pass

    def verify(*_args):
        calls.append("verify_published_tree")

    monkeypatch.setattr(rclone_worker, "_lock_source_item", lock_source)
    monkeypatch.setattr(rclone_worker, "_load_destination_config", load_destination_config)
    monkeypatch.setattr(rclone_worker, "_validated_source_snapshot", validate_snapshot)
    monkeypatch.setattr(rclone_worker, "_verify_remote_tree", verify)
    monkeypatch.setattr(
        rclone_worker,
        "_verify_staging_absent",
        lambda *_args, **_kwargs: calls.append("verify_staging_absent"),
    )
    monkeypatch.setattr(rclone_worker, "_create_destination_tree", create_tree)
    monkeypatch.setattr(rclone_worker, "add_outbox_event", add_event)
    monkeypatch.setattr(rclone_worker, "_migration_to_dict", lambda item: dict(item.job_status))
    monkeypatch.setattr(
        rclone_worker,
        "_publish_staged",
        lambda *_args: pytest.fail("a committed receipt must not move payload again"),
    )
    worker_state = {
        "publication_pending": True,
        "staging_path": staging_path,
        "publication_status": {"finished": True, "success": True},
        "publication_receipt": {
            "version": 1,
            "execution_id": str(execution_id),
            "destination_uid": str(destination_uid),
            "source_uid": str(source.UID),
            "item_type": "container",
            "destination_path": "/destination",
            "staging_path": staging_path,
            "stage_identity": None,
        },
    }
    status = {
        "finished": True,
        "success": True,
        "_dlm_worker": worker_state,
    }

    await rclone_worker._finish_migration(Session(), migration, None, status, None, success=True)

    assert calls == [
        "verify_published_tree",
        "verify_staging_absent",
        "create_destination_tree",
    ]
    assert migration.complete is True
    assert migration.job_status["success"] is True


@pytest.mark.asyncio
async def test_publication_requires_job_success_or_local_file_ownership_proof(monkeypatch):
    """A remote destination appearing after precheck is not enough to mark it READY."""
    source_uid = uuid.uuid4()
    destination_uid = uuid.uuid4()
    execution_id = uuid.uuid4()
    staging_path = rclone_worker._migration_stage_path("/destination", destination_uid)
    source = DataItem(UID=source_uid, uri="/source", item_type="container")
    migration = SimpleNamespace(
        destination_uid=destination_uid,
        execution_id=execution_id,
        uid=source_uid,
        destination_path="/destination",
    )
    receipt = {
        "version": 1,
        "execution_id": str(execution_id),
        "destination_uid": str(destination_uid),
        "source_uid": str(source_uid),
        "item_type": "container",
        "destination_path": "/destination",
        "staging_path": staging_path,
        "stage_identity": None,
    }

    monkeypatch.setattr(rclone_worker, "_verify_remote_tree", lambda *_args: None)
    monkeypatch.setattr(rclone_worker, "_verify_staging_absent", lambda *_args, **_kwargs: None)

    async def verify_local_identity(*_args):
        return None

    monkeypatch.setattr(rclone_worker, "_verify_local_publication_identity", verify_local_identity)
    with pytest.raises(ValueError, match="no successful Rclone job"):
        await rclone_worker._verify_publication(
            object(),
            migration,
            source,
            {source_uid: source},
            {"name": "remote", "type": "sftp"},
            "/",
            "/destination",
            staging_path,
            {},
            receipt,
        )

    await rclone_worker._verify_publication(
        object(),
        migration,
        source,
        {source_uid: source},
        {"name": "remote", "type": "sftp"},
        "/",
        "/destination",
        staging_path,
        {"publication_status": {"finished": True, "success": True}},
        receipt,
    )


@pytest.mark.asyncio
async def test_missing_source_after_copy_keeps_reservation_for_reconciliation(monkeypatch):
    """A missing source after successful copying is not a terminal copy failure."""
    migration = SimpleNamespace(
        migration_id=1,
        destination_uid=uuid.uuid4(),
        destination_path="/destination",
        destination_storage_id=uuid.uuid4(),
        uid=None,
        job_status=None,
        complete=False,
        completion_date=None,
    )

    async def missing_source(*_args):
        return None

    async def ignore(*_args, **_kwargs):
        pass

    monkeypatch.setattr(rclone_worker, "_lock_source_item", missing_source)
    monkeypatch.setattr(rclone_worker, "_resolve_failed_reservation", ignore)
    monkeypatch.setattr(rclone_worker, "_cleanup_partial_destination", ignore)
    monkeypatch.setattr(rclone_worker, "add_outbox_event", ignore)
    monkeypatch.setattr(rclone_worker, "_migration_to_dict", lambda item: dict(item.job_status))
    await rclone_worker._finish_migration(
        None, migration, None, {"finished": True, "success": True}, None, success=True
    )
    assert migration.complete is False
    assert migration.job_status["reconciliation_required"] is True
    assert migration.destination_uid is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_uri", "destination_path", "staging_path"),
    [
        ("", "/destination", None),
        ("/source", "../outside", None),
        ("/source", "/destination", "../../outside"),
    ],
)
async def test_persisted_invalid_paths_never_start_copy(
    monkeypatch, source_uri, destination_path, staging_path
):
    """Persisted invalid paths or missing sources are rejected before any Rclone call."""
    source_uid = uuid.uuid4()
    migration = SimpleNamespace(
        migration_id=1,
        uid=source_uid,
        destination_uid=uuid.uuid4(),
        destination_path=destination_path,
        job_status={"_dlm_worker": {"staging_path": staging_path}} if staging_path else None,
    )
    source = DataItem(UID=source_uid, uri=source_uri, item_type="file")
    finished = []

    class Session:  # pylint: disable=too-few-public-methods
        """Return the persisted source."""

        async def scalar(self, _statement):
            """Load the source item."""
            return source

    async def load_context(*_args):
        config = SimpleNamespace(config={"name": "remote", "type": "sftp"})
        return (
            SimpleNamespace(root_directory="/"),
            config,
            SimpleNamespace(root_directory="/root"),
            config,
        )

    async def finish(_session, _migration, _rclone, status, _stats, *, success):
        finished.append((status, success))

    async def reconcile(_session, _migration, status, error):
        finished.append(({**status, "error": error, "reconciliation_required": True}, False))

    monkeypatch.setattr(rclone_worker, "_load_copy_context", load_context)
    monkeypatch.setattr(rclone_worker, "_finish_migration", finish)
    monkeypatch.setattr(rclone_worker, "_require_reconciliation", reconcile)
    rclone = type("Rclone", (), {"rpc": lambda *_args, **_kwargs: pytest.fail("unexpected RPC")})()
    assert (
        await rclone_worker._dispatch_queued_migration(Session(), migration, rclone, "worker")
        is None
    )
    assert len(finished) == 1
    assert finished[0][1] is False
    assert finished[0][0].get("reconciliation_required", False) is bool(staging_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_stage", [True, False])
async def test_queued_configuration_failure_preserves_retained_stage(monkeypatch, retained_stage):
    """Missing configuration reconciles retained stages but finishes a never-started copy."""
    worker_state = (
        {"staging_path": "/destination/file.stage", "abandoned_staging_paths": ["/old.stage"]}
        if retained_stage
        else {}
    )
    migration = SimpleNamespace(job_status={"_dlm_worker": worker_state})
    source = DataItem(uri="/source/file", item_type="file")
    reconciliations = []
    finished = []

    async def load_source(*_args):
        return source

    async def missing_configuration(*_args):
        raise ValueError("configuration disappeared")

    async def reconcile(_session, _migration, status, error):
        reconciliations.append((status, error))

    async def finish(_session, _migration, _rclone, status, _stats, *, success):
        finished.append((status, success))

    monkeypatch.setattr(rclone_worker, "_queued_source_item", load_source)
    monkeypatch.setattr(rclone_worker, "_load_copy_context", missing_configuration)
    monkeypatch.setattr(rclone_worker, "_require_reconciliation", reconcile)
    monkeypatch.setattr(rclone_worker, "_finish_migration", finish)

    result = await rclone_worker._dispatch_queued_migration(
        object(), migration, object(), "worker"
    )

    assert result is None
    assert bool(reconciliations) is retained_stage
    assert bool(finished) is not retained_stage
    if retained_stage:
        status, error = reconciliations[0]
        assert status["_dlm_worker"] == worker_state
        assert "configuration disappeared" in error
    else:
        assert finished[0][1] is False


@pytest.mark.asyncio
async def test_uncertain_submission_keeps_claim_without_failing_job(monkeypatch):
    """A lost submission response must not make a possibly running job retryable."""
    source_uid = uuid.uuid4()
    migration = SimpleNamespace(
        migration_id=1,
        job_id=None,
        host_id=None,
        execution_id=None,
        job_status=None,
        uid=source_uid,
        destination_uid=uuid.uuid4(),
        destination_path="/destination",
        source_storage_id=uuid.uuid4(),
        destination_storage_id=uuid.uuid4(),
        complete=False,
    )
    source = DataItem(UID=source_uid, uri="/source", item_type="file")

    class Session:
        """Provide the transaction and config lookup used by dispatch."""

        def __init__(self):
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Return a fake database transaction."""
            return _Transaction()

        async def scalar(self, _statement):
            """Return the migration, then its source item."""
            self.calls += 1
            return migration if self.calls == 1 else source

        async def execute(self, _statement):
            """Return matching source and destination storage configurations."""
            config = {"name": "storage", "type": "alias", "parameters": {"remote": "/"}}
            return SimpleNamespace(
                first=lambda: (
                    SimpleNamespace(root_directory="/"),
                    SimpleNamespace(config=config),
                    SimpleNamespace(root_directory="/"),
                    SimpleNamespace(config=config),
                )
            )

    class FakeRclone:  # pylint: disable=too-few-public-methods
        """Simulate staging setup before a lost submission response."""

        def rpc(self, method, **_parameters):
            """Return empty stage information."""
            if method == "operations/stat":
                assert not _parameters["remote"].startswith("/")
                return {"item": None}
            assert method != "operations/hashsum"
            return {}

    def fail_submission(*_args):
        raise RuntimeError("response lost")

    async def capture_snapshot(*_args):
        pass

    monkeypatch.setattr(rclone_worker, "_capture_source_snapshot", capture_snapshot)
    monkeypatch.setattr(rclone_worker, "_execute_rclone_copy", fail_submission)
    assert await _dispatch_migration(Session, 1, FakeRclone(), "worker-1")
    assert migration.complete is False
    assert migration.host_id == "worker-1"
    assert migration.execution_id is not None
    assert migration.job_status["finished"] is False
    assert migration.job_status["reconciliation_required"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_claim_commit", [False, True])
async def test_copy_submission_waits_for_claim_commit(  # noqa: C901
    monkeypatch, fail_claim_commit
):
    """A claim commit failure must not start an untracked external copy."""
    source_uid = uuid.uuid4()
    migration = SimpleNamespace(
        migration_id=1,
        job_id=None,
        host_id=None,
        execution_id=None,
        job_status=None,
        uid=source_uid,
        destination_uid=uuid.uuid4(),
        destination_path="/destination",
        source_storage_id=uuid.uuid4(),
        destination_storage_id=uuid.uuid4(),
        complete=False,
        command=None,
    )
    source = DataItem(UID=source_uid, uri="/source", item_type="file")
    events = []

    class Transaction:
        """Track whether the initial database transaction was committed."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            if not events and fail_claim_commit:
                raise RuntimeError("claim commit failed")
            events.append("commit")
            return False

    class Session:
        """Supply the migration and source rows for each transaction."""

        def __init__(self):
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            """Begin a fake transaction."""
            return Transaction()

        async def scalar(self, _statement):
            """Return the migration or source item."""
            self.calls += 1
            return migration if self.calls == 1 else source

        async def execute(self, _statement):
            """Return fake source and destination storage configurations."""
            config = {"name": "storage", "type": "alias", "parameters": {"remote": "/"}}
            return SimpleNamespace(
                first=lambda: (
                    SimpleNamespace(root_directory="/"),
                    SimpleNamespace(config=config),
                    SimpleNamespace(root_directory="/"),
                    SimpleNamespace(config=config),
                )
            )

    class FakeRclone:  # pylint: disable=too-few-public-methods
        """Supply empty staging results."""

        def rpc(self, method, **_parameters):
            """Return empty staging stat results."""
            if method == "operations/stat":
                return {"item": None}
            assert method != "operations/hashsum"
            return {}

    def submit(*_args):
        assert events == ["commit"]
        assert migration.job_status["reconciliation_required"] is True
        events.append("submit")
        return 42, "copy command"

    async def capture_snapshot(*_args):
        pass

    monkeypatch.setattr(rclone_worker, "_capture_source_snapshot", capture_snapshot)
    monkeypatch.setattr(rclone_worker, "_execute_rclone_copy", submit)
    if fail_claim_commit:
        with pytest.raises(RuntimeError, match="claim commit failed"):
            await _dispatch_migration(Session, 1, FakeRclone(), "worker-1")
        assert not events
    else:
        assert await _dispatch_migration(Session, 1, FakeRclone(), "worker-1")
        assert events == ["commit", "submit", "commit"]
        assert migration.job_id == 42
        assert migration.job_status["finished"] is False
        assert "reconciliation_required" not in migration.job_status
