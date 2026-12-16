"""
Tests für Resilienz gegen HAProxy-Idle-Timeouts (tecnativa/docker-socket-proxy).

Der Proxy schließt ruhende HTTP-Verbindungen nach 10 Minuten mit
``ChunkedEncodingError("Response ended prematurely")``. Diese Tests prüfen:

1. ``_wait_for_container`` überlebt mehrere Slice-Timeouts und Proxy-Drops,
   erkennt bereits beendete Container über ``reload()``, hält das Gesamt-Timeout
   ein, begrenzt schnelle Fehler-Schleifen und startet keine überlappenden
   ``container.wait()``-Worker im ``stream_pool``.
2. ``_stream_logs`` verbindet sich nach einem Idle-Disconnect mit
   ``timestamps=True`` und ``since=<last_ts_sec>`` ohne Zeilenverlust und ohne
   Duplikate neu (inkl. identischer Zeilen/Zellen-Events in derselben Sekunde,
   unvollständiger Zeilen über den Abbruch hinweg, stillem Container über viele
   Idle-Zyklen und abschließendem Drain nach Container-Exit).
"""

import asyncio
import threading
import time
from uuid import uuid4

import pytest
import requests.exceptions
from docker.errors import APIError

from app.executor import core as executor_core


# --- _wait_for_container ----------------------------------------------------

async def test_wait_survives_multiple_slice_timeouts_and_returns_exit_code(monkeypatch):
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_SLICE_SECONDS", 0.05)
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_BUFFER_SECONDS", 0.5)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_BACKOFF_BASE_SECONDS", 0.01)

    class _MultiSliceContainer:
        status = "running"
        attrs = {"State": {"ExitCode": 0}}

        def __init__(self):
            self.wait_calls = []
            self.reloads = 0

        def wait(self, timeout=None):
            self.wait_calls.append(timeout)
            if len(self.wait_calls) < 3:
                time.sleep(timeout)
                raise requests.exceptions.ReadTimeout("slice expired")
            return {"StatusCode": 0}

        def reload(self):
            self.reloads += 1

    container = _MultiSliceContainer()
    async with asyncio.timeout(2.0):
        result = await executor_core._wait_for_container(container, uuid4())

    assert result == {"StatusCode": 0}
    assert len(container.wait_calls) == 3
    assert all(t <= 0.05 + 1e-6 for t in container.wait_calls)
    assert container.reloads == 2


async def test_wait_recovers_from_premature_proxy_close_while_running_and_after_exit(monkeypatch):
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_SLICE_SECONDS", 1.0)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_STABLE_SECONDS", 0.01)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_BACKOFF_BASE_SECONDS", 0.01)

    class _ProxyDropContainer:
        def __init__(self):
            self.status = "running"
            self.attrs = {"State": {"ExitCode": 0}}
            self.calls = 0

        def wait(self, timeout=None):
            self.calls += 1
            time.sleep(0.02)
            raise requests.exceptions.ChunkedEncodingError("Response ended prematurely")

        def reload(self):
            # Beim zweiten Drop ist der Container inzwischen sauber beendet.
            if self.calls >= 2:
                self.status = "exited"
                self.attrs = {"State": {"ExitCode": 42}}

    container = _ProxyDropContainer()
    result = await executor_core._wait_for_container(container, uuid4())

    assert result == {"StatusCode": 42}
    assert container.calls == 2


async def test_wait_enforces_overall_timeout_deadline(monkeypatch):
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_SLICE_SECONDS", 0.05)
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_BUFFER_SECONDS", 0.2)

    class _ForeverRunningContainer:
        status = "running"
        attrs = {"State": {"ExitCode": 0}}

        def wait(self, timeout=None):
            time.sleep(timeout)
            raise requests.exceptions.ReadTimeout("slice expired")

        def reload(self):
            pass

    container = _ForeverRunningContainer()
    run_id = uuid4()

    async def _wait_with_deadline():
        async with asyncio.timeout(0.18):
            return await executor_core._wait_for_container(container, run_id)

    start = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await _wait_with_deadline()
    elapsed = time.monotonic() - start
    assert elapsed < 0.6


async def test_wait_bounds_rapid_early_failures_instead_of_spinning(monkeypatch):
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_SLICE_SECONDS", 5.0)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_STABLE_SECONDS", 60.0)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_MAX_RAPID_FAILURES", 3)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_BACKOFF_BASE_SECONDS", 0.01)

    class _BrokenWaitEndpointContainer:
        status = "running"
        attrs = {"State": {"ExitCode": 0}}

        def __init__(self):
            self.wait_calls = 0

        def wait(self, timeout=None):
            self.wait_calls += 1
            raise requests.exceptions.ChunkedEncodingError("Response ended prematurely")

        def reload(self):
            # /inspect klappt, aber /wait bricht sofort ab
            pass

    container = _BrokenWaitEndpointContainer()
    run_id = uuid4()
    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        await executor_core._wait_for_container(container, run_id)

    assert container.wait_calls == 3


async def test_wait_propagates_reload_daemon_error(monkeypatch):
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_SLICE_SECONDS", 5.0)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_BACKOFF_BASE_SECONDS", 0.01)

    class _DeadDaemonContainer:
        status = "running"
        attrs = {}

        def wait(self, timeout=None):
            raise requests.exceptions.ChunkedEncodingError("Response ended prematurely")

        def reload(self):
            raise APIError("proxy down")

    container = _DeadDaemonContainer()
    run_id = uuid4()
    with pytest.raises(APIError):
        await executor_core._wait_for_container(container, run_id)


async def test_wait_does_not_spawn_overlapping_workers_when_wait_stalls(monkeypatch):
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_SLICE_SECONDS", 0.04)
    monkeypatch.setattr(executor_core, "CONTAINER_WAIT_BUFFER_SECONDS", 0.04)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_POLL_INTERVAL_SECONDS", 0.03)

    release = threading.Event()

    class _StalledWaitContainer:
        status = "running"
        attrs = {"State": {"ExitCode": 0}}

        def __init__(self):
            self.wait_calls = 0
            self.reload_calls = 0

        def wait(self, timeout=None):
            self.wait_calls += 1
            release.wait(timeout=2.0)
            return {"StatusCode": 0}

        def reload(self):
            self.reload_calls += 1
            if self.reload_calls >= 2:
                self.status = "exited"
                self.attrs = {"State": {"ExitCode": 7}}
                release.set()

    container = _StalledWaitContainer()
    try:
        async with asyncio.timeout(2.0):
            result = await executor_core._wait_for_container(container, uuid4())
    finally:
        release.set()

    assert result == {"StatusCode": 7}
    assert container.wait_calls == 1, "Kein zweiter container.wait()-Worker darf gestartet werden"
    assert container.reload_calls >= 2


# --- _stream_logs Reconnect & Deduplizierung --------------------------------

async def test_stream_logs_reconnects_without_losing_or_duplicating_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(executor_core, "PROXY_STREAM_STABLE_SECONDS", 0.0)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_BACKOFF_BASE_SECONDS", 0.01)

    class _ReconnectingLogContainer:
        id = "0123456789ab"

        def __init__(self):
            self.status = "running"
            self.calls = []

        def reload(self):
            pass

        def logs(self, **kwargs):
            self.calls.append(kwargs)
            assert kwargs["timestamps"] is True
            if len(self.calls) == 1:
                def _first():
                    yield b"2026-12-16T00:00:10.100000000Z identisch\n"
                    yield b"2026-12-16T00:00:10.100000000Z identisch\n"
                    # Unvollständige Zeile beim Proxy-Abbruch
                    yield b"2026-12-16T00:00:10.200000000Z teil"
                    raise requests.exceptions.ChunkedEncodingError("Response ended prematurely")
                return _first()

            # Reconnect muss ab Sekunde 10 (Epoch) wiederaufsetzen
            assert kwargs["since"] == 1797379210
            def _second():
                # Überlappendes Replay derselben Sekunde + neue Zeilen
                yield b"2026-12-16T00:00:10.100000000Z identisch\n"
                yield b"2026-12-16T00:00:10.100000000Z identisch\n"
                yield b"2026-12-16T00:00:10.100000000Z identisch\n"  # 3. Vorkommen: neu!
                yield b"2026-12-16T00:00:10.200000000Z teil-komplett\n"
                yield b"2026-12-16T00:00:11.000000000Z danach\n"
            return _second()

    container = _ReconnectingLogContainer()
    log_file = tmp_path / "run.log"
    queue = asyncio.Queue()

    await asyncio.wait_for(
        executor_core._stream_logs(container, log_file, queue, uuid4()),
        timeout=5.0,
    )

    lines = [line.split("] ", 1)[1] for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert lines == ["identisch", "identisch", "identisch", "teil-komplett", "danach"]
    assert len(container.calls) == 2


async def test_stream_logs_drains_gap_when_container_exits_during_disconnect(tmp_path, monkeypatch):
    monkeypatch.setattr(executor_core, "PROXY_STREAM_STABLE_SECONDS", 0.0)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_BACKOFF_BASE_SECONDS", 0.01)

    class _ExitDuringDisconnectContainer:
        id = "0123456789ab"

        def __init__(self):
            self.status = "running"
            self.calls = []

        def reload(self):
            self.status = "exited"

        def logs(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs.get("stream"):
                def _stream():
                    yield b"2026-12-16T00:01:00.000000000Z vor-abbruch\n"
                    raise requests.exceptions.ChunkedEncodingError("Response ended prematurely")
                return _stream()

            # Abschließender nicht-folgender Drain ab last_ts_sec
            assert kwargs["follow"] is False
            assert kwargs["timestamps"] is True
            assert kwargs["since"] == 1797379260
            return (
                b"2026-12-16T00:01:00.000000000Z vor-abbruch\n"
                b"2026-12-16T00:01:00.500000000Z luecken-zeile\n"
                b"2026-12-16T00:01:02.000000000Z letzte-zeile\n"
            )

    container = _ExitDuringDisconnectContainer()
    log_file = tmp_path / "run.log"
    queue = asyncio.Queue()

    await asyncio.wait_for(
        executor_core._stream_logs(container, log_file, queue, uuid4()),
        timeout=5.0,
    )

    lines = [line.split("] ", 1)[1] for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert lines == ["vor-abbruch", "luecken-zeile", "letzte-zeile"]
    assert len(container.calls) == 2


async def test_stream_logs_silent_container_idle_disconnects_do_not_exhaust_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(executor_core, "PROXY_STREAM_STABLE_SECONDS", 0.02)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_MAX_RAPID_FAILURES", 2)
    monkeypatch.setattr(executor_core, "PROXY_STREAM_BACKOFF_BASE_SECONDS", 0.01)

    class _SilentThenChattyContainer:
        id = "0123456789ab"

        def __init__(self):
            self.status = "running"
            self.attempts = 0

        def reload(self):
            pass

        def logs(self, **kwargs):
            self.attempts += 1
            attempt = self.attempts

            def _gen():
                if attempt <= 4:
                    # Lange stille Verbindung (>= STABLE_SECONDS), dann Proxy-Drop ohne Bytes
                    time.sleep(0.03)
                    raise requests.exceptions.ChunkedEncodingError("Response ended prematurely")
                yield b"2026-12-16T00:45:00.000000000Z endlich-output\n"

            return _gen()

    container = _SilentThenChattyContainer()
    log_file = tmp_path / "run.log"
    queue = asyncio.Queue()

    await asyncio.wait_for(
        executor_core._stream_logs(container, log_file, queue, uuid4()),
        timeout=5.0,
    )

    lines = [line.split("] ", 1)[1] for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert lines == ["endlich-output"]
    assert container.attempts == 5
