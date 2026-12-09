"""Tests for migration worker retry scheduling and classification."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ska_dlm.dlm_db import DataItem
from ska_dlm.dlm_migration import rclone_worker

# pylint: disable=protected-access


def test_publication_receipt_rejects_another_attempts_owned_stage():
    """Reservation ownership alone cannot prove publication of this execution."""
    source = DataItem(UID=uuid.uuid4(), item_type="file")
    migration = SimpleNamespace(
        destination_uid=uuid.uuid4(), destination_path="/destination", execution_id=uuid.uuid4()
    )
    stage_execution = uuid.uuid4()
    stage = rclone_worker._migration_stage_path(
        migration.destination_path, migration.destination_uid, stage_execution
    )
    receipt = {
        "version": 2,
        "execution_id": str(migration.execution_id),
        "stage_execution_id": str(stage_execution),
        "source_uid": str(source.UID),
        "destination_uid": str(migration.destination_uid),
        "destination_path": migration.destination_path,
        "staging_path": stage,
        "item_type": "file",
    }
    assert not rclone_worker._validate_publication_receipt(
        receipt, migration, source, migration.destination_path, stage
    )
    with pytest.raises(ValueError, match="different copy execution"):
        rclone_worker._owned_staging_path(migration, receipt)
    migration.execution_id = stage_execution
    receipt["execution_id"] = str(stage_execution)
    assert rclone_worker._validate_publication_receipt(
        receipt, migration, source, migration.destination_path, stage
    )


@pytest.mark.parametrize("invalid_history", ["unowned", "malformed", "over-budget"])
def test_copy_claim_rejects_invalid_abandoned_stage_history(invalid_history):
    """A retry cannot retain arbitrary paths or exceed its durable attempt budget."""
    migration = SimpleNamespace(destination_uid=uuid.uuid4(), destination_path="/destination")
    legacy = rclone_worker._migration_stage_path(
        migration.destination_path, migration.destination_uid
    )
    paths = {
        "unowned": ["/unrelated"],
        "malformed": [f"{legacy}-not-an-execution"],
        "over-budget": [legacy, f"{legacy}-{uuid.uuid4().hex}"],
    }
    row = SimpleNamespace(config={"name": "local"}, root_directory="/")
    with pytest.raises(ValueError):
        rclone_worker._claim_staged_copy(
            migration,
            "worker",
            DataItem(uri="/source", item_type="file"),
            (row, row, row, row),
            {"retry_count": 1, "abandoned_staging_paths": paths[invalid_history]},
        )


@pytest.mark.asyncio
# pylint: disable-next=too-many-locals
async def test_remote_retry_isolates_staging_path(monkeypatch):
    """A remote migration retries without writing into its previous attempt."""
    source_uid = uuid.uuid4()
    migration = SimpleNamespace(
        migration_id=1,
        uid=source_uid,
        source_storage_id=uuid.uuid4(),
        destination_storage_id=uuid.uuid4(),
        destination_path="/destination/file",
        destination_uid=uuid.uuid4(),
        job_id=27,
        execution_id=uuid.uuid4(),
        host_id="worker-1",
        command="old command",
        job_stats=None,
        job_status=None,
    )
    source = DataItem(UID=source_uid, uri="/source/file", item_type="file")
    source_storage = SimpleNamespace(root_directory="/")
    destination_storage = SimpleNamespace(root_directory="/")
    source_config = SimpleNamespace(config={"name": "source", "type": "alias", "parameters": {}})
    destination_config = SimpleNamespace(
        config={"name": "destination", "type": "s3", "parameters": {"leave_parts_on_error": True}}
    )
    rows = (source_storage, source_config, destination_storage, destination_config)

    class Session:  # pylint: disable=too-few-public-methods
        """Provide the transaction and migration lookup used by retry."""

        async def scalar(self, _statement):
            """Return the source item."""
            return source

    async def load_context(_session, _migration):
        return rows

    async def validate_snapshot(_session, _migration):
        return {source_uid: source}, []

    monkeypatch.setattr(rclone_worker, "_load_copy_context", load_context)
    monkeypatch.setattr(rclone_worker, "_validated_source_snapshot", validate_snapshot)
    worker_state = {
        "staging_path": rclone_worker._migration_stage_path(
            migration.destination_path, migration.destination_uid
        ),
        "source_fingerprint": "same",
        "retry_enabled": True,
        "retry_count": 3,
    }

    submission = await rclone_worker._prepare_remote_retry(
        Session(), migration, object(), "worker-1", worker_state
    )
    assert submission is not None
    assert submission.kind == "copy"
    execution_id = submission.execution_id
    copy_arguments = submission.arguments
    assert copy_arguments[6] != worker_state["staging_path"]
    assert execution_id.hex in copy_arguments[6]
    assert migration.job_id is None
    assert migration.execution_id == execution_id
    assert str(execution_id) == copy_arguments[-1]
    assert migration.job_status["reconciliation_required"] is True
    assert migration.job_status["_dlm_worker"]["retry_count"] == 4
    assert migration.job_status["_dlm_worker"]["abandoned_staging_paths"] == [
        worker_state["staging_path"]
    ]

    class CaptureRclone:  # pylint: disable=too-few-public-methods
        """Capture the retry's actual backend and copy options."""

        def __init__(self):
            self.calls = []

        def rpc(self, method, **parameters):
            """Record each RPC and return a copy job."""
            self.calls.append((method, parameters))
            return {"jobid": 42} if method == "operations/copyfile" else {"item": None}

    rclone = CaptureRclone()
    rclone_worker._execute_rclone_copy(rclone, *copy_arguments)
    assert rclone.calls[1][1]["parameters"] == {
        "leave_parts_on_error": True,
        "no_check_bucket": True,
    }
    assert rclone.calls[3][0] == "operations/copyfile"


@pytest.mark.asyncio
async def test_remote_retry_validation_failure_reconciles_retained_stage(
    monkeypatch,
):  # pylint: disable=too-many-locals
    """A retry that discovers source changes retains staging and emits reconciliation."""
    source_uid = uuid.uuid4()
    staging_path = "/destination/file.stage"
    abandoned_path = "/destination/file.stage-old"
    worker_state = {
        "staging_path": staging_path,
        "abandoned_staging_paths": [abandoned_path],
        "source_fingerprint": "old-source",
        "retry_enabled": True,
    }
    migration = SimpleNamespace(
        migration_id=1,
        uid=source_uid,
        source_storage_id=uuid.uuid4(),
        destination_storage_id=uuid.uuid4(),
        destination_path="/destination/file",
        destination_uid=uuid.uuid4(),
        job_id=27,
        execution_id=uuid.uuid4(),
        job_status={"_dlm_worker": worker_state},
    )
    source = DataItem(UID=source_uid, uri="/source/file", item_type="file")
    reconciliations = []

    class Session:  # pylint: disable=too-few-public-methods
        """Return the source item used by retry validation."""

        async def scalar(self, _statement):
            """Load the selected source item."""
            return source

    config = SimpleNamespace(config={"name": "remote", "type": "sftp", "parameters": {}})
    storage = SimpleNamespace(root_directory="/")

    async def load_context(_session, _migration):
        return (None, config, storage, config)

    async def changed_source(_session, _migration):
        raise ValueError("source tree changed")

    async def lock_source(_session, _migration):
        return source

    async def reconcile(_session, _migration, status, error):
        reconciliations.append((status, error))

    monkeypatch.setattr(rclone_worker, "_load_copy_context", load_context)
    monkeypatch.setattr(rclone_worker, "_lock_source_item", lock_source)
    monkeypatch.setattr(rclone_worker, "_remote_retry_enabled", lambda *_args: True)
    monkeypatch.setattr(rclone_worker, "_owned_staging_path", lambda *_args: staging_path)
    monkeypatch.setattr(rclone_worker, "_validated_source_snapshot", changed_source)
    monkeypatch.setattr(rclone_worker, "_require_reconciliation", reconcile)

    submission = await rclone_worker._prepare_remote_retry(
        Session(), migration, object(), "worker-1", worker_state
    )

    assert submission is None
    assert migration.job_id is None
    assert len(reconciliations) == 1
    status, error = reconciliations[0]
    assert status["_dlm_worker"]["staging_path"] == staging_path
    assert status["_dlm_worker"]["abandoned_staging_paths"] == [abandoned_path]
    assert "source tree changed" in error


@pytest.mark.asyncio
async def test_s3_failure_stops_after_five_copy_attempts(monkeypatch):
    """A permanently failing S3 copy must eventually finish rather than retry forever."""
    worker_state = {"s3_retry_enabled": True, "retry_count": 4}
    migration = SimpleNamespace(
        job_id=27,
        execution_id=uuid.uuid4(),
        job_status={"finished": False, "_dlm_worker": worker_state},
        job_stats=None,
    )
    finished = []
    retries = []

    async def retry(*_args):
        retries.append(True)
        return True

    async def finish(_session, _migration, _rclone, status, _stats, *, success):
        finished.append((status, success))

    monkeypatch.setattr(
        rclone_worker,
        "_poll_rclone_job",
        lambda *_args: ({"finished": True, "success": False, "error": "access denied"}, None),
    )
    monkeypatch.setattr(rclone_worker, "_prepare_remote_retry", retry, raising=False)
    monkeypatch.setattr(rclone_worker, "_finish_migration", finish)

    assert await rclone_worker._dispatch_active_job(None, migration, None, "worker-1", 1)
    assert not retries
    assert len(finished) == 1
    assert finished[0][1] is False
    assert "five" in finished[0][0]["error"].lower()
    assert "access denied" in finished[0][0]["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        'request send failed, Head "http://localhost/bucket/key": '
        "dial tcp 127.0.0.1:57831: connect: connection refused",
        "NewFs: couldn't connect SSH: dial tcp 127.0.0.1:57832: connect: connection refused",
    ],
)
async def test_connection_refused_is_retryable_even_when_stats_say_false(monkeypatch, error):
    """Rclone reports retryError=false for observed S3 and SFTP connection refusals."""
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    migration = SimpleNamespace(
        job_id=27,
        execution_id=uuid.uuid4(),
        job_status={"finished": False, "_dlm_worker": {"retry_enabled": True, "retry_count": 0}},
        job_stats=None,
    )
    monkeypatch.setattr(rclone_worker, "_utc_now", lambda: now)
    monkeypatch.setattr(rclone_worker.random, "uniform", lambda *_args: 0.5)
    monkeypatch.setattr(
        rclone_worker,
        "_poll_rclone_job",
        lambda *_args: (
            {"finished": True, "success": False, "error": error},
            {"retryError": False, "fatalError": False},
        ),
    )
    assert await rclone_worker._dispatch_active_job(None, migration, None, "worker", 1) is True
    assert datetime.fromisoformat(migration.job_status["_dlm_worker"]["retry_after"]) == (
        now + timedelta(seconds=5)
    )


@pytest.mark.asyncio
async def test_remote_retry_waits_for_persisted_backoff(monkeypatch):
    """Retryable SFTP failures must wait for a persisted backoff before resubmission."""
    now = [datetime(2025, 1, 1, tzinfo=timezone.utc)]
    migration = SimpleNamespace(
        job_id=27,
        execution_id=uuid.uuid4(),
        job_status={"finished": False, "_dlm_worker": {"retry_enabled": True, "retry_count": 0}},
        job_stats=None,
    )
    retries = []
    execution_id = uuid.uuid4()
    monkeypatch.setattr(rclone_worker, "_utc_now", lambda: now[0])
    monkeypatch.setattr(rclone_worker.random, "uniform", lambda *_args: 0.5)

    async def retry(*_args):
        retries.append(True)
        return execution_id, ()

    monkeypatch.setattr(
        rclone_worker,
        "_poll_rclone_job",
        lambda *_args: (
            {"finished": True, "success": False, "error": "connection reset"},
            {"retryError": True, "fatalError": False},
        ),
    )
    monkeypatch.setattr(rclone_worker, "_prepare_remote_retry", retry, raising=False)

    assert await rclone_worker._dispatch_active_job(None, migration, None, "worker-1", 1) is True
    deadline = datetime.fromisoformat(migration.job_status["_dlm_worker"]["retry_after"])
    assert deadline == now[0] + timedelta(seconds=5)
    assert not retries

    now[0] = deadline + timedelta(seconds=1)
    assert await rclone_worker._dispatch_active_job(None, migration, None, "worker-1", 1) == (
        execution_id,
        (),
    )
    assert retries == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stats",
    [
        {"retryError": False, "fatalError": False},
        {"retryError": True, "fatalError": True},
    ],
)
async def test_remote_permanent_failure_is_not_retried(monkeypatch, stats):
    """Rclone-reported permanent or fatal errors must not be retried."""
    migration = SimpleNamespace(
        job_id=27,
        execution_id=uuid.uuid4(),
        job_status={"finished": False, "_dlm_worker": {"retry_enabled": True, "retry_count": 0}},
        job_stats=None,
    )
    finished = []

    async def finish(_session, _migration, _rclone, _status, _stats, *, success):
        finished.append(success)

    monkeypatch.setattr(
        rclone_worker,
        "_poll_rclone_job",
        lambda *_args: ({"finished": True, "success": False, "error": "failed"}, stats),
    )
    monkeypatch.setattr(rclone_worker, "_finish_migration", finish)
    assert await rclone_worker._dispatch_active_job(None, migration, None, "worker-1", 1) is True
    assert finished == [False]


@pytest.mark.asyncio
async def test_remote_failure_without_retry_classification_is_quarantined(monkeypatch):
    """A missing error classification must not trigger an unsafe retry."""
    migration = SimpleNamespace(
        job_id=27,
        destination_uid=None,
        execution_id=uuid.uuid4(),
        job_status={"finished": False, "_dlm_worker": {"retry_enabled": True, "retry_count": 0}},
        job_stats=None,
    )
    events = []

    async def record_event(**kwargs):
        events.append(kwargs)

    monkeypatch.setattr(
        rclone_worker,
        "_poll_rclone_job",
        lambda *_args: ({"finished": True, "success": False, "error": "failed"}, None),
    )
    monkeypatch.setattr(rclone_worker, "add_outbox_event", record_event)
    monkeypatch.setattr(rclone_worker, "_migration_to_dict", lambda item: dict(item.job_status))
    assert await rclone_worker._dispatch_active_job(None, migration, None, "worker-1", 1) is True
    assert migration.job_status["reconciliation_required"] is True
    assert len(events) == 1
