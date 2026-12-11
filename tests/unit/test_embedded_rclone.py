"""Tests for the embedded Rclone binding and configuration."""

import ctypes
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from ska_dlm import embedded_rclone


def test_rclone_config_maps_default_container_key(monkeypatch):
    """Legacy backend config uses the key mounted on the service's shared volume."""
    config = {
        "name": "archive",
        "type": "sftp",
        "parameters": {"key_file": "/root/.ssh/id_rsa", "host": "archive"},
    }
    monkeypatch.setenv("DLM_RCLONE_SSH_KEY_PATH", "/dlm/.ssh/id_rsa")
    monkeypatch.setattr(embedded_rclone.os.path, "isfile", lambda _path: True)

    worker_config = embedded_rclone.rclone_config_for_process(config)

    assert worker_config["parameters"] == {
        "key_file": "/dlm/.ssh/id_rsa",
        "host": "archive",
    }
    assert config["parameters"]["key_file"] == "/root/.ssh/id_rsa"


@pytest.mark.parametrize(
    ("status_code", "expected_error"),
    [(200, None), (400, "bad request")],
)
def test_embedded_rclone_binding_frees_rpc_response(monkeypatch, status_code, expected_error):
    """The ctypes wrapper frees every librclone response, including RPC errors."""
    calls = []

    class FakeFunction:  # pylint: disable=too-few-public-methods
        """Callable with the attributes ctypes uses for function signatures."""

        def __init__(self, callback):
            self.callback = callback
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.callback(*args)

    class FakeLibrary:  # pylint: disable=too-few-public-methods
        """Provide the exported librclone functions."""

        def __init__(self):
            self.output_buffers = []
            self.output_addresses = []
            # pylint: disable-next=invalid-name
            self.RcloneRPC = FakeFunction(self.rpc)
            # pylint: disable-next=invalid-name
            self.RcloneFreeString = FakeFunction(
                lambda value: calls.append(("free", ctypes.cast(value, ctypes.c_void_p).value))
            )
            # pylint: disable-next=invalid-name
            self.RcloneInitialize = FakeFunction(lambda: calls.append(("initialize",)))
            # pylint: disable-next=invalid-name
            self.RcloneFinalize = FakeFunction(lambda: calls.append(("finalize",)))

        def rpc(self, _method, _parameters):
            """Return a populated ctypes response structure."""
            # pylint: disable=protected-access
            response = embedded_rclone._RcloneRPCResult()
            body = b'{"error":"bad request"}' if status_code != 200 else b'{"ok":true}'
            output_buffer = ctypes.create_string_buffer(body)
            self.output_buffers.append(output_buffer)
            self.output_addresses.append(ctypes.addressof(output_buffer))
            setattr(
                response,
                "Output",
                ctypes.cast(output_buffer, embedded_rclone._RcloneRPCString),
            )
            setattr(response, "Status", status_code)
            return response

    library = FakeLibrary()
    monkeypatch.setattr(embedded_rclone, "CDLL", lambda _path: library)
    rclone = embedded_rclone.Rclone("unused")

    if expected_error is None:
        assert rclone.rpc("rc/noop") == {"ok": True}
    else:
        with pytest.raises(embedded_rclone.RcloneException, match=expected_error):
            rclone.rpc("rc/noop")
    assert calls[0] == ("initialize",)
    assert [call for call in calls if call[0] == "free"] == [("free", library.output_addresses[0])]
    rclone.close()
    assert calls[-1] == ("finalize",)


def test_embedded_rclone_allows_concurrent_calls_and_waits_before_finalize(monkeypatch):
    """Independent RC calls overlap while close waits for all active native calls."""
    first_entered = Event()
    second_entered = Event()
    release_calls = Event()
    calls = []

    class FakeFunction:  # pylint: disable=too-few-public-methods
        """Callable with the attributes ctypes uses for function signatures."""

        def __init__(self, callback):
            self.callback = callback
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.callback(*args)

    class FakeLibrary:  # pylint: disable=too-few-public-methods,invalid-name,protected-access
        """Provide concurrent fake RPC responses."""

        def __init__(self):
            self.output_buffers = []
            self.RcloneRPC = FakeFunction(self.rpc)
            self.RcloneFreeString = FakeFunction(lambda _value: None)
            self.RcloneInitialize = FakeFunction(lambda: None)
            self.RcloneFinalize = FakeFunction(lambda: calls.append("finalize"))

        def rpc(self, _method, _parameters):
            """Hold native calls open until both have entered."""
            if not first_entered.is_set():
                first_entered.set()
            else:
                second_entered.set()
            assert release_calls.wait(5)
            output_buffer = ctypes.create_string_buffer(b'{"ok":true}')
            self.output_buffers.append(output_buffer)
            response = embedded_rclone._RcloneRPCResult()
            setattr(
                response,
                "Output",
                ctypes.cast(output_buffer, embedded_rclone._RcloneRPCString),
            )
            setattr(response, "Status", 200)
            return response

    library = FakeLibrary()
    monkeypatch.setattr(embedded_rclone, "CDLL", lambda _path: library)
    rclone = embedded_rclone.Rclone("unused")

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(rclone.rpc, "rc/first")
        second = executor.submit(rclone.rpc, "rc/second")
        try:
            assert first_entered.wait(5)
            assert second_entered.wait(5)
            closer = executor.submit(rclone.close)
            assert not closer.done()
        finally:
            release_calls.set()
        assert first.result(timeout=5) == {"ok": True}
        assert second.result(timeout=5) == {"ok": True}
        closer.result(timeout=5)

    assert calls == ["finalize"]


@pytest.mark.parametrize("finalize_fails", [False, True])
# pylint: disable-next=too-many-locals
def test_concurrent_close_finalizes_only_once(monkeypatch, finalize_fails):
    """A second closer waits for the owner, including when finalization fails."""
    rpc_entered = Event()
    release_rpc = Event()
    first_waiting = Event()
    second_waiting = Event()
    calls = []

    class FakeFunction:  # pylint: disable=too-few-public-methods
        """Callable with the attributes ctypes uses for function signatures."""

        def __init__(self, callback):
            self.callback = callback
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.callback(*args)

    class FakeLibrary:  # pylint: disable=invalid-name,protected-access
        """Hold an RPC open and record finalization."""

        def __init__(self):
            self.buffer = ctypes.create_string_buffer(b'{"ok":true}')
            self.RcloneRPC = FakeFunction(self.rpc)
            self.RcloneFreeString = FakeFunction(lambda _value: None)
            self.RcloneInitialize = FakeFunction(lambda: None)
            self.RcloneFinalize = FakeFunction(self.finalize)

        def rpc(self, _method, _parameters):
            """Wait until both close callers are blocked."""
            rpc_entered.set()
            assert release_rpc.wait(5)
            response = embedded_rclone._RcloneRPCResult()
            setattr(response, "Output", ctypes.cast(self.buffer, embedded_rclone._RcloneRPCString))
            setattr(response, "Status", 200)
            return response

        def finalize(self):
            """Optionally fail after recording the finalization attempt."""
            calls.append("finalize")
            if finalize_fails:
                raise RuntimeError("finalize failed")

    monkeypatch.setattr(embedded_rclone, "CDLL", lambda _path: FakeLibrary())
    rclone = embedded_rclone.Rclone("unused")
    condition = rclone._rpc_condition  # pylint: disable=protected-access
    original_wait = condition.wait
    waiters = []

    def tracked_wait(*args, **kwargs):
        waiters.append(True)
        (first_waiting if len(waiters) == 1 else second_waiting).set()
        return original_wait(*args, **kwargs)

    monkeypatch.setattr(condition, "wait", tracked_wait)
    with ThreadPoolExecutor(max_workers=3) as executor:
        rpc = executor.submit(rclone.rpc, "rc/noop")
        try:
            assert rpc_entered.wait(5)
            first = executor.submit(rclone.close)
            assert first_waiting.wait(5)
            second = executor.submit(rclone.close)
            assert second_waiting.wait(5)
            with pytest.raises(RuntimeError, match="finalized"):
                rclone.rpc("rc/rejected")
        finally:
            release_rpc.set()
        assert rpc.result(timeout=5) == {"ok": True}
        if finalize_fails:
            with pytest.raises(RuntimeError, match="finalize failed"):
                first.result(timeout=5)
        else:
            first.result(timeout=5)
        second.result(timeout=5)

    rclone.close()
    assert calls == ["finalize"]
