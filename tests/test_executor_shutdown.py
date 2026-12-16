"""
Tests für den Shutdown-Pfad des Docker-Executors.

Drei Verhaltensweisen, die vorher fehlten:

1. ``graceful_shutdown`` stoppte Container nacheinander. Ein einzelner
   ``container.stop(timeout=30)`` blockiert bis zu 30 s plus dem Client-Timeout
   von docker-py (60 s) – bei Dockers Standard-Grace-Period von 10 s war der
   Prozess längst per SIGKILL weg, und alle übrigen Runs blieben unbearbeitet.
2. ``_re_attach_container`` brach seine Stream-Tasks mit ``cancel()`` ohne
   ``await`` ab. Das Entfernen des Containers rannte damit gegen das Aufräumen
   der Streams, und die letzten Logzeilen fehlten – ausgerechnet nach einer
   Crash-Recovery. Auf seinem Fehlerpfad blieben die Streams ganz verwaist.
3. Das Warten auf einen Stream-Task war unbegrenzt: ``asyncio.wait_for`` wartet
   auf das *Ende* der Cancellation. Ein Task, der sie nicht beantwortet – etwa
   weil ``close()`` des Docker-Sockets blockiert –, hielt damit den gesamten
   Abschlusspfad eines Runs auf. Umgekehrt versickerte ein Abbruch des Aufrufers
   im ``except CancelledError``.
"""

import asyncio
import threading
import time
from uuid import uuid4

import pytest

from app.core.config import config
from app.executor import core as executor_core
from app.models import PipelineRun, RunStatus


@pytest.fixture
def shutdown_budget():
    """Setzt GRACEFUL_SHUTDOWN_TIMEOUT temporär."""
    original = config.GRACEFUL_SHUTDOWN_TIMEOUT

    def _set(value):
        config.GRACEFUL_SHUTDOWN_TIMEOUT = value

    yield _set
    config.GRACEFUL_SHUTDOWN_TIMEOUT = original


@pytest.fixture
def tracked_containers(monkeypatch):
    """Isoliert das Container-Tracking und das zugehörige Lock vom Rest."""
    monkeypatch.setattr(executor_core, "_running_containers", {})
    # asyncio.Lock bindet sich an den Event-Loop des ersten Await.
    monkeypatch.setattr(executor_core, "_concurrency_lock", asyncio.Lock())
    return executor_core._running_containers


class _SlowContainer:
    """Container, dessen stop() eine feste Zeit im Worker-Thread blockiert."""

    def __init__(self, seconds, container_id="0123456789ab"):
        self.id = container_id
        self._seconds = seconds
        self.stopped = threading.Event()

    def stop(self, timeout=None):
        time.sleep(self._seconds)
        self.stopped.set()


class _FailingContainer:
    id = "0123456789ab"

    def stop(self, timeout=None):
        raise RuntimeError("daemon weg")


class _StubbornStream:
    """
    Stream-Task, der seine Cancellation ignoriert – wie ein Docker-Stream, der
    in einem blockierenden Read steht.

    Als Context-Manager, weil das Freigeben Pflicht ist: ein Task, der
    Cancellation dauerhaft ignoriert, hängt sonst beim Abräumen des Event-Loops.
    """

    async def __aenter__(self) -> asyncio.Task:
        self._release = asyncio.Event()
        self._started = asyncio.Event()
        self.task = asyncio.create_task(self._run())
        # Erst zurückgeben, wenn der Task wirklich läuft: ein noch nicht
        # gestarteter Task nimmt seine Cancellation sofort an und wäre damit
        # kein Hänger.
        await self._started.wait()
        return self.task

    async def __aexit__(self, *exc_info) -> None:
        self._release.set()
        await asyncio.wait_for(self.task, timeout=5)

    async def _run(self) -> None:
        self._started.set()
        while not self._release.is_set():
            try:
                await self._release.wait()
            except asyncio.CancelledError:
                pass  # ignoriert den Abbruch bewusst


def _running_run(session, name="demo"):
    run = PipelineRun(
        pipeline_name=name,
        status=RunStatus.RUNNING,
        log_file=f"/tmp/{uuid4()}.log",
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


# --- Graceful Shutdown -------------------------------------------------------

async def test_all_containers_are_stopped_within_the_budget(
    test_session, shutdown_budget, tracked_containers
):
    """
    Fünf Container à 0,4 s: parallel gut 0,4 s, nacheinander über 2 s. Das
    Budget liegt dazwischen – sequenziell würde der Test scheitern.
    """
    shutdown_budget(2)
    runs = [_running_run(test_session, f"p{i}") for i in range(5)]
    containers = [_SlowContainer(0.4) for _ in runs]
    for run, container in zip(runs, containers):
        tracked_containers[run.id] = container

    started = time.monotonic()
    await asyncio.wait_for(executor_core.graceful_shutdown(test_session), timeout=10)
    elapsed = time.monotonic() - started

    assert all(c.stopped.is_set() for c in containers), "nicht alle Container gestoppt"
    assert elapsed < 2, f"lief {elapsed:.2f}s – offenbar nacheinander"
    for run in runs:
        test_session.refresh(run)
        assert run.status == RunStatus.INTERRUPTED
        assert run.finished_at is not None


async def test_budget_is_honoured_and_unfinished_runs_stay_running(
    test_session, shutdown_budget, tracked_containers
):
    """
    Läuft ein Stop über das Budget, darf der Shutdown nicht mitwarten – und der
    Run muss auf RUNNING bleiben: nur so hängt sich die Zombie-Reconciliation
    beim nächsten Start wieder an den Container bzw. schreibt ihn fort.
    """
    shutdown_budget(1)
    quick_run = _running_run(test_session, "schnell")
    slow_run = _running_run(test_session, "langsam")
    quick = _SlowContainer(0.0)
    slow = _SlowContainer(30.0)
    tracked_containers[quick_run.id] = quick
    tracked_containers[slow_run.id] = slow

    started = time.monotonic()
    await asyncio.wait_for(executor_core.graceful_shutdown(test_session), timeout=10)
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"Shutdown wartete {elapsed:.2f}s auf den hängenden Container"
    test_session.refresh(quick_run)
    test_session.refresh(slow_run)
    assert quick_run.status == RunStatus.INTERRUPTED
    assert slow_run.status == RunStatus.RUNNING, (
        "Ein anderer Status würde die Zombie-Reconciliation überspringen"
    )
    assert slow_run.finished_at is None


async def test_stop_timeout_stays_below_the_budget(
    test_session, shutdown_budget, tracked_containers
):
    """Dockers SIGKILL-Frist muss ins Budget passen, sonst kommt keine Antwort."""
    shutdown_budget(8)
    run = _running_run(test_session)
    seen = {}

    class _RecordingContainer:
        id = "0123456789ab"

        def stop(self, timeout=None):
            seen["timeout"] = timeout

    tracked_containers[run.id] = _RecordingContainer()
    await asyncio.wait_for(executor_core.graceful_shutdown(test_session), timeout=10)

    assert 0 < seen["timeout"] < config.GRACEFUL_SHUTDOWN_TIMEOUT


async def test_failed_and_untracked_containers_become_warning(
    test_session, shutdown_budget, tracked_containers
):
    """Fehlgeschlagener Stop und nicht mehr getrackter Container: WARNING."""
    shutdown_budget(2)
    failing_run = _running_run(test_session, "fehler")
    untracked_run = _running_run(test_session, "untracked")
    tracked_containers[failing_run.id] = _FailingContainer()

    await asyncio.wait_for(executor_core.graceful_shutdown(test_session), timeout=10)

    test_session.refresh(failing_run)
    test_session.refresh(untracked_run)
    assert failing_run.status == RunStatus.WARNING
    assert untracked_run.status == RunStatus.WARNING


async def test_shutdown_without_running_runs_is_a_noop(
    test_session, shutdown_budget, tracked_containers
):
    shutdown_budget(2)
    await asyncio.wait_for(executor_core.graceful_shutdown(test_session), timeout=5)


# --- Streams beenden (normaler Run und Re-Attach) ----------------------------

@pytest.fixture
def no_flush_grace(monkeypatch):
    """Kürzt die Wartezeit, mit der der Stream seine letzten Zeilen schreibt."""
    monkeypatch.setattr(executor_core, "STREAM_FLUSH_GRACE_SECONDS", 0.0)


async def test_finalize_waits_for_the_stream_cleanup(tmp_path, no_flush_grace):
    """
    Der finally-Block des Stream-Tasks schliesst den Docker-Stream. Läuft der
    Aufrufer weiter, ohne darauf zu warten, schneidet das Entfernen des
    Containers ab, was noch nicht geschrieben war.
    """
    cleaned_up = threading.Event()

    async def _streaming():
        try:
            await asyncio.sleep(30)
        finally:
            cleaned_up.set()

    log_task = asyncio.create_task(_streaming())
    metrics_task = asyncio.create_task(_streaming())

    await asyncio.wait_for(
        executor_core._finalize_run_streams(
            log_task, metrics_task, None, tmp_path / "run.log", uuid4()
        ),
        timeout=5,
    )

    assert cleaned_up.is_set()
    assert log_task.done() and metrics_task.done()


async def test_finalize_survives_a_hanging_stream_task(tmp_path, no_flush_grace, caplog):
    """
    Ein Task, der die Cancellation ignoriert, darf den Shutdown nicht halten –
    muss aber auffallen: sein Docker-Stream belegt weiter einen Worker im
    Stream-Pool.
    """
    stop_timeout = 0.2

    async with _StubbornStream() as task:
        with caplog.at_level("WARNING", logger=executor_core.logger.name):
            stopper = asyncio.create_task(
                executor_core._stop_stream_task(task, uuid4(), "Log-Streaming", stop_timeout)
            )
            # asyncio.wait statt wait_for: bricht bei Ablauf nichts ab. Sonst
            # verdeckt der Abbruchversuch genau das, was hier geprüft wird.
            done, _ = await asyncio.wait({stopper}, timeout=2)

        assert done, "_stop_stream_task wartet unbegrenzt auf einen hängenden Stream-Task"
        assert any("Log-Streaming" in record.message for record in caplog.records), (
            "Ein hängender Stream-Task muss sichtbar sein"
        )


async def test_stop_stream_task_lets_an_outer_cancellation_through():
    """
    Ein Abbruch des Aufrufers darf im Warten auf den Stream-Task nicht
    versickern. Sonst läuft der Run-Task beim App-Shutdown weiter und schreibt
    Status, Downstream-Trigger und Retries fort – genau das, was der Shutdown
    gerade beendet.
    """
    async with _StubbornStream() as stream_task:
        waiter = asyncio.create_task(
            executor_core._stop_stream_task(stream_task, uuid4(), "Log-Streaming", 30.0)
        )
        # Kurz laufen lassen, damit der Waiter wirklich im Warten steht.
        await asyncio.sleep(0.05)
        assert not waiter.done()

        waiter.cancel()
        done, _ = await asyncio.wait({waiter}, timeout=2)

        assert done, "Der Waiter reagierte nicht auf den Abbruch"
        assert waiter.cancelled(), "Der Abbruch des Aufrufers wurde verschluckt"


async def test_re_attach_releases_its_streams_when_the_wait_fails(
    test_session, tracked_containers, monkeypatch
):
    """
    Bricht der Re-Attach ab – etwa weil container.wait() die Verbindung zum
    Daemon verliert –, dürfen Log- und Metrics-Task nicht weiterlaufen: sie
    belegen sonst bis zum Prozessende je einen Worker im Stream-Pool, und der
    Run bliebe dauerhaft als laufend getrackt.
    """
    cleaned_up = []

    class _FakePipeline:
        name = "reattach-fehler"
        metadata = type("Meta", (), {"cpu_soft_limit": None, "mem_soft_limit": None})()

    async def _never_ending(*args, **kwargs):
        try:
            await asyncio.sleep(30)
        finally:
            cleaned_up.append(True)

    class _ExplodingContainer:
        id = "0123456789ab"

        def wait(self, timeout=None):
            # Kurz blockieren wie ein echtes container.wait(): die Streams
            # laufen dann bereits, wenn die Verbindung abreisst.
            time.sleep(0.05)
            raise RuntimeError("Verbindung zum Docker-Daemon verloren")

    run = _running_run(test_session, "reattach-fehler")
    run.metrics_file = str(uuid4())
    test_session.add(run)
    test_session.commit()

    container = _ExplodingContainer()
    tracked_containers[run.id] = container
    monkeypatch.setattr(executor_core, "get_pipeline", lambda name: _FakePipeline())
    monkeypatch.setattr(executor_core, "_stream_logs", _never_ending)
    monkeypatch.setattr(executor_core, "_monitor_metrics", _never_ending)

    await asyncio.wait_for(
        executor_core._re_attach_container(run.id, container, test_session),
        timeout=10,
    )

    assert len(cleaned_up) == 2, "Log- und Metrics-Task laufen weiter"
    assert run.id not in tracked_containers, "Run gilt weiterhin als laufend"
    assert executor_core.get_log_queue(run.id) is None
    assert executor_core.get_metrics_queue(run.id) is None
    test_session.refresh(run)
    assert run.status == RunStatus.RUNNING, (
        "Ein anderer Status würde die Zombie-Reconciliation überspringen"
    )


async def test_remaining_logs_are_appended_before_removal(tmp_path):
    """Die letzten Zeilen holt nur container.logs(tail=…) – vor dem remove()."""
    log_file = tmp_path / "run.log"
    log_file.write_text("[2026-01-01 00:00:00.000] erste Zeile\n", encoding="utf-8")

    class _ContainerWithTail:
        id = "0123456789ab"

        def logs(self, **kwargs):
            assert kwargs.get("tail") == 1000
            return b"erste Zeile\nletzte Zeile vor dem Ende\n"

    await asyncio.wait_for(
        executor_core._recover_remaining_logs(_ContainerWithTail(), log_file, uuid4()),
        timeout=5,
    )

    content = log_file.read_text(encoding="utf-8")
    assert "erste Zeile" in content
    assert "letzte Zeile vor dem Ende" in content


async def test_re_attach_finalizes_streams_before_removing_the_container(
    test_session, tracked_containers, no_flush_grace, monkeypatch
):
    """
    Der Kern des Befunds: Re-Attach brach seine Tasks mit cancel() ohne await ab
    und entfernte den Container, während die Streams noch aufräumten.
    """
    order = []

    run = _running_run(test_session, "reattach")
    run.metrics_file = str(uuid4())
    test_session.add(run)
    test_session.commit()

    class _FakePipeline:
        name = "reattach"
        metadata = type("Meta", (), {"cpu_soft_limit": None, "mem_soft_limit": None})()

    async def _never_ending(*args, **kwargs):
        await asyncio.sleep(30)

    async def _record_finalize(log_task, metrics_task, *args, **kwargs):
        order.append("finalize")
        # Der echte _finalize_run_streams beendet die Tasks; der Stub muss das
        # auch tun, sonst laufen sie über das Testende hinaus.
        log_task.cancel()
        metrics_task.cancel()
        await asyncio.gather(log_task, metrics_task, return_exceptions=True)

    async def _record_remove(*args, **kwargs):
        order.append("remove")

    async def _noop_stats(*args, **kwargs):
        return None

    class _ExitedContainer:
        id = "0123456789ab"

        def wait(self, timeout=None):
            return {"StatusCode": 0}

    monkeypatch.setattr(executor_core, "get_pipeline", lambda name: _FakePipeline())
    monkeypatch.setattr(executor_core, "_stream_logs", _never_ending)
    monkeypatch.setattr(executor_core, "_monitor_metrics", _never_ending)
    monkeypatch.setattr(executor_core, "_finalize_run_streams", _record_finalize)
    monkeypatch.setattr(executor_core, "_remove_container", _record_remove)
    monkeypatch.setattr(executor_core, "_update_pipeline_stats", _noop_stats)

    await asyncio.wait_for(
        executor_core._re_attach_container(run.id, _ExitedContainer(), test_session),
        timeout=10,
    )

    assert order == ["finalize", "remove"], (
        f"Streams müssen vor dem Entfernen abgeschlossen sein, war: {order}"
    )
    test_session.refresh(run)
    assert run.status == RunStatus.SUCCESS


async def test_reconcile_reattaches_already_running_untracked_container(
    test_session, tracked_containers, monkeypatch
):
    """
    Nach einem Orchestrator-Neustart steht der Run in der DB bereits auf
    RUNNING, fehlt aber in _running_containers. reconcile_zombie_containers
    muss sich trotzdem wieder anhängen (und das idempotent, nicht doppelt).
    """
    run = _running_run(test_session, "already-running")

    class _RunningContainer:
        id = "abcdef123456"
        status = "running"
        labels = {"fastflow-run-id": str(run.id)}

    container = _RunningContainer()

    class _FakeDockerClient:
        class containers:
            @staticmethod
            def list(filters=None, all=True):
                return [container]

    reattach_calls = []

    async def _fake_reattach(rid, cont, session=None):
        reattach_calls.append((rid, cont, session))

    monkeypatch.setattr(executor_core, "_get_docker_client", lambda: _FakeDockerClient())
    monkeypatch.setattr(executor_core, "_re_attach_container", _fake_reattach)

    await executor_core.reconcile_zombie_containers(test_session)
    await asyncio.sleep(0)

    assert run.id in tracked_containers
    assert reattach_calls == [(run.id, container, None)]

    # Zweiter Aufruf darf keinen zweiten Re-Attach starten
    await executor_core.reconcile_zombie_containers(test_session)
    await asyncio.sleep(0)
    assert len(reattach_calls) == 1


async def test_re_attach_opens_and_closes_own_session_when_none_passed(
    test_session, tracked_containers, monkeypatch
):
    """
    startup.zombie_reconcile schließt seine Session direkt nach Return.
    _re_attach_container muss bei session=None eine eigene Session holen und
    im finally wieder schließen.
    """
    run = _running_run(test_session, "own-session")
    closed = []

    class _SessionProxy:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            closed.append(True)

    def _fake_get_session():
        yield _SessionProxy(test_session)

    class _FakePipeline:
        class metadata:
            cpu_soft_limit = None
            mem_soft_limit = None

    async def _never_ending(*args, **kwargs):
        await asyncio.sleep(30)

    async def _noop_finalize(log_task, metrics_task, *args, **kwargs):
        log_task.cancel()
        metrics_task.cancel()
        await asyncio.gather(log_task, metrics_task, return_exceptions=True)

    async def _noop(*args, **kwargs):
        return None

    class _ExitedContainer:
        id = "0123456789ab"

        def wait(self, timeout=None):
            return {"StatusCode": 0}

    monkeypatch.setattr(executor_core, "get_session", _fake_get_session)
    monkeypatch.setattr(executor_core, "get_pipeline", lambda name: _FakePipeline())
    monkeypatch.setattr(executor_core, "_stream_logs", _never_ending)
    monkeypatch.setattr(executor_core, "_monitor_metrics", _never_ending)
    monkeypatch.setattr(executor_core, "_finalize_run_streams", _noop_finalize)
    monkeypatch.setattr(executor_core, "_remove_container", _noop)
    monkeypatch.setattr(executor_core, "_update_pipeline_stats", _noop)

    await asyncio.wait_for(
        executor_core._re_attach_container(run.id, _ExitedContainer()),
        timeout=10,
    )

    assert closed == [True], "Eigene Session wurde nicht geschlossen"
    test_session.refresh(run)
    assert run.status == RunStatus.SUCCESS

