# pylint: disable=C0116,protected-access
"""Storage requests tests."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import pytest

from ska_dlm.dlm_storage import dlm_storage_requests as ds


class _ObservedLock:
    """Lock that exposes contention and ownership boundaries to concurrency tests."""

    def __init__(self):
        self._lock = Lock()
        self._state_lock = Lock()
        self._attempts = 0
        self._release_count = 0
        self.second_attempt = Event()

    def __enter__(self):
        with self._state_lock:
            self._attempts += 1
            if self._attempts == 2:
                self.second_attempt.set()
        self._lock.acquire()
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback):
        with self._state_lock:
            self._release_count += 1
        self._lock.release()

    @property
    def release_count(self):
        """Return the number of lock-release boundaries observed."""
        with self._state_lock:
            return self._release_count


def test_get_storage_endpoints_returns_models(monkeypatch):
    """Storage endpoints are returned as validated Pydantic models."""
    monkeypatch.setattr(
        ds.DB,
        "select",
        lambda table, params: [{"storage_id": "storage-1", "storage_name": "archive"}],
    )

    result = ds.get_storage_endpoints()

    assert result == [ds.StorageEndpoint(storage_id="storage-1", storage_name="archive")]


def test_get_storage_config_without_storage_filters_by_config_type(monkeypatch):
    """Unscoped config lookup excludes non-Rclone entries."""
    calls = []
    monkeypatch.setattr(
        ds.DB,
        "select",
        lambda table, params: calls.append((table, params)) or [{"config": {"name": "myvolume"}}],
    )

    assert ds.get_storage_config() == [{"name": "myvolume"}]
    assert calls[0][1]["config_type"] == "eq.rclone"


def test_volume_lookup_filters_by_backend_before_limit(monkeypatch):
    """A backend beyond the first unfiltered page is still selected."""
    configs = [{"name": f"other-{index}"} for index in range(1001)] + [{"name": "target"}]
    queries = []

    def select(_table, params):
        queries.append(params)
        name = params["config->>name"].removeprefix("eq.")
        matches = [{"config": config} for config in configs if config["name"] == name]
        return matches[: params["limit"]]

    monkeypatch.setattr(ds.DB, "select", select)
    assert ds._rclone_config_for_volume("target:/") == {"name": "target"}
    assert queries == [{"limit": 2, "config_type": "eq.rclone", "config->>name": "eq.target"}]


@pytest.mark.parametrize("count", [0, 2])
def test_volume_lookup_rejects_missing_or_duplicate_backend(monkeypatch, count):
    """Missing and ambiguous backend names remain explicit errors."""
    monkeypatch.setattr(
        ds.DB, "select", lambda _table, params: [{"config": {"name": "target"}}] * count
    )
    with pytest.raises(ds.UnmetPreconditionForOperation, match=f"found {count}"):
        ds._rclone_config_for_volume("target:/")


class _FakeRclone:
    """Record embedded Rclone calls and provide configured responses."""

    def __init__(self, responses=None, error=None):
        self.responses = responses or {}
        self.error = error
        self.calls = []
        self.closed = False

    def rpc(self, method, **parameters):
        self.calls.append((method, parameters))
        if method == self.error:
            raise ds.RcloneException({"error": "backend unavailable"}, 500)
        return self.responses.get(method, {})

    def close(self):
        self.closed = True


def _configure_backend(monkeypatch, config=None):
    """Provide one database-backed backend config to a test."""
    backend_config = config or {
        "name": "myvolume",
        "type": "alias",
        "root_path": "/",
        "parameters": {"remote": "/"},
    }
    monkeypatch.setattr(ds, "_rclone", None)
    monkeypatch.setattr(ds.DB, "select", lambda _table, params: [{"config": backend_config}])
    monkeypatch.setattr(ds, "rclone_config_for_process", lambda value: value)
    return backend_config


def test_rclone_access_loads_config_from_database(monkeypatch):
    """Embedded access checks register the DB config and return stat data."""
    config = _configure_backend(monkeypatch)
    rclone = _FakeRclone({"operations/stat": {"item": {"name": "myvolume"}}})
    monkeypatch.setattr(ds, "Rclone", lambda: rclone)

    result, item = ds.rclone_access(volume="myvolume:/")

    assert result is True
    assert item == {"name": "myvolume"}
    assert rclone.calls == [
        ("config/create", config),
        (
            "operations/stat",
            {"fs": "myvolume:/", "remote": "", "s3-no-check-bucket": True},
        ),
    ]
    assert not rclone.closed


def test_storage_access_uses_selected_config_without_volume_lookup(monkeypatch):
    """ID-based access does not scan or reselect the backend."""
    config = _configure_backend(monkeypatch)
    monkeypatch.setattr(
        ds, "query_storage", lambda **_kwargs: [{"storage_id": "id", "storage_name": "archive"}]
    )
    monkeypatch.setattr(ds, "get_storage_config", lambda **_kwargs: [config])
    monkeypatch.setattr(
        ds.DB, "select", lambda *_args, **_kwargs: pytest.fail("unexpected config lookup")
    )
    rclone = _FakeRclone({"operations/stat": {"item": {"name": "file"}}})
    monkeypatch.setattr(ds, "Rclone", lambda: rclone)

    assert ds.check_storage_access(storage_id="id", remote_file_path="file")
    assert rclone.calls[0] == ("config/create", config)


def test_delete_payload_uses_selected_config_for_every_operation(monkeypatch):
    """Payload access and deletion use the ID-selected backend, not a second lookup."""
    config = _configure_backend(monkeypatch)
    monkeypatch.setattr(ds, "get_storage_config", lambda *_args, **_kwargs: [config])
    monkeypatch.setattr(
        ds.DB, "select", lambda *_args, **_kwargs: pytest.fail("unexpected config lookup")
    )
    monkeypatch.setattr(
        ds, "query_item_storage", lambda **_kwargs: [{"storage_id": "id", "uri": "/file"}]
    )
    monkeypatch.setattr(ds, "query_storage", lambda **_kwargs: [{"root_directory": "/"}])
    states = []
    monkeypatch.setattr(ds, "set_state", lambda uid, state: states.append((uid, state)))
    rclone = _FakeRclone({"operations/stat": {"item": {"name": "file"}}})
    monkeypatch.setattr(ds, "Rclone", lambda: rclone)

    assert ds.delete_data_item_payload("uid")
    assert [method for method, _ in rclone.calls] == [
        "config/create",
        "operations/stat",
        "config/create",
        "operations/stat",
        "config/create",
        "operations/deletefile",
    ]
    assert [params for method, params in rclone.calls if method == "config/create"] == [config] * 3
    assert states == [("uid", ds.ItemState.DELETED)]


def test_rclone_access_failure_logs_warning(monkeypatch, caplog):
    """An embedded Rclone backend error produces a logged inaccessible result."""
    _configure_backend(monkeypatch)
    rclone = _FakeRclone(error="operations/stat")
    monkeypatch.setattr(ds, "Rclone", lambda: rclone)

    with caplog.at_level("WARNING"):
        result, item = ds.rclone_access(volume="myvolume:/")

    assert result is False
    assert item is None
    assert any("Rclone cannot access" in rec.message for rec in caplog.records)
    assert not rclone.closed


def test_rclone_about_uses_database_config(monkeypatch):
    """Usage queries use an embedded backend loaded from the database."""
    config = _configure_backend(monkeypatch)
    rclone = _FakeRclone({"operations/about": {"total": 100, "used": 25, "objects": 4}})
    monkeypatch.setattr(ds, "Rclone", lambda: rclone)

    result = ds.rclone_about("myvolume:/")

    assert result == {"total": 100, "used": 25, "objects": 4}
    assert rclone.calls == [
        ("config/create", config),
        ("operations/about", {"fs": "myvolume:/"}),
    ]
    assert not rclone.closed


def test_rclone_reuses_binding_with_updated_config_after_rpc_error(monkeypatch):
    """The same binding survives RPC errors and receives the latest DB configuration."""
    config = _configure_backend(monkeypatch)
    rclone = _FakeRclone(error="operations/stat")
    constructions = []
    monkeypatch.setattr(ds, "Rclone", lambda: constructions.append(True) or rclone)

    assert ds.rclone_access("myvolume:/") == (False, None)
    new_config = {**config, "parameters": {"remote": "/new"}}
    monkeypatch.setattr(ds.DB, "select", lambda _table, params: [{"config": new_config}])
    assert ds.rclone_about("myvolume:/") == {}

    assert len(constructions) == 1
    assert rclone.calls == [
        ("config/create", config),
        ("operations/stat", {"fs": "myvolume:/", "remote": "", "s3-no-check-bucket": True}),
        ("config/create", new_config),
        ("operations/about", {"fs": "myvolume:/"}),
    ]
    assert not rclone.closed


def test_rclone_retries_failed_initialization(monkeypatch):
    """A failed constructor does not leave a cached, unusable binding."""
    _configure_backend(monkeypatch)
    rclone = _FakeRclone({"operations/about": {"total": 100}})
    constructions = []

    def create_rclone():
        constructions.append(True)
        if len(constructions) == 1:
            raise OSError("library unavailable")
        return rclone

    monkeypatch.setattr(ds, "Rclone", create_rclone)

    with pytest.raises(OSError, match="library unavailable"):
        ds.rclone_about("myvolume:/")
    assert ds.rclone_about("myvolume:/") == {"total": 100}
    assert len(constructions) == 2


def test_rclone_reuses_binding_after_configuration_error(monkeypatch):
    """A failed remote configuration does not reinitialize the library."""
    _configure_backend(monkeypatch)
    rclone = _FakeRclone(error="config/create")
    constructions = []
    monkeypatch.setattr(ds, "Rclone", lambda: constructions.append(True) or rclone)

    assert ds.rclone_about("myvolume:/") == {"total": -1}
    rclone.error = None
    assert ds.rclone_about("myvolume:/") == {}
    assert len(constructions) == 1
    assert not rclone.closed


def test_rclone_initializes_once_for_concurrent_first_requests(monkeypatch):
    """Only one request may construct the shared binding."""
    config = _configure_backend(monkeypatch)
    constructor_entered = Event()
    release_constructor = Event()
    constructions = []
    rclone = _FakeRclone()

    def get_config(_table, params):
        del params
        return [{"config": config}]

    def create_rclone():
        constructions.append(True)
        constructor_entered.set()
        assert release_constructor.wait(5)
        return rclone

    monkeypatch.setattr(ds.DB, "select", get_config)
    monkeypatch.setattr(ds, "Rclone", create_rclone)
    observed_lock = _ObservedLock()
    monkeypatch.setattr(ds, "_rclone_lock", observed_lock)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(ds.rclone_about, "myvolume:/")
        try:
            assert constructor_entered.wait(5)
            second = executor.submit(ds.rclone_about, "myvolume:/")
            assert observed_lock.second_attempt.wait(5)
            assert not release_constructor.is_set()
        finally:
            release_constructor.set()
        assert first.result(timeout=5) == {}
        assert second.result(timeout=5) == {}

    assert len(constructions) == 1


def test_rclone_serializes_concurrent_configuration_and_rpc(monkeypatch):
    """Same-backend requests keep configuration bound through their RPC."""
    config = _configure_backend(monkeypatch)
    first_operation_entered = Event()
    release_first_operation = Event()
    second_config_entered = Event()
    calls = []
    constructions = []

    def get_config(_table, params):
        del params
        return [{"config": config}]

    class BlockingRclone(_FakeRclone):
        """Block the first backend request while another same-backend call starts."""

        def rpc(self, method, **parameters):
            calls.append(method)
            if method == "config/create":
                if calls.count(method) == 2:
                    second_config_entered.set()
            elif not first_operation_entered.is_set():
                first_operation_entered.set()
                assert release_first_operation.wait(5)
            return super().rpc(method, **parameters)

    monkeypatch.setattr(ds.DB, "select", get_config)
    monkeypatch.setattr(ds, "Rclone", lambda: constructions.append(True) or BlockingRclone())
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(ds.rclone_about, "myvolume:/")
        try:
            assert first_operation_entered.wait(5)
            second = executor.submit(ds.rclone_about, "myvolume:/")
            assert not second_config_entered.is_set()
        finally:
            release_first_operation.set()
        assert first.result(timeout=5) == {}
        assert second.result(timeout=5) == {}

    assert len(constructions) == 1
    assert calls == [
        "config/create",
        "operations/about",
        "config/create",
        "operations/about",
    ]


def test_rclone_allows_slow_and_fast_backends_to_run_independently(monkeypatch):
    """A slow operation on one backend does not block another backend."""
    slow_config = {
        "name": "slow-backend",
        "type": "alias",
        "root_path": "/",
        "parameters": {"remote": "/"},
    }
    fast_config = {
        "name": "fast-backend",
        "type": "alias",
        "root_path": "/",
        "parameters": {"remote": "/"},
    }
    _configure_backend(monkeypatch, slow_config)
    slow_entered = Event()
    release_slow = Event()

    def select(_table, params):
        backend = params["config->>name"].removeprefix("eq.")
        config = slow_config if backend == "slow-backend" else fast_config
        return [{"config": config}]

    class BlockingRclone(_FakeRclone):
        """Wait only for the slow backend's usage query."""

        def rpc(self, method, **parameters):
            if method == "operations/about" and parameters["fs"].startswith("slow-backend:"):
                slow_entered.set()
                assert release_slow.wait(5)
            return {"total": 1}

    monkeypatch.setattr(ds.DB, "select", select)
    monkeypatch.setattr(ds, "Rclone", BlockingRclone)
    with ThreadPoolExecutor(max_workers=2) as executor:
        slow = executor.submit(ds.rclone_about, "slow-backend:/")
        try:
            assert slow_entered.wait(5)
            fast = executor.submit(ds.rclone_about, "fast-backend:/")
            assert fast.result(timeout=2) == {"total": 1}
        finally:
            release_slow.set()
        assert slow.result(timeout=5) == {"total": 1}


@pytest.mark.parametrize(
    ("item_type", "expected_method"),
    [("file", "operations/deletefile"), ("container", "operations/purge")],
)
def test_rclone_delete_uses_embedded_operation(monkeypatch, item_type, expected_method):
    """File and container deletion dispatch to their matching Rclone RPC."""
    monkeypatch.setattr(ds, "_rclone_access", lambda *_args, **_kwargs: (True, {}))
    calls = []
    monkeypatch.setattr(
        ds,
        "_rclone_rpc",
        lambda volume, method, **params: calls.append((volume, method, params)),
    )

    assert ds.rclone_delete("myvolume:/", "/path", item_type) is True
    assert calls == [
        (
            "myvolume:/",
            expected_method,
            {"backend_config": None, "fs": "myvolume:/", "remote": "/path"},
        )
    ]


def test_create_storage_config_only_persists_database_record(monkeypatch):
    """Saving a storage config no longer pushes it to the Rclone RC server."""
    calls = []
    monkeypatch.setattr(
        ds.DB,
        "insert",
        lambda table, json: calls.append((table, json)) or [{"config_id": "config-1"}],
    )

    config_id = ds.create_storage_config(
        storage_id="storage-1",
        config={"name": "myvolume", "type": "alias", "parameters": {"remote": "/"}},
    )

    assert config_id == "config-1"
    assert calls[0][0] == ds.CONFIG.DLM.storage_config_table
