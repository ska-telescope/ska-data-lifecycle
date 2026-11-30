# pylint: disable=C0116
"""Storage requests tests."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from ska_dlm.dlm_storage import dlm_storage_requests as ds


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
    monkeypatch.setattr(ds, "get_storage_config", lambda: [backend_config])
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
    monkeypatch.setattr(ds, "get_storage_config", lambda: [new_config])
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
    second_config_lookup = Event()
    constructions = []
    rclone = _FakeRclone()

    def get_config():
        if constructor_entered.is_set():
            second_config_lookup.set()
        return [config]

    def create_rclone():
        constructions.append(True)
        constructor_entered.set()
        assert release_constructor.wait(5)
        return rclone

    monkeypatch.setattr(ds, "get_storage_config", get_config)
    monkeypatch.setattr(ds, "Rclone", create_rclone)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(ds.rclone_about, "myvolume:/")
        try:
            assert constructor_entered.wait(5)
            second = executor.submit(ds.rclone_about, "myvolume:/")
            assert second_config_lookup.wait(5)
        finally:
            release_constructor.set()
        assert first.result(timeout=5) == {}
        assert second.result(timeout=5) == {}

    assert len(constructions) == 1


def test_rclone_serializes_concurrent_configuration_and_rpc(monkeypatch):
    """Concurrent requests share one binding and do not interleave RPC pairs."""
    config = _configure_backend(monkeypatch)
    first_config_entered = Event()
    release_first = Event()
    second_config_lookup = Event()
    second_config_entered = Event()
    calls = []
    constructions = []

    def get_config():
        if first_config_entered.is_set():
            second_config_lookup.set()
        return [config]

    class BlockingRclone(_FakeRclone):
        """Block the first configuration call while another request starts."""

        def rpc(self, method, **parameters):
            calls.append(method)
            if method == "config/create":
                if not first_config_entered.is_set():
                    first_config_entered.set()
                    assert release_first.wait(5)
                else:
                    second_config_entered.set()
            return super().rpc(method, **parameters)

    monkeypatch.setattr(ds, "get_storage_config", get_config)
    monkeypatch.setattr(ds, "Rclone", lambda: constructions.append(True) or BlockingRclone())
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(ds.rclone_about, "myvolume:/")
        try:
            assert first_config_entered.wait(5)
            second = executor.submit(ds.rclone_about, "myvolume:/")
            assert second_config_lookup.wait(5)
            assert not second_config_entered.wait(0.1)
        finally:
            release_first.set()
        assert first.result(timeout=5) == {}
        assert second.result(timeout=5) == {}

    assert len(constructions) == 1
    assert calls == [
        "config/create",
        "operations/about",
        "config/create",
        "operations/about",
    ]


@pytest.mark.parametrize(
    ("item_type", "expected_method"),
    [("file", "operations/deletefile"), ("container", "operations/purge")],
)
def test_rclone_delete_uses_embedded_operation(monkeypatch, item_type, expected_method):
    """File and container deletion dispatch to their matching Rclone RPC."""
    monkeypatch.setattr(ds, "rclone_access", lambda *_args, **_kwargs: (True, {}))
    calls = []
    monkeypatch.setattr(
        ds,
        "_rclone_rpc",
        lambda volume, method, **params: calls.append((volume, method, params)),
    )

    assert ds.rclone_delete("myvolume:/", "/path", item_type) is True
    assert calls == [("myvolume:/", expected_method, {"fs": "myvolume:/", "remote": "/path"})]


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
