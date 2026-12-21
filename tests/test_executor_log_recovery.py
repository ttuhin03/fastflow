"""
Tests für das Nachlesen der letzten Logzeilen nach Container-Ende.

``_recover_remaining_logs`` lief früher nach jedem Run und hängte den kompletten
Docker-Log-Puffer ungefiltert an: ohne Zeitstempel-Präfix, mit
``FASTFLOW_SETUP_READY``. Weil der Vergleich gegen den schon gestreamten
(präfixierten) Inhalt nie passte, stand jede Zeile doppelt in der Logdatei.

Jetzt teilen sich Stream und Nachlesen einen ``_LogCursor``: Hat der Stream sein
Ende erreicht, entfällt das Nachlesen; sonst kommt nur, was danach fehlt, im
selben Format wie im Stream.
"""

import asyncio
import re
from uuid import uuid4

from app.executor import core as executor_core

_PREFIX_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\] ")

# 2026-12-16T00:00:10Z
_SEC_10 = 1797379210


def _file_lines(log_file):
    lines = log_file.read_text(encoding="utf-8").splitlines()
    for line in lines:
        assert _PREFIX_RE.match(line), f"Zeile ohne Zeitstempel-Präfix: {line!r}"
    return [_PREFIX_RE.sub("", line) for line in lines]


class _FakeContainer:
    id = "0123456789ab"
    status = "exited"

    def __init__(self, stream_chunks, buffered):
        self.stream_chunks = stream_chunks
        self.buffered = buffered
        self.buffered_calls = []

    def reload(self):
        pass

    def logs(self, **kwargs):
        if kwargs.get("stream"):
            chunks = list(self.stream_chunks)
            return iter(chunks)
        self.buffered_calls.append(kwargs)
        return self.buffered


_FULL_OUTPUT = (
    b"2026-12-16T00:00:09.000000000Z Installed 67 packages in 786ms\n"
    b"2026-12-16T00:00:09.500000000Z FASTFLOW_SETUP_READY\n"
    b"2026-12-16T00:00:10.100000000Z INFO __main__: Completed run\n"
)


async def test_completed_stream_is_not_duplicated_by_recovery(tmp_path):
    """Der Fall aus dem Bug-Report: Stream bis EOF, danach Finalisierung."""
    log_file = tmp_path / "run.log"
    container = _FakeContainer([_FULL_OUTPUT], _FULL_OUTPUT)
    cursor = executor_core._LogCursor()

    await asyncio.wait_for(
        executor_core._stream_logs(
            container, log_file, asyncio.Queue(), uuid4(), cursor=cursor
        ),
        timeout=5,
    )
    assert cursor.complete

    await executor_core._recover_remaining_logs(container, log_file, uuid4(), cursor)

    assert _file_lines(log_file) == [
        "Installed 67 packages in 786ms",
        "INFO __main__: Completed run",
    ]
    assert container.buffered_calls == [], "Vollständiger Stream braucht kein Nachlesen"


async def test_recovery_appends_only_lines_the_stream_missed(tmp_path):
    """Abgebrochener Stream: nur der fehlende Rest kommt dazu, im Stream-Format."""
    log_file = tmp_path / "run.log"
    log_file.write_text(
        "[2026-12-16 00:00:09.001] Installed 67 packages in 786ms\n"
        "[2026-12-16 00:00:10.101] Schritt 1\n",
        encoding="utf-8",
    )
    cursor = executor_core._LogCursor()
    for raw in (
        "2026-12-16T00:00:09.000000000Z Installed 67 packages in 786ms",
        "2026-12-16T00:00:09.500000000Z FASTFLOW_SETUP_READY",
        "2026-12-16T00:00:10.100000000Z Schritt 1",
    ):
        cursor.admit(*executor_core._split_docker_timestamp(raw))

    container = _FakeContainer(
        [],
        b"2026-12-16T00:00:10.100000000Z Schritt 1\n"
        b"2026-12-16T00:00:10.100000000Z Schritt 1\n"  # 2. Vorkommen: neu
        b"2026-12-16T00:00:11.000000000Z INFO __main__: Completed run\n",
    )

    await executor_core._recover_remaining_logs(container, log_file, uuid4(), cursor)

    assert container.buffered_calls == [
        {"stdout": True, "stderr": True, "timestamps": True, "since": _SEC_10}
    ]
    assert _file_lines(log_file) == [
        "Installed 67 packages in 786ms",
        "Schritt 1",
        "Schritt 1",
        "INFO __main__: Completed run",
    ]


async def test_recovery_respects_log_size_cap(tmp_path):
    """Wurde der Stream wegen LOG_MAX_SIZE_MB gekappt, darf nichts nachkommen."""
    log_file = tmp_path / "run.log"
    log_file.write_text("[2026-12-16 00:00:09.001] gekappt\n", encoding="utf-8")
    cursor = executor_core._LogCursor(capped=True)
    container = _FakeContainer([], _FULL_OUTPUT)

    await executor_core._recover_remaining_logs(container, log_file, uuid4(), cursor)

    assert _file_lines(log_file) == ["gekappt"]
    assert container.buffered_calls == []


async def test_recovery_without_streamed_lines_formats_like_the_stream(tmp_path):
    """Hat der Stream nichts geliefert, kommt der Puffer formatiert und ohne Marker."""
    log_file = tmp_path / "run.log"
    container = _FakeContainer([], _FULL_OUTPUT)

    await executor_core._recover_remaining_logs(container, log_file, uuid4())

    assert container.buffered_calls == [
        {"stdout": True, "stderr": True, "timestamps": True, "tail": 1000}
    ]
    assert _file_lines(log_file) == [
        "Installed 67 packages in 786ms",
        "INFO __main__: Completed run",
    ]
