"""
Docker Container Execution Module.

Dieses Modul verwaltet die Ausführung von Pipeline-Containers über einen
sicheren Docker-Socket-Proxy (tecnativa/docker-socket-proxy).

Hauptfunktionen:
- Container-Start mit Resource-Limits (CPU/RAM Hard/Soft Limits)
- Log-Streaming und Persistenz (asynchron, Echtzeit)
- Metrics-Monitoring (CPU/RAM) mit Live-Streaming via SSE
- Container-Cleanup und Error-Handling (OOM Detection, Exit-Code-Klassifizierung)
- Pre-Heating für UV-Cache (optional)

Sicherheit:
- Alle Docker-API-Zugriffe erfolgen über docker-socket-proxy
- Proxy filtert und erlaubt nur konfigurierte Operationen
- Kein direkter Zugriff auf Docker-Socket

Architektur:
- Asynchrone Tasks für Log-Streaming und Metrics-Monitoring
- Getrennte Thread-Pools für synchrone Docker-API-Calls (app.executor.thread_pools):
  stream_pool für Calls, die über die Laufzeit eines Runs blockieren (Log-/Stats-
  Stream, container.wait), control_pool für kurze Control-Calls (run/stop/kill/
  remove). Ohne diese Trennung blockieren drei Worker pro Run den gemeinsamen
  Pool, und Abbrechen/Aufräumen kommt nicht mehr durch.
- Queue-basiertes SSE-Streaming für Live-Updates
"""

import asyncio
import json
from collections import Counter, OrderedDict
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, Optional, List, Any, AsyncGenerator, Tuple
from uuid import UUID, uuid4

import docker
from docker.errors import DockerException, APIError, ImageNotFound, NotFound
import requests.exceptions
from sqlalchemy import text
from sqlmodel import Session, select, update
import urllib3.exceptions

from app.core.config import config
from app.metrics_prometheus import track_run_started, track_run_finished
from app.resilience import circuit_docker, CircuitBreakerOpenError
from app.models import Pipeline, PipelineDailyStat, PipelineRun, RunStatus
from app.services.pipeline_discovery import DiscoveredPipeline, get_pipeline
from app.services.downstream_triggers import get_downstream_pipelines_to_trigger
from app.services.run_env import secret_env_keys
from app.resilience.retry_strategy import wait_for_retry
from app.core.database import get_session
from app.git_sync.sync import get_current_git_info
# Notebook-Zellen-Protokoll und dessen gepufferte Persistenz (nb_runner.py)
from app.executor.cell_logs import (
    PREFIX_CELL_END,
    PREFIX_CELL_OUTPUT,
    PREFIX_CELL_START,
    CellLogBuffer,
)
from app.executor.thread_pools import control_pool, stream_pool
from app.executor.worker_runtime import (
    WORKER_APP_MOUNT,
    WORKER_ROUTE_FILE,
    WORKER_SHARED_MOUNT,
    WORKER_UV_CACHE_DIR,
    WORKER_UV_PYTHON_DIR,
    resolve_shared_pipelines_dir,
    sanitize_tmpfs_size,
    worker_base_env,
    worker_container_user,
)

logger = logging.getLogger(__name__)

LOG_FILE_FLUSH_INTERVAL_SECONDS = 0.25
"""
Höchstabstand zwischen zwei ``flush()`` auf die Log-Datei.

Vorher wurde nach jeder Zeile geflusht — über aiofiles ist das ein Thread-Hop
plus Syscall pro Zeile, bei geschwätzigen Pipelines zehntausende pro Sekunde. Der
Live-Pfad der UI ist ohnehin die SSE-Queue, nicht die Datei; für sie genügt es,
regelmäßig statt sofort zu schreiben.
"""

# Docker Client (wird beim App-Start initialisiert)
_docker_client: Optional[docker.DockerClient] = None

# Concurrency-Tracking
_running_containers: Dict[UUID, docker.models.containers.Container] = {}
_concurrency_lock = asyncio.Lock()
_reattach_tasks: set[asyncio.Task] = set()

# Log-Queues für SSE-Streaming (pro Run-ID)
_log_queues: Dict[UUID, asyncio.Queue] = {}

# Metrics-Queues für SSE-Streaming (pro Run-ID)
_metrics_queues: Dict[UUID, asyncio.Queue] = {}

# Pre-Heating-Locks (pro Pipeline-Name, LRU-begrenzt gegen Memory-Leak)
_PRE_HEATING_LOCKS_MAX = 256
_pre_heating_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()

# Wartezeit zwischen zwei Versuchen, einen Container zu entfernen (wächst linear)
CONTAINER_REMOVE_RETRY_DELAY_SECONDS = 1.0
CONTAINER_REMOVE_ATTEMPTS = 3

# Puffer im Shutdown-Budget zwischen Dockers SIGKILL an den Container und dem
# Ende des Gesamtbudgets, damit die Antwort noch ankommt
SHUTDOWN_STOP_RESERVE_SECONDS = 2

# Pause nach Container-Ende, damit der Log-Stream die letzten Zeilen noch schreibt
STREAM_FLUSH_GRACE_SECONDS = 0.5
# Begrenztes Warten auf das Ende der Stream-Tasks nach ihrem Abbruch
LOG_TASK_SHUTDOWN_TIMEOUT_SECONDS = 2.0
METRICS_TASK_SHUTDOWN_TIMEOUT_SECONDS = 1.0

# Slice-Größe für container.wait(): unterhalb von HAProxys 10m-Idle-Timeout in
# tecnativa/docker-socket-proxy, damit langlaufende Runs nicht bei 600s mit
# ChunkedEncodingError("Response ended prematurely") abbrechen.
CONTAINER_WAIT_SLICE_SECONDS = 300.0
CONTAINER_WAIT_BUFFER_SECONDS = 10.0
# Verbindungen, die mindestens so lange offen blieben, gelten als gesunde
# Idle-Disconnects (z. B. HAProxy-Timeout) und zählen nicht als Rapid-Failure.
PROXY_STREAM_STABLE_SECONDS = 60.0
PROXY_STREAM_MAX_RAPID_FAILURES = 5
PROXY_STREAM_BACKOFF_BASE_SECONDS = 1.0
PROXY_STREAM_POLL_INTERVAL_SECONDS = 2.0

_DOCKER_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})$"
)

_WAIT_TRANSIENT_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ConnectionError,
    urllib3.exceptions.ProtocolError,
)

# Marker für setup_duration: wird vor main.py ausgegeben, in Logs/SSE herausgefiltert
SETUP_READY_MARKER = "FASTFLOW_SETUP_READY"

# Wrapper-Code für -c: print(Marker), dann main.py via runpy (CWD, sys.argv, __main__)
_SETUP_READY_WRAPPER = (
    "print('FASTFLOW_SETUP_READY', flush=True); "
    "import os, sys, runpy; "
    "os.chdir('/app'); "
    "sys.argv = ['main.py']; "
    "runpy.run_path('/app/main.py', run_name='__main__')"
)


def init_docker_client() -> None:
    """
    Initialisiert das Pipeline-Executor-Backend (Docker oder Kubernetes).
    
    Bei PIPELINE_EXECUTOR=kubernetes wird der K8s-Client initialisiert,
    sonst der Docker-Client (docker-socket-proxy).
    """
    if config.PIPELINE_EXECUTOR == "kubernetes":
        from app.executor import kubernetes_backend
        kubernetes_backend.init_kubernetes_client()
        return
    _init_docker_client_impl()


def _init_docker_client_impl() -> None:
    """Initialisiert den Docker-Client (nur bei PIPELINE_EXECUTOR=docker)."""
    global _docker_client
    
    try:
        # Docker-Client initialisieren - Verbindung über Proxy
        proxy_url = config.DOCKER_PROXY_URL
        _docker_client = docker.DockerClient(base_url=proxy_url)
        
        # Health-Check: Docker-Proxy-Verbindung prüfen
        _docker_client.ping()
        logger.info(f"Docker-Proxy-Verbindung erfolgreich ({proxy_url})")
        
        # Worker-Image prüfen/pullen
        _ensure_worker_image()
        
    except DockerException as e:
        error_msg = (
            f"Docker-Proxy ist nicht erreichbar ({config.DOCKER_PROXY_URL}): {e}. "
            "Stelle sicher, dass der docker-proxy Service läuft und erreichbar ist."
        )
        logger.error(error_msg)
        raise RuntimeError(error_msg) from e
    except Exception as e:
        error_msg = f"Unerwarteter Fehler bei Docker-Client-Initialisierung: {e}"
        logger.error(error_msg)
        raise RuntimeError(error_msg) from e


def _ensure_worker_image() -> None:
    """
    Prüft ob Worker-Image vorhanden ist und pullt es falls nötig.
    
    Raises:
        docker.errors.APIError: Wenn Image-Pull fehlschlägt
    """
    if _docker_client is None:
        raise RuntimeError("Docker-Client nicht initialisiert")
    
    try:
        # Prüfe ob Image lokal vorhanden ist
        _docker_client.images.get(config.WORKER_BASE_IMAGE)
        logger.info(f"Worker-Image vorhanden: {config.WORKER_BASE_IMAGE}")
        
    except ImageNotFound:
        # Image nicht vorhanden, versuche es zu pullen
        logger.info(f"Worker-Image nicht gefunden, starte Pull: {config.WORKER_BASE_IMAGE}")
        try:
            _docker_client.images.pull(config.WORKER_BASE_IMAGE)
            logger.info(f"Worker-Image erfolgreich gepullt: {config.WORKER_BASE_IMAGE}")
        except APIError as e:
            error_msg = (
                f"Fehler beim Pullen des Worker-Images {config.WORKER_BASE_IMAGE}: {e}. "
                "Stelle sicher, dass die Registry erreichbar ist."
            )
            logger.error(error_msg)
            raise RuntimeError(error_msg) from e


def _get_docker_client() -> docker.DockerClient:
    """
    Gibt den Docker-Client zurück.
    
    Returns:
        Docker-Client-Instanz
        
    Raises:
        RuntimeError: Wenn Docker-Client nicht initialisiert ist
    """
    if _docker_client is None:
        raise RuntimeError("Docker-Client nicht initialisiert. Rufe init_docker_client() auf.")
    return _docker_client


def _resolve_mount_source(mounts: List[Dict[str, Any]], container_path: str) -> Optional[str]:
    """
    Sucht in einer Docker-Mount-Liste den Host-Pfad zu einem Container-Pfad.

    WICHTIG: Mounts können sich überlappen (z. B. /app/data und /app/data/uv_python).
    Daher wird der *längste* passende Mount gewählt (longest prefix match) und der
    verbleibende Teilpfad an den Host-Pfad angehängt. Ohne beides liefert z. B.
    /app/data/uv_python fälschlich den Host-Pfad von /app/data – die Worker sehen
    dann ein anderes Verzeichnis als der Orchestrator.

    Args:
        mounts: Mount-Liste aus container.attrs["Mounts"]
        container_path: Container-interner Pfad (z.B. /app/data/uv_python)

    Returns:
        Absoluter Host-Pfad oder None, wenn kein Mount passt
    """
    best_destination: Optional[str] = None
    best_source: Optional[str] = None

    for mount in mounts:
        destination = mount.get("Destination")
        source = mount.get("Source")
        if not destination or not source or not os.path.isabs(source):
            continue
        # Trailing Slash normalisieren, damit "/" und "/app/data/" korrekt matchen
        normalized = destination.rstrip("/")
        if container_path == normalized or container_path.startswith(normalized + "/"):
            if best_destination is None or len(normalized) > len(best_destination):
                best_destination = normalized
                best_source = source

    if best_destination is None or best_source is None:
        return None

    remainder = container_path[len(best_destination):].lstrip("/")
    return str(Path(best_source) / remainder) if remainder else best_source


def _get_host_path_for_volume(
    client: docker.DockerClient,
    container_path: str,
    host_path_env: Optional[str]
) -> str:
    """
    Ermittelt den Host-Pfad für ein gemountetes Volume.

    Versucht zuerst, den Host-Pfad aus den Container-Volumes zu extrahieren (zuverlässigste Methode).
    Falls das nicht möglich ist, wird der host_path_env verwendet oder container_path als Fallback.

    Args:
        client: Docker-Client
        container_path: Container-interner Pfad (z.B. /app/pipelines)
        host_path_env: Host-Pfad aus Environment-Variable (optional)

    Returns:
        Absoluter Host-Pfad für Volume-Mounts
    """
    # Versuche zuerst, Host-Pfad aus Container-Volumes zu extrahieren (zuverlässigste Methode)
    try:
        # 1) Container-Name = HOSTNAME (Pod-Name in K8s); unter K8s heißen Docker-Container oft anders
        container_name = os.getenv("HOSTNAME", "fastflow-orchestrator")
        try:
            container = client.containers.get(container_name)
            source = _resolve_mount_source(container.attrs.get("Mounts", []), container_path)
            if source:
                logger.debug(f"Host-Pfad für {container_path} aus Volume extrahiert: {source}")
                return source
        except docker.errors.NotFound:
            pass

        # 2) Unter Kubernetes: Orchestrator-Container per Mount-Ziel finden (Docker-Name != Pod-Name)
        for container in client.containers.list(all=True):
            try:
                source = _resolve_mount_source(container.attrs.get("Mounts", []), container_path)
                if source:
                    logger.debug(
                        "Host-Pfad für %s aus Container %s extrahiert: %s",
                        container_path, container.name, source,
                    )
                    return source
            except Exception:
                continue
    except Exception as e:
        logger.debug(f"Fehler beim Extrahieren des Host-Pfads für {container_path}: {e}")
    
    # Fallback 1: Wenn host_path_env gesetzt ist und absolut ist, verwende es
    if host_path_env and os.path.isabs(host_path_env):
        logger.debug(f"Verwende absoluten Host-Pfad aus Environment: {host_path_env}")
        return host_path_env
    
    # Fallback 2: Für lokale Entwicklung außerhalb von Docker
    logger.warning(
        f"Konnte Host-Pfad für {container_path} nicht ermitteln. "
        f"Verwende container_path als Fallback. "
        f"Dies funktioniert nur für lokale Entwicklung außerhalb von Docker."
    )
    return str(Path(container_path).resolve())


def _convert_memory_to_bytes(memory_str: str) -> int:
    """
    Konvertiert Memory-String (z.B. "1g", "512m") zu Bytes.
    
    Args:
        memory_str: Memory-String (z.B. "1g", "512m", "1024")
    
    Returns:
        Memory in Bytes
        
    Raises:
        ValueError: Wenn Format ungültig ist
    """
    memory_str = memory_str.lower().strip()
    
    if memory_str.endswith("g"):
        return int(memory_str[:-1]) * 1024 * 1024 * 1024
    elif memory_str.endswith("m"):
        return int(memory_str[:-1]) * 1024 * 1024
    elif memory_str.endswith("k"):
        return int(memory_str[:-1]) * 1024
    else:
        # Angenommen Bytes
        return int(memory_str)


def _get_pre_heating_lock(pipeline_name: str) -> asyncio.Lock:
    """
    Gibt Lock für Pre-Heating-Operationen zurück (pro Pipeline).
    
    Args:
        pipeline_name: Name der Pipeline
    
    Returns:
        Lock für Pre-Heating-Operationen
    """
    if pipeline_name in _pre_heating_locks:
        _pre_heating_locks.move_to_end(pipeline_name)
    else:
        _pre_heating_locks[pipeline_name] = asyncio.Lock()
        if len(_pre_heating_locks) > _PRE_HEATING_LOCKS_MAX:
            _pre_heating_locks.popitem(last=False)
    return _pre_heating_locks[pipeline_name]


# Die Meldung landet als error_message im Fehler-Banner der Run-Detailseite.
# shutil.copytree sammelt bei ENOSPC einen Eintrag pro Datei ein — bei einer
# Pipeline mit dreistellig vielen Dateien sind das Dutzende Kilobyte, die weder
# das Banner noch die Spalte brauchen. Der vollständige Fehler samt Traceback
# steht im Orchestrator-Log.
INFRASTRUCTURE_ERROR_MESSAGE_CHARS = 2000
# Im Run-Log genügt der Hinweis, warum es leer ist; die Meldung selbst steht
# daneben im Banner.
_RUN_LOG_ERROR_EXCERPT_CHARS = 400


def mark_infrastructure_error(run: PipelineRun, error: BaseException) -> None:
    """
    Hält einen Infrastruktur-Fehler am Run fest: Fehlertyp, Meldung, Log-Hinweis.

    Der Aufrufer setzt Status und Exit-Code selbst und committet; diese Funktion
    schreibt nur in ``run.env_vars`` (MutableDict, siehe models.py) und hängt zwei
    Zeilen an das Run-Log.

    Letzteres, weil ein Infrastruktur-Fehler den Run meist trifft, *bevor* der
    Container läuft: Es gibt dann keine Container-Logs, die Detailseite zeigt
    einen leeren Log-Tab, und nichts darin sagt, warum. Der Hinweis nennt deshalb
    keinen Zeitpunkt — der Catch-all-Handler in _run_container_task greift auch
    nach dem Container-Start — sondern lässt die Zeilen oberhalb sprechen.
    """
    message = str(error)
    if len(message) > INFRASTRUCTURE_ERROR_MESSAGE_CHARS:
        message = (
            message[:INFRASTRUCTURE_ERROR_MESSAGE_CHARS].rstrip()
            + f"… (gekürzt, vollständig im Orchestrator-Log zu Run {run.id})"
        )
    # env_vars ist nullable. Der Default aus dem Modell greift nur für Objekte,
    # die in Python entstehen — eine Zeile mit SQL NULL lädt als None, und hier
    # kommt der Run aus session.get(). Ohne diesen Zweig würfe das Schreiben
    # unten TypeError, und zwar aus einem except-Block heraus: Der Commit
    # darunter käme nie, der Run bliebe auf RUNNING stehen. Also genau der
    # Zustand, den diese Funktion verhindern soll.
    if run.env_vars is None:
        run.env_vars = {}
    run.env_vars["_fastflow_error_type"] = "infrastructure_error"
    run.env_vars["_fastflow_error_message"] = message
    _append_infrastructure_error_to_run_log(run, message)


def _append_infrastructure_error_to_run_log(run: PipelineRun, message: str) -> None:
    """
    Hängt den Hinweis an die Log-Datei des Runs.

    Bewusst synchron: zwei Zeilen auf einem Fehlerpfad, der ohnehin gerade
    abbricht. Fehler beim Schreiben dürfen den Fehlerpfad nicht kapern — das Log
    ist hier die Zugabe, Fehlertyp und Meldung am Run sind die Hauptsache.
    """
    if not run.log_file:
        return
    excerpt = " ".join(message.split())[:_RUN_LOG_ERROR_EXCERPT_CHARS]
    try:
        log_path = Path(run.log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # errors="replace": Die Meldung stammt aus str(exc) und kann Surrogates
        # tragen (Bytes, die ein Client per surrogateescape dekodiert hat). Mit
        # dem strikten Default wäre der Hinweis genau dann nicht schreibbar,
        # wenn er am meisten erklärt.
        with open(log_path, "a", encoding="utf-8", errors="replace") as f:
            f.write(
                "[FastFlow] Run durch einen Infrastruktur-Fehler beendet, nicht durch "
                "die Pipeline selbst — stehen oberhalb keine Zeilen, ist er vor dem "
                "Container-Start gescheitert.\n"
                f"[FastFlow] Grund: {excerpt}\n"
            )
    # Bewusst breit: nicht nur OSError. Was hier hochkommt, kapert sonst den
    # Fehlerpfad und kostet den Fehlertyp am Run — die Hauptsache für die Zugabe.
    except Exception as e:
        logger.warning("Run-Log-Hinweis für Run %s nicht geschrieben: %s", run.id, e)


async def run_pipeline(
    name: str,
    env_vars: Optional[Dict[str, str]] = None,
    parameters: Optional[Dict[str, str]] = None,
    session: Optional[Session] = None,
    triggered_by: str = "manual",
    run_config_id: Optional[str] = None,
    inherited_secret_keys: Optional[List[str]] = None,
) -> PipelineRun:
    """
    Startet eine Pipeline mit optionalen Environment-Variablen und Parametern.
    
    Args:
        name: Name der Pipeline (muss existieren)
        env_vars: Dictionary mit Environment-Variablen (werden als Secrets injiziert)
        parameters: Dictionary mit Pipeline-Parametern (werden als Env-Vars injiziert)
        session: SQLModel Session (optional, wird intern erstellt wenn nicht vorhanden)
        triggered_by: Trigger-Quelle ("manual", "webhook", oder "scheduler", Standard: "manual")
        run_config_id: Optionale Run-Konfiguration aus pipeline.json schedules (z.B. prod, staging)
        inherited_secret_keys: Bei Retries die Secret-Keys des Vorgänger-Runs, dessen
            entschlüsselte Werte in env_vars stecken
    
    Returns:
        PipelineRun: Der erstellte PipelineRun-Datensatz mit Status PENDING
    
    Raises:
        ValueError: Wenn Pipeline nicht existiert oder deaktiviert ist
        RuntimeError: Wenn Concurrency-Limit erreicht ist oder Docker nicht verfügbar
    """
    if env_vars is None:
        env_vars = {}
    if parameters is None:
        parameters = {}
    
    # Pipeline-Metadaten laden
    pipeline = get_pipeline(name)
    if pipeline is None:
        raise ValueError(f"Pipeline nicht gefunden: {name}")
    
    # Prüfe ob Pipeline aktiviert ist
    if not pipeline.is_enabled():
        raise ValueError(f"Pipeline ist deaktiviert: {name}")
    
    # Datenbank-Session verwenden oder neue erstellen (für Concurrency- und max_instances-Check)
    if session is None:
        session_gen = get_session()
        session = next(session_gen)
        close_session = True
    else:
        close_session = False
    
    # Concurrency-Limit prüfen (Docker: laufende Container; K8s: RUNNING-Runs in DB)
    # Für Docker: Platzhalter sofort registrieren, um Race Conditions zu verhindern.
    run_id = uuid4()
    _placeholder_registered = False
    async with _concurrency_lock:
        if config.PIPELINE_EXECUTOR == "kubernetes":
            from sqlmodel import select, func
            count_stmt = select(func.count(PipelineRun.id)).where(PipelineRun.status == RunStatus.RUNNING)
            running_count = session.exec(count_stmt).one()
            if config.MAX_CONCURRENT_RUNS and running_count >= config.MAX_CONCURRENT_RUNS:
                if close_session:
                    session.close()
                raise RuntimeError(
                    f"Concurrency-Limit erreicht ({running_count}/{config.MAX_CONCURRENT_RUNS}). "
                    "Bitte warte bis ein Run abgeschlossen ist."
                )
        else:
            if len(_running_containers) >= config.MAX_CONCURRENT_RUNS:
                if close_session:
                    session.close()
                raise RuntimeError(
                    f"Concurrency-Limit erreicht ({config.MAX_CONCURRENT_RUNS}). "
                    "Bitte warte bis ein Run abgeschlossen ist."
                )
            _running_containers[run_id] = None
            _placeholder_registered = True
    
    try:
        # Pipeline-spezifisches max_instances-Limit prüfen
        max_instances = getattr(pipeline.metadata, "max_instances", None)
        if max_instances is not None and max_instances > 0:
            from sqlmodel import select, func
            count_stmt = (
                select(func.count(PipelineRun.id))
                .where(PipelineRun.pipeline_name == name)
                .where(PipelineRun.status.in_([RunStatus.PENDING, RunStatus.RUNNING]))
            )
            running_count = session.exec(count_stmt).one()
            if running_count >= max_instances:
                raise RuntimeError(
                    f"Max-Instanzen-Limit für Pipeline '{name}' erreicht ({running_count}/{max_instances}). "
                    "Bitte warte bis ein Run abgeschlossen ist."
                )

        # Pre-Heating-Lock abrufen (wenn Pre-Heating aktiv ist)
        pre_heating_lock = _get_pre_heating_lock(name)
        # Secrets aus Datenbank abrufen - nur die Keys, die diese Pipeline in pipeline.json
        # (Feld "secrets") explizit als benoetigt deklariert hat (Least-Privilege; verhindert,
        # dass jede Pipeline standardmäßig Zugriff auf die Secrets aller anderen Pipelines erhält).
        from app.services.secrets import get_parameter_keys, get_secrets_by_keys, decrypt
        allowed_secret_keys = list(getattr(pipeline.metadata, "secrets", None) or [])
        all_secrets = get_secrets_by_keys(session, allowed_secret_keys)
        
        # Run-Konfiguration aus schedules (falls run_config_id gesetzt)
        schedule_config: Optional[Dict[str, Any]] = None
        if run_config_id and getattr(pipeline.metadata, "schedules", None):
            for s in pipeline.metadata.schedules:
                if s.get("id") == run_config_id:
                    schedule_config = s
                    break
        
        # Environment-Variablen zusammenführen
        # 1. Default-Env-Vars aus Pipeline-Metadaten
        merged_env_vars = pipeline.metadata.default_env.copy()
        # 2. Schedule-spezifische default_env (überschreibt/ergänzt)
        if schedule_config and schedule_config.get("default_env"):
            merged_env_vars.update(schedule_config["default_env"])
        # 3. Verschluesselte Env-Vars aus pipeline.json (Pipeline-Level)
        if getattr(pipeline.metadata, "encrypted_env", None):
            for env_key, ciphertext in pipeline.metadata.encrypted_env.items():
                try:
                    merged_env_vars[env_key] = decrypt(ciphertext)
                except ValueError as e:
                    logger.warning(
                        "encrypted_env: Eintrag '%s' fuer Pipeline '%s' konnte nicht entschluesselt werden: %s",
                        env_key, name, e,
                    )
        # 4. Schedule-spezifische encrypted_env (überschreibt bei gleichem Key)
        if schedule_config and schedule_config.get("encrypted_env"):
            for env_key, ciphertext in schedule_config["encrypted_env"].items():
                try:
                    merged_env_vars[env_key] = decrypt(ciphertext)
                except ValueError as e:
                    logger.warning(
                        "schedules[].encrypted_env: Eintrag '%s' fuer Pipeline '%s' (run_config_id=%s) konnte nicht entschluesselt werden: %s",
                        env_key, name, run_config_id, e,
                    )
        # 5. Secrets aus Datenbank (haben Vorrang)
        merged_env_vars.update(all_secrets)
        # 6. UI-spezifische Env-Vars und Parameter (haben Vorrang bei Duplikaten)
        merged_env_vars.update(env_vars)
        merged_env_vars.update(parameters)

        # Herkunft festhalten, solange sie noch bekannt ist: Im flachen Dict sind
        # Secrets nicht mehr von default_env zu unterscheiden. Ein überschriebener
        # Secret-Key bleibt Secret.
        secret_keys = set(getattr(pipeline.metadata, "encrypted_env", None) or {})
        secret_keys.update((schedule_config or {}).get("encrypted_env") or {})
        secret_keys.update(set(all_secrets) - get_parameter_keys(session, list(all_secrets)))
        secret_keys.update(inherited_secret_keys or [])
        
        # Git-HEAD im Pipeline-Repo auslesen (für Reproduzierbarkeit)
        git_sha, git_branch, git_commit_message = await asyncio.to_thread(
            get_current_git_info, config.PIPELINES_DIR
        )
        
        # PipelineRun-Datensatz erstellen (run_id wurde vor dem Lock generiert)
        run = PipelineRun(
            id=run_id,
            pipeline_name=name,
            status=RunStatus.PENDING,
            log_file=str(config.LOGS_DIR / f"{name}_{datetime.now(timezone.utc).isoformat()}.log"),
            env_vars=merged_env_vars,
            secret_env_keys=sorted(secret_keys & merged_env_vars.keys()),
            parameters=parameters,
            triggered_by=triggered_by,
            run_config_id=run_config_id,
            git_sha=git_sha,
            git_branch=git_branch,
            git_commit_message=git_commit_message,
        )
        
        session.add(run)
        session.commit()
        session.refresh(run)

        setup_start = time.time()
        if config.PIPELINE_EXECUTOR == "kubernetes":
            from app.executor import kubernetes_backend
            asyncio.create_task(
                kubernetes_backend.run_container_task(
                    run.id,
                    pipeline,
                    merged_env_vars,
                    pre_heating_lock,
                )
            )
        else:
            asyncio.create_task(
                _run_container_task(
                    run.id,
                    pipeline,
                    merged_env_vars,
                    pre_heating_lock
                )
            )
        
        return run

    except Exception:
        if _placeholder_registered:
            async with _concurrency_lock:
                _running_containers.pop(run_id, None)
        raise
    finally:
        if close_session:
            session.close()


async def _run_container_task(
    run_id: UUID,
    pipeline: DiscoveredPipeline,
    env_vars: Dict[str, str],
    pre_heating_lock: asyncio.Lock
) -> None:
    """
    Hintergrund-Task für Container-Ausführung.
    
    Args:
        run_id: Run-ID
        pipeline: DiscoveredPipeline-Objekt
        env_vars: Zusammengeführte Environment-Variablen
        pre_heating_lock: Lock für Pre-Heating-Operationen
    """
    from app.core.database import get_session
    
    container = None
    log_file_path = None
    metrics_file_path = None
    route_file_path: Optional[Path] = None
    
    # Session für diese Task erstellen
    session_gen = get_session()
    session = next(session_gen)
    
    try:
        # Run-Objekt aus DB abrufen
        run = session.get(PipelineRun, run_id)
        if not run:
            logger.error(f"Run {run_id} nicht in Datenbank gefunden")
            return

        # Pro-Schedule-Overrides: aus run_config_id die Schedule-Config holen und effektive Limits/Timeout/Retry ermitteln
        schedule_config: Optional[Dict[str, Any]] = None
        if getattr(run, "run_config_id", None) and getattr(pipeline.metadata, "schedules", None):
            for s in pipeline.metadata.schedules:
                if s.get("id") == run.run_config_id:
                    schedule_config = s
                    break
        _cpu_hard = schedule_config.get("cpu_hard_limit") if schedule_config else None
        effective_cpu_hard_limit = _cpu_hard if _cpu_hard is not None else getattr(pipeline.metadata, "cpu_hard_limit", None)
        _mem_hard = schedule_config.get("mem_hard_limit") if schedule_config else None
        effective_mem_hard_limit = _mem_hard if _mem_hard is not None else getattr(pipeline.metadata, "mem_hard_limit", None)
        _cpu_soft = schedule_config.get("cpu_soft_limit") if schedule_config else None
        effective_cpu_soft_limit = _cpu_soft if _cpu_soft is not None else getattr(pipeline.metadata, "cpu_soft_limit", None)
        _mem_soft = schedule_config.get("mem_soft_limit") if schedule_config else None
        effective_mem_soft_limit = _mem_soft if _mem_soft is not None else getattr(pipeline.metadata, "mem_soft_limit", None)
        _tmpfs_size = schedule_config.get("tmpfs_size") if schedule_config else None
        effective_tmpfs_size = sanitize_tmpfs_size(
            _tmpfs_size if _tmpfs_size is not None else getattr(pipeline.metadata, "tmpfs_size", None)
        )
        _timeout = schedule_config.get("timeout") if schedule_config else None
        if _timeout is not None:
            effective_timeout = None if _timeout == 0 else _timeout
        else:
            t = pipeline.get_timeout()
            effective_timeout = None if t == 0 else t
        _retry = schedule_config.get("retry_attempts") if schedule_config else None
        effective_retry_attempts = _retry if _retry is not None else getattr(pipeline.metadata, "retry_attempts", None)
        _retry_strat = schedule_config.get("retry_strategy") if schedule_config else None
        effective_retry_strategy = _retry_strat if _retry_strat is not None else getattr(pipeline.metadata, "retry_strategy", None)
        
        # Warte auf Pre-Heating-Lock (falls Pre-Heating aktiv ist)
        if config.UV_PRE_HEAT:
            async with pre_heating_lock:
                # Pre-Heating läuft oder ist abgeschlossen
                pass
        
        # Benötigte Python-Version sicherstellen (auch bei nicht-Standard-Version),
        # damit Runs nicht fehlschlagen wenn z. B. nach Pipeline-Änderung kein Sync lief
        py_version = pipeline.get_python_version()
        try:
            from app.git_sync.sync import ensure_python_version
            # Stream-Pool: fehlt der Interpreter, startet uv einen Download, der
            # Minuten dauern kann — das darf keinen Control-Worker belegen.
            await stream_pool.run(lambda: ensure_python_version(py_version))
        except Exception as e:
            logger.warning("Sicherstellen der Python-Version %s fehlgeschlagen: %s", py_version, e)
        
        # Log-Datei-Pfad aus Run-Objekt verwenden
        log_file_path = Path(run.log_file)
        log_file_path.parent.mkdir(parents=True, exist_ok=True)
        # Leere Log-Datei erstellen, damit der Endpoint sie finden kann
        if not log_file_path.exists():
            log_file_path.touch()
        
        # Metrics-Datei-Pfad erstellen
        metrics_file_path = Path(config.LOGS_DIR / f"{run_id}_metrics.jsonl")
        
        # Queue für Log-Streaming erstellen
        log_queue = asyncio.Queue()
        _log_queues[run_id] = log_queue
        
        # Queue für Metrics-Streaming erstellen
        metrics_queue = asyncio.Queue()
        _metrics_queues[run_id] = metrics_queue
        
        # Container-Start vorbereiten
        client = _get_docker_client()
        
        # Resource-Limits (Pipeline oder pro-Schedule-Override)
        cpu_hard_limit = effective_cpu_hard_limit
        mem_hard_limit = effective_mem_hard_limit
        
        # Container-Konfiguration
        # Host-Pfade für Volume-Mounts verwenden (falls in Docker-Container)
        # WICHTIG: Host-Pfade müssen absolut sein und vom Host-System stammen, nicht vom Container
        # Versuche, Host-Pfade aus den gemounteten Volumes zu extrahieren
        pipelines_base_path = _get_host_path_for_volume(
            client, str(config.PIPELINES_DIR), config.PIPELINES_HOST_DIR
        )
        # Mount spezifisches Pipeline-Verzeichnis (nicht gesamtes pipelines-Verzeichnis)
        pipeline_host_path = str(Path(pipelines_base_path) / pipeline.name)
        uv_cache_host_path = _get_host_path_for_volume(
            client, str(config.UV_CACHE_DIR), config.UV_CACHE_HOST_DIR
        )
        uv_python_host_path = _get_host_path_for_volume(
            client, str(config.UV_PYTHON_INSTALL_DIR), config.UV_PYTHON_INSTALL_HOST_DIR
        )
        
        # Route-File für FASTFLOW_ROUTE_FILE: liegt in LOGS_DIR/routes/{run_id}.route
        # Datei im Container-Pfad anlegen/lesen/löschen, Host-Pfad nur für den Docker-Bind-Mount verwenden
        routes_dir = config.LOGS_DIR / "routes"
        routes_dir.mkdir(parents=True, exist_ok=True)
        route_file_path = routes_dir / f"{run_id}.route"
        route_file_path.touch()  # Muss vor dem Docker-Mount existieren
        logs_host_path = _get_host_path_for_volume(
            client, str(config.LOGS_DIR), config.LOGS_HOST_DIR
        )
        route_host_path = Path(logs_host_path) / "routes" / f"{run_id}.route"

        # Basis-Env für uv (Cache + Python-Install); env_vars/Secrets können überschreiben
        container_env = worker_base_env(env_vars)
        
        # Bei Notebook-Pipelines: Runner-Verzeichnis (app/runners) nach /runner mounten
        # /app rw, damit Pipelines Ausgabedateien (z. B. generierte XML/CSV) schreiben können
        volumes_dict: Dict[str, Dict[str, str]] = {
            pipeline_host_path: {"bind": WORKER_APP_MOUNT, "mode": "rw"},
            uv_cache_host_path: {"bind": WORKER_UV_CACHE_DIR, "mode": "rw"},
            uv_python_host_path: {"bind": WORKER_UV_PYTHON_DIR, "mode": "rw"},
            str(route_host_path): {"bind": WORKER_ROUTE_FILE, "mode": "rw"},
        }
        if resolve_shared_pipelines_dir(config.PIPELINES_DIR) is not None:
            shared_host_path = str(Path(pipelines_base_path) / "shared")
            volumes_dict[shared_host_path] = {"bind": WORKER_SHARED_MOUNT, "mode": "ro"}
        if pipeline.get_entry_type() == "notebook":
            runners_host_path = _get_host_path_for_volume(
                client, str(config.RUNNERS_DIR), config.RUNNERS_HOST_DIR
            )
            # Nur mounten wenn echter Host-Pfad (z. B. Docker Compose). In K8s ist
            # app/runners nur im Image – kein Volume; Worker-Image enthält /runner.
            if not runners_host_path.strip().startswith("/app"):
                volumes_dict[runners_host_path] = {"bind": "/runner", "mode": "ro"}

        # Container-Konfiguration für docker-socket-proxy
        container_config = {
            "image": config.WORKER_BASE_IMAGE,
            "command": _build_container_command(pipeline),
            "environment": container_env,
            # Volumes als Dictionary (korrektes Format für docker Python library)
            "volumes": volumes_dict,
            "labels": {
                "fastflow-run-id": str(run_id),
                "fastflow-pipeline": pipeline.name
            },
            "user": worker_container_user(),
            "read_only": True,
            "tmpfs": {"/tmp": f"size={effective_tmpfs_size}"},
            "auto_remove": False,  # Wird manuell entfernt
            "detach": True,
            "log_config": {
                "type": "json-file",
                "config": {
                    "max-size": "10m",
                    "max-file": "3"
                }
            }
        }
        
        # Hard Limits setzen (wenn in Metadaten definiert)
        if mem_hard_limit:
            mem_bytes = _convert_memory_to_bytes(mem_hard_limit)
            container_config["mem_limit"] = mem_bytes
            container_config["memswap_limit"] = mem_bytes  # Verhindert Swapping
        
        if cpu_hard_limit:
            # CPU-Limit in nano_cpus (1 Kern = 1e9 nano_cpus)
            container_config["nano_cpus"] = int(cpu_hard_limit * 1e9)
        
        # Container starten (mit Circuit Breaker gegen Docker-Proxy-Ausfälle)
        logger.info(
            f"Starte Container für Run {run_id} (Pipeline: {pipeline.name}, "
            f"CPU-Limit: {cpu_hard_limit or 'unbegrenzt'}, RAM-Limit: {mem_hard_limit or 'unbegrenzt'})"
        )
        try:
            def _run_with_circuit_breaker():
                return circuit_docker.call(lambda: client.containers.run(**container_config))

            # Stream-Pool: docker-py zieht bei ImageNotFound selbsttätig das Image
            # (ContainerCollection.run), das kann Minuten dauern. Der Run hält seinen
            # Concurrency-Slot bereits, seine Stream-Worker laufen noch nicht – der
            # Call passt also ins eigene Budget und hält den Control-Pool frei.
            container = await stream_pool.run(_run_with_circuit_breaker)
            setup_start = time.time()  # Ende: wenn SETUP_READY_MARKER im Log erscheint
        except CircuitBreakerOpenError as e:
            logger.error("Docker Circuit Breaker offen: %s", e)
            raise RuntimeError(str(e)) from e
        except APIError as e:
            # Infrastructure-Fehler: Docker-Proxy blockiert Request
            logger.error(
                f"Infrastructure-Fehler bei Container-Erstellung für Run {run_id}: {e}. "
                f"Prüfe docker-proxy Konfiguration (POST=1, CONTAINERS=1, VOLUMES=1)."
            )
            raise
        
        logger.info(f"Container {container.id[:12]} erfolgreich gestartet für Run {run_id}")
        
        # Container in Tracking-Dictionary speichern
        async with _concurrency_lock:
            _running_containers[run_id] = container
        
        # Status auf RUNNING setzen
        run.status = RunStatus.RUNNING
        session.add(run)
        session.commit()
        
        # Prometheus-Metriken: Run gestartet
        try:
            track_run_started(pipeline.name)
        except Exception as e:
            logger.debug(f"Prometheus track_run_started fehlgeschlagen: {e}")
        
        # WICHTIG: Log-Streaming SOFORT starten, damit keine Logs verloren gehen
        # Laut IMPLEMENTATION_PLAN sollen Logs während des gesamten Container-Laufs gestreamt werden
        logger.debug(f"Starte Log-Streaming für Run {run_id}")
        first_log_event = asyncio.Event()
        log_cursor = _LogCursor()
        log_task = asyncio.create_task(
            _stream_logs(
                container, log_file_path, log_queue, run_id, first_log_event,
                cursor=log_cursor,
            )
        )
        
        logger.debug(f"Starte Metrics-Monitoring für Run {run_id}")
        metrics_task = asyncio.create_task(
            _monitor_metrics(
                container,
                metrics_file_path,
                metrics_queue,
                pipeline,
                run_id,
                session,
                env_vars,
                cpu_soft_limit=effective_cpu_soft_limit,
                mem_soft_limit=effective_mem_soft_limit,
            )
        )
        
        # UV-Version parallel, setup_duration = Zeit Container-Start bis SETUP_READY_MARKER
        uv_version_task = asyncio.create_task(_get_uv_version(container))
        try:
            await asyncio.wait_for(first_log_event.wait(), timeout=60.0)
            setup_duration = time.time() - setup_start
        except asyncio.TimeoutError:
            setup_duration = None

        uv_version = await uv_version_task
        run.uv_version = uv_version
        run.setup_duration = setup_duration
        session.add(run)
        session.commit()
        
        # Pipeline- oder Schedule-spezifisches Timeout
        timeout = effective_timeout or config.CONTAINER_TIMEOUT
        
        # Container-Wait in Slices (< HAProxy 10m-Timeout) mit optionalem Gesamt-Timeout
        if timeout:
            try:
                async with asyncio.timeout(timeout):
                    exit_code = await _wait_for_container(container, run_id)
            except asyncio.TimeoutError as timeout_exc:
                # Timeout erreicht, Container killen
                logger.warning(
                    f"Container-Timeout erreicht für Run {run_id} ({timeout_exc.__class__.__name__}), kille Container"
                )
                try:
                    # Control-Pool: der Kill muss auch durchkommen, wenn alle
                    # Stream-Worker belegt sind. shield, damit ein Abbruch des
                    # Run-Tasks (z. B. App-Shutdown) den Kill nicht überspringt –
                    # vorher war der Call synchron und lief immer zu Ende.
                    await asyncio.shield(control_pool.run(container.kill))
                except Exception as kill_err:
                    logger.warning(f"Container-Kill nach Timeout fehlgeschlagen für Run {run_id}: {kill_err}")
                exit_code = {"StatusCode": -1}  # Timeout-Exit-Code
        else:
            # Kein Gesamt-Timeout, aber weiterhin in Slices warten (HAProxy-Idle-Timeout)
            exit_code = await _wait_for_container(container, run_id)
        
        # Streaming beenden und die letzten Logzeilen retten, bevor der
        # Container entfernt wird
        await _finalize_run_streams(
            log_task, metrics_task, container, log_file_path, run_id,
            log_cursor=log_cursor,
        )
        
        # Exit-Code extrahieren
        exit_code_value = exit_code.get("StatusCode", -1) if isinstance(exit_code, dict) else exit_code

        # Route-File lesen (sofort nach Exit, bevor Cleanup greifen könnte)
        _route: Optional[str] = None
        try:
            if route_file_path.exists():
                content = route_file_path.read_text(encoding="utf-8").strip()
                if content:
                    _route = content
                route_file_path.unlink(missing_ok=True)
        except Exception as _route_err:
            logger.debug("Route-File konnte nicht gelesen werden für Run %s: %s", run_id, _route_err)

        # OOM Detection: Prüfe container.attrs["State"]["OOMKilled"] und exit_code 137
        oom_killed = False
        if container:
            try:
                await control_pool.run(container.reload)
                oom_killed = container.attrs.get("State", {}).get("OOMKilled", False)
            except Exception as e:
                logger.warning(f"Fehler beim Prüfen von OOMKilled für Run {run_id}: {e}")
        
        # Exit-Code 137 (SIGKILL) deutet oft auf OOM hin
        if exit_code_value == 137:
            oom_killed = True
        
        # Spezielle Exit-Code-Erkennung
        error_type = _classify_exit_code(exit_code_value, oom_killed)
        
        # Run-Objekt aktualisieren
        run = session.get(PipelineRun, run_id)
        if not run:
            logger.error(f"Run {run_id} nicht in Datenbank gefunden beim Status-Update")
            return
        
        # Status basierend auf Exit-Code setzen
        run.exit_code = exit_code_value
        run.finished_at = datetime.now(timezone.utc)
        
        if exit_code_value == 0:
            run.status = RunStatus.SUCCESS
        else:
            run.status = RunStatus.FAILED
            # Pipeline Error: Script-Fehler (nicht Infrastructure)
            if run.env_vars is None:
                run.env_vars = {}
            run.env_vars["_fastflow_error_type"] = "pipeline_error"
            if error_type:
                run.env_vars["_fastflow_error_message"] = error_type
                logger.warning(f"Run {run_id} fehlgeschlagen: {error_type} (Exit-Code: {exit_code_value}, OOMKilled: {oom_killed})")
        
        # Metrics-Datei-Pfad speichern
        if metrics_file_path.exists():
            run.metrics_file = str(metrics_file_path)
        
        session.add(run)
        session.commit()

        # Dauer berechnen für Metriken
        duration_seconds = (run.finished_at - run.started_at).total_seconds() if run.finished_at and run.started_at else 0.0

        if exit_code_value == 0:
            # Prometheus-Metriken: Run erfolgreich beendet
            try:
                track_run_finished(pipeline.name, "completed", duration_seconds)
            except Exception as e:
                logger.debug(f"Prometheus track_run_finished fehlgeschlagen: {e}")
        else:
            # Prometheus-Metriken: Run fehlgeschlagen
            try:
                track_run_finished(pipeline.name, "failed", duration_seconds)
            except Exception as e:
                logger.debug(f"Prometheus track_run_finished fehlgeschlagen: {e}")
        
        # Pipeline-Statistiken aktualisieren (atomar)
        await _update_pipeline_stats(
            pipeline.name, exit_code_value == 0, session, triggered_by=run.triggered_by,
            run_date=run.started_at.date() if run.started_at else None,
        )

        # Downstream-Trigger bei Erfolg (Pipeline-Chaining)
        if exit_code_value == 0:
            await _trigger_downstream_pipelines(pipeline.name, success=True, session=session, route=_route)
        
        # Retry-Logik: Prüfe ob Retry nötig ist (nur für Script-Pipelines; Notebooks haben Zellen-Retry im selben Run)
        if exit_code_value != 0:
            run = session.get(PipelineRun, run_id)
            if pipeline.get_entry_type() == "notebook":
                # Notebook: Kein Pipeline-Retry (neuer Run). Retries passieren nur auf Zellen-Ebene im selben Run.
                pass
            else:
                # Script-Pipeline: ggf. neuen Run als Retry starten
                retry_attempts = effective_retry_attempts
                if retry_attempts is None:
                    retry_attempts = config.RETRY_ATTEMPTS

                if run and retry_attempts > 0:
                    # Prüfe ob wir bereits retries gemacht haben (über retry_count in env_vars)
                    current_retry_count = run.env_vars.get("_fastflow_retry_count", "0")
                    try:
                        current_retry_count = int(current_retry_count)
                    except (ValueError, TypeError):
                        current_retry_count = 0
                    
                    if current_retry_count < retry_attempts:
                        # Retry nötig
                        retry_strategy = effective_retry_strategy
                        
                        # Warte basierend auf Retry-Strategie
                        await wait_for_retry(current_retry_count + 1, retry_strategy)
                        
                        # Starte neuen Run mit erhöhtem retry_count (run_config_id beibehalten)
                        new_env_vars = env_vars.copy()
                        new_env_vars["_fastflow_retry_count"] = str(current_retry_count + 1)
                        new_env_vars["_fastflow_previous_run_id"] = str(run_id)
                        
                        logger.info(f"Starte Retry-Versuch {current_retry_count + 1}/{retry_attempts} für Pipeline {pipeline.name} (vorheriger Run: {run_id})")
                        
                        # Neuen Run starten
                        from app.executor.core import run_pipeline
                        await run_pipeline(
                            pipeline.name,
                            env_vars=new_env_vars,
                            parameters=None,  # Parameter werden nicht retry'd
                            session=session,
                            triggered_by=f"{run.triggered_by}_retry",
                            run_config_id=run.run_config_id,
                            inherited_secret_keys=secret_env_keys(run),
                        )
                        return  # Originaler Run bleibt als FAILED, neuer Run wird gestartet
            
            # Downstream-Trigger bei finalem Fehler (kein Retry) – Pipeline-Chaining
            await _trigger_downstream_pipelines(pipeline.name, success=False, session=session)

            # Benachrichtigungen senden (nur bei finalen Fehlern)
            if run:
                from app.services.notifications import send_notifications
                await send_notifications(run, RunStatus.FAILED)
                # Dauerläufer: restart_on_crash – nach Cooldown neu starten
                if pipeline and getattr(pipeline.metadata, "restart_on_crash", False):
                    cooldown = getattr(pipeline.metadata, "restart_cooldown", 60) or 60
                    from app.services.daemon_watcher import schedule_restart_on_crash
                    asyncio.create_task(schedule_restart_on_crash(run.pipeline_name, cooldown))
        
    except (docker.errors.APIError, docker.errors.DockerException, ConnectionError, OSError) as e:
        # Infrastructure Error: Docker-Proxy-Verbindungsfehler oder Docker-API-Fehler
        logger.error(f"Infrastructure-Fehler bei Container-Ausführung für Run {run_id}: {e}", exc_info=True)
        
        # Status auf FAILED setzen
        run = session.get(PipelineRun, run_id)
        if run:
            run.status = RunStatus.FAILED
            run.finished_at = datetime.now(timezone.utc)
            run.exit_code = -1
            mark_infrastructure_error(run, e)
            session.add(run)
            session.commit()
            
            # Prometheus-Metriken: Run fehlgeschlagen (Docker-Fehler)
            duration_seconds = (run.finished_at - run.started_at).total_seconds() if run.finished_at and run.started_at else 0.0
            try:
                track_run_finished(pipeline.name, "failed", duration_seconds)
            except Exception as prom_err:
                logger.debug(f"Prometheus track_run_finished fehlgeschlagen: {prom_err}")
            # Benachrichtigungen und Dauerläufer-Restart
            if run:
                from app.services.notifications import send_notifications
                await send_notifications(run, RunStatus.FAILED)
                if pipeline and getattr(pipeline.metadata, "restart_on_crash", False):
                    cooldown = getattr(pipeline.metadata, "restart_cooldown", 60) or 60
                    from app.services.daemon_watcher import schedule_restart_on_crash
                    asyncio.create_task(schedule_restart_on_crash(run.pipeline_name, cooldown))
    except Exception as e:
        # Andere Exceptions (könnten auch Infrastructure-Fehler sein)
        logger.error(f"Unerwarteter Fehler bei Container-Ausführung für Run {run_id}: {e}", exc_info=True)
        
        # Status auf FAILED setzen
        run = session.get(PipelineRun, run_id)
        if run:
            run.status = RunStatus.FAILED
            run.finished_at = datetime.now(timezone.utc)
            run.exit_code = -1
            # Prüfe ob es ein Connection-Error ist (Infrastructure)
            if "connection" in str(e).lower() or "proxy" in str(e).lower() or "unreachable" in str(e).lower():
                mark_infrastructure_error(run, e)
            session.add(run)
            session.commit()
            
            # Prometheus-Metriken: Run fehlgeschlagen (Exception)
            duration_seconds = (run.finished_at - run.started_at).total_seconds() if run.finished_at and run.started_at else 0.0
            try:
                track_run_finished(run.pipeline_name, "failed", duration_seconds)
            except Exception as prom_err:
                logger.debug(f"Prometheus track_run_finished fehlgeschlagen: {prom_err}")
            
            # Pipeline-Statistiken aktualisieren (Fehler)
            await _update_pipeline_stats(
                run.pipeline_name, False, session, triggered_by=run.triggered_by,
                run_date=run.started_at.date() if run.started_at else None,
            )

            # Retry-Logik auch für Exceptions (nur für Script-Pipelines; Notebooks haben Zellen-Retry im selben Run)
            if run:
                pipeline = get_pipeline(run.pipeline_name)
                if pipeline and pipeline.get_entry_type() != "notebook":
                    sched = None
                    if getattr(run, "run_config_id", None) and getattr(pipeline.metadata, "schedules", None):
                        for s in pipeline.metadata.schedules:
                            if s.get("id") == run.run_config_id:
                                sched = s
                                break
                    retry_attempts = sched.get("retry_attempts") if sched else None
                    if retry_attempts is None:
                        retry_attempts = pipeline.get_retry_attempts()
                    if retry_attempts is None:
                        retry_attempts = config.RETRY_ATTEMPTS
                    retry_strategy = sched.get("retry_strategy") if sched else None
                    if retry_strategy is None:
                        retry_strategy = getattr(pipeline.metadata, "retry_strategy", None)
                    
                    current_retry_count = run.env_vars.get("_fastflow_retry_count", "0")
                    try:
                        current_retry_count = int(current_retry_count)
                    except (ValueError, TypeError):
                        current_retry_count = 0
                    
                    if retry_attempts > 0 and current_retry_count < retry_attempts:
                        await wait_for_retry(current_retry_count + 1, retry_strategy)
                        
                        new_env_vars = run.env_vars.copy()
                        new_env_vars["_fastflow_retry_count"] = str(current_retry_count + 1)
                        new_env_vars["_fastflow_previous_run_id"] = str(run.id)
                        
                        logger.info(f"Starte Retry-Versuch {current_retry_count + 1}/{retry_attempts} für Pipeline {run.pipeline_name} nach Exception")
                        
                        from app.executor.core import run_pipeline
                        await run_pipeline(
                            run.pipeline_name,
                            env_vars=new_env_vars,
                            parameters=None,
                            session=session,
                            triggered_by=f"{run.triggered_by}_retry",
                            run_config_id=run.run_config_id,
                            inherited_secret_keys=secret_env_keys(run),
                        )
                        return
            
            # Benachrichtigungen senden (nur bei finalen Fehlern)
            if run:
                from app.services.notifications import send_notifications
                await send_notifications(run, RunStatus.FAILED)
                # Dauerläufer: restart_on_crash – nach Cooldown neu starten
                pipeline = get_pipeline(run.pipeline_name)
                if pipeline and getattr(pipeline.metadata, "restart_on_crash", False):
                    cooldown = getattr(pipeline.metadata, "restart_cooldown", 60) or 60
                    from app.services.daemon_watcher import schedule_restart_on_crash
                    asyncio.create_task(schedule_restart_on_crash(run.pipeline_name, cooldown))
        
    finally:
        # Container-Cleanup
        if container:
            try:
                await _remove_container(container, run_id)
            except Exception as e:
                container_id = getattr(container, "id", "unbekannt")
                logger.error(
                    "Container-Cleanup für Run %s endgültig fehlgeschlagen "
                    "(Container-ID: %.12s): %s. Container manuell entfernen: docker rm -f %s. "
                    "Bis dahin bleibt der Stats-Stream dieses Runs offen und belegt "
                    "dauerhaft einen Worker im Stream-Pool.",
                    run_id, container_id, e, container_id,
                )

        # Route-File aufräumen (falls noch nicht geschehen)
        try:
            if route_file_path is not None and route_file_path.exists():
                route_file_path.unlink(missing_ok=True)
        except Exception:
            pass
        
        # Container aus Tracking entfernen
        async with _concurrency_lock:
            _running_containers.pop(run_id, None)
        
        # Queues aufräumen
        _log_queues.pop(run_id, None)
        _metrics_queues.pop(run_id, None)
        
        # Session und Generator schließen
        try:
            session.close()
        except Exception:
            pass
        try:
            session_gen.close()
        except Exception:
            pass


def _build_container_command(pipeline: DiscoveredPipeline) -> List[str]:
    """
    Baut den Container-Befehl für Pipeline-Ausführung.
    
    WICHTIG: Fügt Python-Flags hinzu für unbuffered output (-u),
    damit Logs sofort ausgegeben werden und nicht gepuffert werden.
    
    Das Pipeline-Verzeichnis wird nach /app gemountet, daher sind die Pfade
    relativ zu /app (z.B. /app/main.py, /app/requirements.txt, /app/main.ipynb).
    
    Args:
        pipeline: DiscoveredPipeline-Objekt
    
    Returns:
        Liste mit Container-Befehl (uv run --python {version} ...)
    """
    py = pipeline.get_python_version()
    is_notebook = pipeline.get_entry_type() == "notebook"
    nb_runner_cmd = ["python", "-u", "/runner/nb_runner.py", "/app/main.ipynb"]

    if pipeline.has_requirements:
        requirements_path = "/app/requirements.txt"
        lock_file_path_host = pipeline.path / "requirements.txt.lock"

        if lock_file_path_host.exists():
            lock_file_path_container = "/app/requirements.txt.lock"
            base = [
                "uv", "run", "--python", py,
                "--with-requirements", lock_file_path_container,
            ]
            if is_notebook:
                return base + nb_runner_cmd
            return base + ["python", "-u", "-c", _SETUP_READY_WRAPPER]
        else:
            base = [
                "uv", "run", "--python", py,
                "--with-requirements", requirements_path,
            ]
            if is_notebook:
                return base + nb_runner_cmd
            return base + ["python", "-u", "-c", _SETUP_READY_WRAPPER]
    if is_notebook:
        return ["uv", "run", "--python", py] + nb_runner_cmd
    return ["uv", "run", "--python", py, "python", "-u", "-c", _SETUP_READY_WRAPPER]


async def _stop_stream_task(
    task: Optional[asyncio.Task],
    run_id: UUID,
    description: str,
    timeout: float,
) -> None:
    """
    Bricht einen Stream-Task ab und wartet begrenzt auf sein Ende.

    Das Warten ist der Punkt: der ``finally``-Block des Tasks schliesst den
    Docker-Stream und gibt damit seinen Worker im Stream-Pool frei. Ohne Warten
    läuft der Aufrufer weiter zum Entfernen des Containers, das die Streams hart
    beendet — die letzten Zeilen fehlen dann in der Logdatei.

    Args:
        task: abzubrechender Task (None wird ignoriert)
        run_id: Run-ID (für Logging)
        description: Bezeichnung des Tasks für Logmeldungen
        timeout: maximale Wartezeit in Sekunden
    """
    if task is None:
        return
    task.cancel()
    # ``asyncio.wait`` statt ``wait_for``: dessen ``CancelledError`` bei Ablauf
    # liesse sich nicht von einem Abbruch des Aufrufers unterscheiden. Wer es
    # abfängt, verschluckt den Abbruch des Run-Tasks — der liefe dann beim
    # App-Shutdown weiter und schriebe Status, Downstream-Trigger und Retries
    # fort. ``asyncio.wait`` bricht bei Ablauf nichts ab und wirft nichts; ein
    # Abbruch von aussen schlägt durch.
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        # Der Task ignoriert seine Cancellation: sein Docker-Stream bleibt offen
        # und belegt weiter einen Worker im Stream-Pool.
        logger.warning(
            "%s für Run %s hat den Abbruch nach %.1fs nicht beantwortet – "
            "der Stream-Pool-Worker bleibt belegt",
            description, run_id, timeout,
        )
        return
    if task.cancelled():
        return
    # Exception abholen, sonst meldet asyncio "exception was never retrieved".
    exc = task.exception()
    if exc is not None:
        logger.debug("%s für Run %s endete mit Fehler: %s", description, run_id, exc)


def _render_recovered_lines(raw_logs: bytes, cursor: "_LogCursor") -> List[str]:
    """
    Bereitet nachgelesene Docker-Zeilen (``timestamps=True``) wie ``_stream_logs`` auf.

    Zeilen, die der Cursor schon gesehen hat, fallen weg; der Rest bekommt
    dasselbe Format wie im Stream (Zeitstempel-Präfix, ohne
    ``SETUP_READY_MARKER``, Zellen-Protokoll als lesbare Zeile).
    """
    cursor.rewind()
    rendered: List[str] = []
    for raw_part in raw_logs.split(b"\n"):
        decoded = raw_part.decode("utf-8", errors="replace").rstrip("\r\n")
        if not decoded:
            continue
        ts_token, ts_sec, payload = _split_docker_timestamp(decoded)
        if not cursor.admit(ts_token, ts_sec, payload):
            continue
        text = _readable_log_text(_unwrap_docker_json(payload))
        if text is not None:
            rendered.append(_with_log_timestamp(text))
    return rendered


async def _recover_remaining_logs(
    container: docker.models.containers.Container,
    log_file_path: Path,
    run_id: UUID,
    cursor: Optional["_LogCursor"] = None,
) -> None:
    """
    Holt Logzeilen nach, die der Stream nicht mehr geliefert hat.

    Der Log-Stream endet mit dem Container, wird aber nach dem Container-Ende
    abgebrochen, falls er bis dahin nicht fertig ist — dann können die letzten
    Zeilen fehlen. ``container.logs()`` liest sie aus dem Docker-Log-Puffer
    nach, aber nur, solange der Container noch existiert.

    Nachgelesen wird ab dem Cursor des Streams (``since=<letzte Sekunde>``),
    und was der Stream schon geschrieben hat, wird übersprungen. Hat der
    Stream sein Ende regulär erreicht oder wurde er wegen ``LOG_MAX_SIZE_MB``
    gekappt, gibt es nichts nachzuholen.

    Args:
        container: Docker-Container-Objekt (noch nicht entfernt)
        log_file_path: Pfad zur Logdatei des Runs
        run_id: Run-ID (für Logging)
        cursor: Cursor des Log-Streams; ohne ihn wird alles Nachgelesene angehängt
    """
    cursor = cursor if cursor is not None else _LogCursor()
    if cursor.complete or cursor.capped:
        return
    try:
        import aiofiles

        log_kwargs: Dict[str, Any] = {"stdout": True, "stderr": True, "timestamps": True}
        if cursor.last_ts_sec is not None:
            log_kwargs["since"] = cursor.last_ts_sec
        else:
            log_kwargs["tail"] = 1000
        remaining_logs_bytes = await control_pool.run(
            lambda: container.logs(**log_kwargs)
        )
        if not remaining_logs_bytes:
            return

        new_lines = _render_recovered_lines(remaining_logs_bytes, cursor)
        if not new_lines:
            return
        async with aiofiles.open(log_file_path, "a", encoding="utf-8") as f:
            await f.write("".join(line + "\n" for line in new_lines))
            await f.flush()
        logger.debug(
            "%d Logzeilen für Run %s nach Stream-Ende nachgelesen", len(new_lines), run_id
        )
    except Exception as e:
        logger.debug(f"Fehler beim Lesen verbleibender Logs für Run {run_id}: {e}")


async def _finalize_run_streams(
    log_task: Optional[asyncio.Task],
    metrics_task: Optional[asyncio.Task],
    container: Optional[docker.models.containers.Container],
    log_file_path: Path,
    run_id: UUID,
    log_cursor: Optional["_LogCursor"] = None,
) -> None:
    """
    Beendet Log- und Metrics-Streaming eines Runs und rettet die letzten Zeilen.

    Die Reihenfolge ist der Grund, warum beide Pfade — normaler Run und
    Re-Attach nach Crash-Recovery — dieselbe Funktion benutzen:

    1. kurz warten, damit der Stream die letzten Zeilen noch schreibt,
    2. Log-Task abbrechen und begrenzt auf sein Ende warten,
    3. fehlende Zeilen ab dem Stream-Cursor nachlesen, solange der Container
       existiert (entfällt, wenn der Stream sein Ende regulär erreicht hat),
    4. Metrics-Task abbrechen.

    Erst danach darf der Container entfernt werden.

    Args:
        log_task: Task des Log-Streamings (None wird ignoriert)
        metrics_task: Task des Metrics-Monitorings (None wird ignoriert)
        container: Docker-Container-Objekt; None überspringt das Nachlesen
        log_file_path: Pfad zur Logdatei des Runs
        run_id: Run-ID (für Logging)
        log_cursor: Cursor, den ``_stream_logs`` fortschreibt; dedupliziert das Nachlesen
    """
    await asyncio.sleep(STREAM_FLUSH_GRACE_SECONDS)
    await _stop_stream_task(
        log_task, run_id, "Log-Streaming", LOG_TASK_SHUTDOWN_TIMEOUT_SECONDS
    )
    if container is not None:
        await _recover_remaining_logs(container, log_file_path, run_id, log_cursor)
    await _stop_stream_task(
        metrics_task, run_id, "Metrics-Monitoring", METRICS_TASK_SHUTDOWN_TIMEOUT_SECONDS
    )


async def _remove_container(
    container: docker.models.containers.Container,
    run_id: UUID,
) -> None:
    """
    Entfernt den Container – und gibt damit die Streams des Runs frei.

    Mit Retry, weil das Entfernen das einzige Mittel ist, den Stats-Stream zu
    beenden: ``container.stats(stream=True)`` liefert einen einfachen Generator,
    keinen ``CancellableStream``. Dessen ``close()`` kann einen Worker, der
    gerade in ``next()`` blockiert, nicht aufwecken (``ValueError: generator
    already executing``, wird verschluckt) — der Stream endet erst, wenn Docker
    ihn beendet. Schlägt das Entfernen endgültig fehl, ist dieser Worker
    dauerhaft verloren.

    Args:
        container: Docker-Container-Objekt
        run_id: Run-ID (für Logging)

    Raises:
        Exception: die Exception des letzten Versuchs
    """
    for attempt in range(1, CONTAINER_REMOVE_ATTEMPTS + 1):
        try:
            await control_pool.run(lambda: container.remove(force=True))
            return
        except NotFound:
            return  # Bereits entfernt – Ziel erreicht
        except Exception as e:
            if attempt == CONTAINER_REMOVE_ATTEMPTS:
                raise
            logger.warning(
                "Container-Cleanup für Run %s fehlgeschlagen (Versuch %d/%d): %s – neuer Versuch",
                run_id, attempt, CONTAINER_REMOVE_ATTEMPTS, e,
            )
            await asyncio.sleep(CONTAINER_REMOVE_RETRY_DELAY_SECONDS * attempt)


def _extract_exit_code_if_finished(
    container: docker.models.containers.Container,
) -> Optional[Dict[str, Any]]:
    status = getattr(container, "status", None)
    if status in ("exited", "dead"):
        attrs = getattr(container, "attrs", None)
        state = attrs.get("State", {}) if isinstance(attrs, dict) else {}
        return {"StatusCode": state.get("ExitCode", -1)}
    return None


async def _reload_if_exited(
    container: docker.models.containers.Container,
) -> Optional[Dict[str, Any]]:
    await control_pool.run(container.reload)
    return _extract_exit_code_if_finished(container)


def _is_expected_wait_slice_timeout(
    exc: BaseException,
    elapsed: float,
    slice_timeout: float,
) -> bool:
    if isinstance(exc, requests.exceptions.Timeout):
        return elapsed >= slice_timeout * 0.8
    if isinstance(exc, requests.exceptions.ConnectionError):
        msg = str(exc).lower()
        if "read timed out" in msg or "readtimeouterror" in msg:
            return elapsed >= slice_timeout * 0.8
    return False


def _silence_if_pending(fut: Optional[asyncio.Future]) -> None:
    if fut is None or fut.done():
        return

    def _consume(done_fut: asyncio.Future) -> None:
        if not done_fut.cancelled():
            done_fut.exception()

    fut.add_done_callback(_consume)


async def _start_wait_slice(
    container: docker.models.containers.Container,
    run_id: UUID,
) -> Tuple[asyncio.Future, float, float, bool]:
    slice_timeout = CONTAINER_WAIT_SLICE_SECONDS
    slice_started = time.monotonic()
    wait_fut = asyncio.ensure_future(
        stream_pool.run(lambda s=slice_timeout: container.wait(timeout=s))
    )
    wait_budget = slice_timeout + CONTAINER_WAIT_BUFFER_SECONDS
    try:
        done, _ = await asyncio.wait({wait_fut}, timeout=wait_budget)
    except BaseException:
        _silence_if_pending(wait_fut)
        raise
    if wait_fut not in done:
        logger.warning(
            "Run %s: container.wait() hat den Buffer-Timeout überschritten – "
            "wechsle auf reload-Polling, bis der laufende Worker zurückkehrt",
            run_id,
        )
        return wait_fut, slice_started, slice_timeout, False
    return wait_fut, slice_started, slice_timeout, True


async def _poll_stalled_wait_until_done(
    stalled_fut: asyncio.Future,
    container: docker.models.containers.Container,
) -> Optional[Dict[str, Any]]:
    while True:
        done, _ = await asyncio.wait({stalled_fut}, timeout=PROXY_STREAM_POLL_INTERVAL_SECONDS)
        if stalled_fut in done:
            return None
        exited = await _reload_if_exited(container)
        if exited is not None:
            return exited


async def _handle_wait_transient_error(
    wait_exc: BaseException,
    run_id: UUID,
    elapsed: float,
    slice_timeout: float,
    rapid_failures: int,
    container: docker.models.containers.Container,
) -> Tuple[Optional[Dict[str, Any]], int]:
    if _is_expected_wait_slice_timeout(wait_exc, elapsed, slice_timeout) or (
        elapsed >= PROXY_STREAM_STABLE_SECONDS
    ):
        rapid_failures = 0
    else:
        rapid_failures += 1
        logger.warning(
            "Run %s: container.wait() früh abgebrochen (%s, nach %.1fs, Versuch %d/%d)",
            run_id,
            wait_exc,
            elapsed,
            rapid_failures,
            PROXY_STREAM_MAX_RAPID_FAILURES,
        )
        if rapid_failures >= PROXY_STREAM_MAX_RAPID_FAILURES:
            raise wait_exc

    exited = await _reload_if_exited(container)
    if exited is not None:
        return exited, rapid_failures

    if rapid_failures > 0:
        backoff = PROXY_STREAM_BACKOFF_BASE_SECONDS * (2 ** (rapid_failures - 1))
        await asyncio.sleep(backoff)
    return None, rapid_failures


async def _wait_for_container(
    container: docker.models.containers.Container,
    run_id: UUID,
) -> Dict[str, Any]:
    """
    Wartet in begrenzten Slices auf das Ende eines Containers.

    ``tecnativa/docker-socket-proxy`` schließt ruhende HTTP-Verbindungen nach
    10 Minuten (HAProxy ``timeout client/server 10m``) mit
    ``ChunkedEncodingError("Response ended prematurely")``. Durch Slices unter
    10 Minuten und Status-Check via ``container.reload()`` überleben langlaufende
    Pipelines den Proxy-Timeout. Ein Gesamt-Timeout wird vom Aufrufer über
    ``async with asyncio.timeout(...)`` erzwungen.
    """
    rapid_failures = 0
    active_wait_fut: Optional[asyncio.Future] = None

    try:
        while True:
            wait_fut, slice_started, slice_timeout, finished = await _start_wait_slice(
                container, run_id
            )
            active_wait_fut = wait_fut
            if not finished:
                exited = await _poll_stalled_wait_until_done(wait_fut, container)
                if exited is not None:
                    return exited
            active_wait_fut = None

            try:
                return wait_fut.result()
            except _WAIT_TRANSIENT_ERRORS as wait_exc:
                elapsed = time.monotonic() - slice_started
                exited, rapid_failures = await _handle_wait_transient_error(
                    wait_exc, run_id, elapsed, slice_timeout, rapid_failures, container
                )
                if exited is not None:
                    return exited
    finally:
        _silence_if_pending(active_wait_fut)


async def _get_uv_version(container: docker.models.containers.Container) -> Optional[str]:
    """
    Ermittelt die UV-Version aus dem Container.
    
    Args:
        container: Docker-Container-Objekt
    
    Returns:
        UV-Version-String oder None
    """
    try:
        result = await control_pool.run(lambda: container.exec_run("uv --version"))
        if result.exit_code == 0:
            # Output ist Bytes, dekodieren
            output = result.output.decode("utf-8").strip()
            return output
    except Exception as e:
        logger.warning(f"Fehler beim Ermitteln der UV-Version: {e}")
    
    return None


def _cell_line_to_readable_log(line: str) -> Optional[str]:
    """
    Wandelt eine FASTFLOW_CELL_*-Zeile in eine lesbare Log-Zeile um.
    Returns None für OUTPUT (keine Doppelausgabe) oder wenn nicht erkennbar.
    """
    if line.startswith(PREFIX_CELL_START):
        try:
            cell_index = int(line[len(PREFIX_CELL_START) :].strip())
            return f"[Notebook] Zelle {cell_index}: Start"
        except ValueError:
            return None
    if line.startswith(PREFIX_CELL_END):
        rest = line[len(PREFIX_CELL_END) :].strip()
        parts = rest.split("\t", 2)
        if len(parts) < 2:
            return None
        try:
            cell_index = int(parts[0])
            status = parts[1].upper()
            msg = parts[2].strip() if len(parts) > 2 else ""
            if status == "SUCCESS":
                return f"[Notebook] Zelle {cell_index}: Erfolg"
            if status == "FAILED":
                return f"[Notebook] Zelle {cell_index}: Fehlgeschlagen" + (f" ({msg[:200]})" if msg else "")
            if status == "RETRYING":
                attempt_part = msg.split("\t", 1)
                attempt_num = attempt_part[0] if attempt_part else "?"
                err = attempt_part[1].strip() if len(attempt_part) > 1 and attempt_part[1] else ""
                if err:
                    return f"[Notebook] Zelle {cell_index}: Retry-Versuch {attempt_num} ({err[:150]})"
                return f"[Notebook] Zelle {cell_index}: Retry-Versuch {attempt_num}"
            return f"[Notebook] Zelle {cell_index}: {status}"
        except (ValueError, IndexError):
            return None
    return None


def _split_docker_timestamp(raw_line: str) -> Tuple[Optional[str], Optional[int], str]:
    """Trennt Dockers RFC3339Nano-Zeitstempel (timestamps=True) vom Log-Inhalt."""
    ts_token, sep, rest = raw_line.partition(" ")
    match = _DOCKER_TS_RE.match(ts_token)
    if not match:
        return None, None, raw_line
    ts_sec = int(datetime.fromisoformat(f"{match.group(1)}{match.group(2)}").timestamp())
    return ts_token, ts_sec, rest if sep else ""


@dataclass
class _LogCursor:
    """
    Lesestand eines Log-Streams anhand von Dockers Zeitstempeln.

    ``since`` hat bei Docker nur Sekundenauflösung: wer ab ``last_ts_sec`` neu
    liest, bekommt die Zeilen dieser Sekunde noch einmal. ``seen_at_last_sec``
    zählt, wie oft jede (Zeitstempel, Inhalt)-Kombination dort schon kam, damit
    genau diese Vorkommen übersprungen werden — auch identische Zeilen.

    Geteilt zwischen ``_stream_logs`` (Reconnect, Drain) und
    ``_recover_remaining_logs`` (Nachlesen nach Abbruch des Streams).
    """

    last_ts_sec: Optional[int] = None
    seen_at_last_sec: Counter = field(default_factory=Counter)
    pending_skip: Counter = field(default_factory=Counter)
    # Stream hat sein Ende regulär erreicht (EOF bzw. abschließender Drain)
    complete: bool = False
    # Stream wurde wegen LOG_MAX_SIZE_MB absichtlich gekappt
    capped: bool = False

    def admit(self, ts_token: Optional[str], ts_sec: Optional[int], payload: str) -> bool:
        """True, wenn die Zeile neu ist; schreibt den Lesestand fort."""
        if ts_sec is None or ts_token is None:
            return True
        if self.last_ts_sec is not None and ts_sec < self.last_ts_sec:
            return False
        key = (ts_token, payload)
        if ts_sec == self.last_ts_sec:
            if self.pending_skip[key] > 0:
                self.pending_skip[key] -= 1
                return False
            self.seen_at_last_sec[key] += 1
        else:
            self.last_ts_sec = ts_sec
            self.seen_at_last_sec = Counter({key: 1})
            self.pending_skip.clear()
        return True

    def rewind(self) -> Optional[int]:
        """Vor erneutem Lesen ab ``last_ts_sec``: schon Gesehenes überspringen."""
        self.pending_skip = Counter(self.seen_at_last_sec)
        return self.last_ts_sec


def _unwrap_docker_json(payload: str) -> str:
    """Packt Dockers JSON-Log-Format (``{"log": "...", ...}``) aus, falls verwendet."""
    log_line = payload.rstrip()
    if log_line.startswith("{"):
        try:
            return json.loads(log_line).get("log", log_line).rstrip()
        except (json.JSONDecodeError, AttributeError):
            pass
    return log_line


def _is_cell_protocol(log_line: str) -> bool:
    return (
        log_line.startswith(PREFIX_CELL_START)
        or log_line.startswith(PREFIX_CELL_END)
        or log_line.startswith(PREFIX_CELL_OUTPUT)
    )


def _readable_log_text(log_line: str) -> Optional[str]:
    """Text für Logdatei/SSE, oder None, wenn die Zeile dort nicht erscheint."""
    if not log_line or log_line.strip() == SETUP_READY_MARKER:
        return None
    if _is_cell_protocol(log_line):
        return _cell_line_to_readable_log(log_line)
    return log_line


def _with_log_timestamp(text: str) -> str:
    """Präfix der Logdatei: ``[YYYY-MM-DD HH:MM:SS.mmm]`` in UTC."""
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    return f"[{timestamp}] {text}"


async def _stream_logs(
    container: docker.models.containers.Container,
    log_file_path: Path,
    log_queue: asyncio.Queue,
    run_id: UUID,
    first_log_event: Optional[asyncio.Event] = None,
    cursor: Optional[_LogCursor] = None,
) -> None:
    """
    Streamt Logs aus Container und schreibt sie in Datei und Queue.

    Verbindet sich nach Proxy-Idle-Disconnects (z. B. HAProxy 10m-Timeout bei
    stillen Containern) automatisch mit ``since=<last_ts_sec>`` und
    vorkommensgenauer Deduplizierung neu, solange der Container noch läuft.
    
    Args:
        container: Docker-Container-Objekt
        log_file_path: Pfad zur Log-Datei
        log_queue: Queue für SSE-Streaming
        run_id: Run-ID
        first_log_event: Optional; wird gesetzt wenn SETUP_READY_MARKER erscheint (für setup_duration)
        cursor: Optional; Lesestand, den ``_recover_remaining_logs`` nach einem
            Abbruch zum duplikatfreien Nachlesen braucht
    """
    import aiofiles

    if cursor is None:
        cursor = _LogCursor()

    # Zellen-Logs gebündelt schreiben statt pro Zeile (siehe app.executor.cell_logs).
    cell_buffer = CellLogBuffer(run_id)
    cell_buffer.start()
    log_stream = None

    def _close_stream(stream_obj: Any) -> None:
        if stream_obj is None:
            return
        try:
            if hasattr(stream_obj, "close"):
                stream_obj.close()
        except Exception:
            pass

    try:
        logger.info(f"Starte Log-Streaming für Run {run_id}, Container: {container.id}")

        # Datei-Handle öffnen (asynchron, append-Modus falls Datei bereits existiert)
        # Verwende "a" (append) statt "w" (write), damit vorhandene Inhalte nicht überschrieben werden
        async with aiofiles.open(log_file_path, "a", encoding="utf-8") as log_file:
            line_count = 0
            last_size_check = time.time()
            last_flush = time.monotonic()
            first_log_received = False
            should_break = False

            # Reconnect setzt verlust- und duplikatfrei am Cursor wieder auf
            reconnect_since: Optional[int] = None
            rapid_failures = 0

            async def _process_line(raw_bytes: bytes) -> None:
                nonlocal line_count, last_size_check, last_flush
                nonlocal first_log_received, should_break

                try:
                    decoded = raw_bytes.decode("utf-8").rstrip("\r\n")
                except UnicodeDecodeError:
                    decoded = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")

                ts_token, ts_sec, payload = _split_docker_timestamp(decoded)
                if not cursor.admit(ts_token, ts_sec, payload):
                    return

                log_line = _unwrap_docker_json(payload)
                if not log_line:
                    return

                # SETUP_READY_MARKER: nur für setup_duration, nicht in Log/SSE
                if log_line.strip() == SETUP_READY_MARKER:
                    if first_log_event is not None:
                        first_log_event.set()
                    return

                if _is_cell_protocol(log_line):
                    await cell_buffer.handle_line(log_line)
                line_to_write = _readable_log_text(log_line)
                if line_to_write is None:
                    return

                if not first_log_received:
                    logger.info(f"Erste Log-Zeile für Run {run_id} empfangen: {line_to_write[:100]}")
                    first_log_received = True

                log_line_with_timestamp = _with_log_timestamp(line_to_write)

                # In Datei schreiben (asynchron). Geflusht wird zeitgetaktet,
                # nicht pro Zeile — siehe LOG_FILE_FLUSH_INTERVAL_SECONDS.
                await log_file.write(log_line_with_timestamp + "\n")
                jetzt = time.monotonic()
                if jetzt - last_flush >= LOG_FILE_FLUSH_INTERVAL_SECONDS:
                    await log_file.flush()
                    last_flush = jetzt

                # In Queue für SSE-Streaming (mit Zeitstempel)
                try:
                    log_queue.put_nowait(log_line_with_timestamp)
                except asyncio.QueueFull:
                    try:
                        log_queue.get_nowait()
                        log_queue.put_nowait(log_line_with_timestamp)
                    except asyncio.QueueEmpty:
                        pass

                line_count += 1

                # Log-Spam-Schutz: Dateigröße prüfen (alle 1000 Zeilen oder alle 10 Sekunden)
                if line_count % 1000 == 0 or (time.time() - last_size_check) > 10:
                    last_size_check = time.time()
                    if config.LOG_MAX_SIZE_MB:
                        file_size_mb = log_file_path.stat().st_size / (1024 * 1024)
                        if file_size_mb > config.LOG_MAX_SIZE_MB:
                            logger.warning(
                                f"Log-Datei für Run {run_id} überschreitet "
                                f"LOG_MAX_SIZE_MB ({config.LOG_MAX_SIZE_MB} MB): {file_size_mb:.2f} MB"
                            )
                            should_break = True
                            cursor.capped = True

            while not should_break:
                stream_started = time.monotonic()
                chunks_received = 0
                line_buffer = b""
                stream_error: Optional[Exception] = None

                try:
                    log_kwargs: Dict[str, Any] = {
                        "stream": True,
                        "follow": True,
                        "stdout": True,
                        "stderr": True,
                        "timestamps": True,
                    }
                    if reconnect_since is not None:
                        log_kwargs["since"] = reconnect_since
                    log_stream = await control_pool.run(
                        lambda kw=log_kwargs: container.logs(**kw)
                    )
                    logger.debug(f"Log-Stream für Run {run_id} erstellt")

                    async for log_chunk in _iter_log_stream(log_stream):
                        chunks_received += 1
                        if should_break:
                            break
                        line_buffer += log_chunk
                        while b"\n" in line_buffer:
                            if should_break:
                                break
                            line_part, line_buffer = line_buffer.split(b"\n", 1)
                            await _process_line(line_part)
                except NotFound:
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    stream_error = exc
                finally:
                    _close_stream(log_stream)
                    log_stream = None

                if should_break:
                    break

                if stream_error is None:
                    # Reguläres EOF (Container beendet): verbleibenden Buffer verarbeiten
                    if line_buffer:
                        await _process_line(line_buffer)
                    cursor.complete = True
                    break

                # Stream wurde durch Fehler unterbrochen (z. B. HAProxy 10m-Idle-Timeout):
                # unvollständige Zeile verwerfen, da sie ab last_ts_sec sauber neu gelesen wird.
                elapsed = time.monotonic() - stream_started
                if chunks_received > 0 or elapsed >= PROXY_STREAM_STABLE_SECONDS:
                    rapid_failures = 0
                else:
                    rapid_failures += 1

                logger.warning(
                    "Log-Stream für Run %s unterbrochen (%s, nach %.1fs, Chunks=%d) – prüfe Container-Status",
                    run_id,
                    stream_error,
                    elapsed,
                    chunks_received,
                )

                try:
                    await control_pool.run(container.reload)
                except NotFound:
                    break
                except Exception as reload_err:
                    rapid_failures += 1
                    logger.warning(
                        "Container-Reload nach Log-Stream-Abbruch fehlgeschlagen für Run %s (%d/%d): %s",
                        run_id,
                        rapid_failures,
                        PROXY_STREAM_MAX_RAPID_FAILURES,
                        reload_err,
                    )
                    if rapid_failures >= PROXY_STREAM_MAX_RAPID_FAILURES:
                        break
                    await asyncio.sleep(
                        PROXY_STREAM_BACKOFF_BASE_SECONDS * (2 ** (rapid_failures - 1))
                    )
                    reconnect_since = cursor.rewind()
                    continue

                status = getattr(container, "status", None)
                if status in ("running", "restarting", "created"):
                    if rapid_failures >= PROXY_STREAM_MAX_RAPID_FAILURES:
                        logger.warning(
                            "Log-Stream für Run %s nach %d schnellen Fehlversuchen beendet",
                            run_id,
                            rapid_failures,
                        )
                        break
                    if rapid_failures > 0:
                        await asyncio.sleep(
                            PROXY_STREAM_BACKOFF_BASE_SECONDS * (2 ** (rapid_failures - 1))
                        )
                    reconnect_since = cursor.rewind()
                    continue

                # Container hat sich zwischen Disconnect und Reload beendet:
                # Lücke ab last_ts_sec einmalig nicht-folgend nachlesen.
                try:
                    drain_kwargs: Dict[str, Any] = {
                        "stream": False,
                        "follow": False,
                        "stdout": True,
                        "stderr": True,
                        "timestamps": True,
                    }
                    if cursor.last_ts_sec is not None:
                        drain_kwargs["since"] = cursor.last_ts_sec
                    drain_bytes = await control_pool.run(
                        lambda kw=drain_kwargs: container.logs(**kw)
                    )
                    if drain_bytes:
                        cursor.rewind()
                        for raw_part in drain_bytes.split(b"\n"):
                            if should_break:
                                break
                            if raw_part:
                                await _process_line(raw_part)
                    cursor.complete = not should_break
                except Exception as drain_err:
                    logger.debug(
                        "Abschließendes Log-Nachlesen nach Stream-Abbruch fehlgeschlagen für Run %s: %s",
                        run_id,
                        drain_err,
                    )
                break

            # Der Stream ist zu Ende: das seit dem letzten Takt Geschriebene
            # sicher auf Platte bringen.
            await log_file.flush()

        # Normaler Weg (Container beendet, Stream lieferte EOF): Restpuffer der
        # Zellen-Logs schreiben, solange noch sauber awaitet werden kann.
        await cell_buffer.flush()

    except asyncio.CancelledError:
        # Task wurde abgebrochen (normal bei Container-Ende)
        logger.debug(f"Log-Streaming für Run {run_id} wurde abgebrochen (Container beendet)")
        pass
    except Exception as e:
        logger.error(f"Fehler beim Log-Streaming für Run {run_id}: {e}", exc_info=True)
    finally:
        # Hintergrund-Flush beenden und Verbliebenes wegschreiben. Synchron, weil
        # auf dem Abbruchpfad kein await mehr verlässlich durchläuft.
        try:
            cell_buffer.drain_sync()
        except Exception as e:
            logger.warning(
                "Restliche Zellen-Logs für Run %s nicht geschrieben: %s", run_id, e
            )

        _close_stream(log_stream)


async def _iter_log_stream(stream):
    """
    Iterator für Docker-Log-Stream (asynchron).
    
    Liest kontinuierlich aus dem Docker-Log-Stream und gibt Chunks zurück.
    Verwendet einen separaten Thread, um Blocking zu vermeiden. Stream-Fehler
    werden weitergereicht, damit ``_stream_logs`` sauber neu verbinden kann.
    
    Args:
        stream: Docker-Log-Stream (Generator)
    
    Yields:
        Bytes: Log-Chunk
    """
    while True:
        try:
            chunk = await stream_pool.run(lambda: next(stream, None))
            if chunk is None:
                break
            yield chunk
        except StopIteration:
            break


async def _monitor_metrics(
    container: docker.models.containers.Container,
    metrics_file_path: Path,
    metrics_queue: asyncio.Queue,
    pipeline: DiscoveredPipeline,
    run_id: UUID,
    session: Session,
    env_vars: Dict[str, str],
    cpu_soft_limit: Optional[float] = None,
    mem_soft_limit: Optional[str] = None,
) -> None:
    """
    Überwacht Container-Metrics (CPU & RAM) und speichert sie.
    
    Sammelt kontinuierlich CPU- und RAM-Usage-Daten vom Container und speichert
    sie sowohl in einer JSONL-Datei als auch in einer Queue für Live-Streaming
    via Server-Sent Events.
    
    Args:
        container: Docker-Container-Objekt
        metrics_file_path: Pfad zur Metrics-Datei (JSONL-Format)
        metrics_queue: Queue für SSE-Streaming (pro Run-ID)
        pipeline: DiscoveredPipeline-Objekt (für Soft-Limit-Überwachung)
        run_id: Run-ID (UUID)
        session: SQLModel Session (für DB-Zugriffe bei Notifications)
        env_vars: Environment-Variablen-Dictionary (für Notification-Flag)
        cpu_soft_limit: Effektives CPU-Soft-Limit (Kerne; Schedule-Override oder Pipeline-Metadaten)
        mem_soft_limit: Effektives RAM-Soft-Limit (z.B. "512m"; Schedule-Override oder Pipeline-Metadaten)

    Notes:
        - CPU-Berechnung verwendet Delta-Vergleich mit precpu_stats
        - RAM-Werte werden direkt aus memory_stats extrahiert
        - Metrics werden alle 2 Sekunden gesammelt (Rate-Limiting)
        - Soft-Limit-Überschreitungen werden einmalig per Notification gemeldet
    """
    import aiofiles
    
    try:
        logger.debug(f"Starte Stats-Stream für Container {container.id[:12]} (Run {run_id})")
        # Stats-Stream aus Container abrufen
        stats_stream = await control_pool.run(
            lambda: container.stats(stream=True, decode=True)
        )
        
        logger.info(f"Metrics-Monitoring gestartet für Run {run_id} (Datei: {metrics_file_path})")
        metrics_count = 0
        
        # Datei-Handle öffnen (asynchron)
        async with aiofiles.open(metrics_file_path, "w", encoding="utf-8") as metrics_file:
            async for stats in _iter_stats_stream(stats_stream):
                try:
                    # RAM-Usage erfassen (in MB) - immer verfügbar
                    memory_stats = stats.get("memory_stats", {})
                    ram_usage_mb = round(memory_stats.get("usage", 0) / (1024 * 1024), 2)
                    ram_limit_mb = round(memory_stats.get("limit", 0) / (1024 * 1024), 2)
                    
                    # CPU-Usage berechnen (Delta-Vergleich mit precpu_stats aus aktuellen stats)
                    # Docker liefert precpu_stats automatisch in jedem stats-Objekt
                    cpu_percent = _calculate_cpu_percent(stats, None, None)
                    # Wenn CPU-Berechnung nicht möglich (erste Iteration oder system_delta = 0), verwende 0.0
                    if cpu_percent is None:
                        cpu_percent = 0.0
                    
                    # Soft-Limit-Überwachung
                    soft_limit_exceeded = False
                    exceeded_resource = None
                    exceeded_value = None
                    exceeded_limit = None
                    
                    if cpu_soft_limit and cpu_percent:
                        cpu_soft_limit_percent = cpu_soft_limit * 100
                        if cpu_percent > cpu_soft_limit_percent:
                            soft_limit_exceeded = True
                            if not exceeded_resource:  # Nur erste Überschreitung melden
                                exceeded_resource = "CPU"
                                exceeded_value = cpu_percent
                                exceeded_limit = cpu_soft_limit_percent
                    
                    if mem_soft_limit:
                        mem_soft_limit_bytes = _convert_memory_to_bytes(mem_soft_limit)
                        mem_soft_limit_mb = mem_soft_limit_bytes / (1024 * 1024)
                        if ram_usage_mb > mem_soft_limit_mb:
                            soft_limit_exceeded = True
                            if not exceeded_resource:  # Nur erste Überschreitung melden
                                exceeded_resource = "RAM"
                                exceeded_value = ram_usage_mb
                                exceeded_limit = mem_soft_limit_mb
                    
                    # Metrics-Objekt erstellen
                    # WICHTIG: Frontend erwartet 'ram_mb', nicht 'mem_usage_mb'
                    metric = {
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "cpu_percent": cpu_percent if cpu_percent is not None else 0.0,
                        "ram_mb": ram_usage_mb,  # Frontend erwartet 'ram_mb'
                        "ram_limit_mb": ram_limit_mb,
                        "soft_limit_exceeded": soft_limit_exceeded
                    }
                    
                    # Sende Notification bei Soft-Limit-Überschreitung (nur einmal pro Run)
                    if soft_limit_exceeded and exceeded_resource:
                        # Prüfe ob bereits benachrichtigt wurde (über env_var)
                        if "_fastflow_soft_limit_notified" not in env_vars:
                            # Hole Run aus DB
                            run_for_notification = session.get(PipelineRun, run_id)
                            if run_for_notification:
                                # Markiere als benachrichtigt
                                env_vars["_fastflow_soft_limit_notified"] = "1"
                                # Sende Notification im Hintergrund
                                asyncio.create_task(
                                    _send_soft_limit_notification_async(
                                        run_for_notification, exceeded_resource, exceeded_value, exceeded_limit
                                    )
                                )
                    
                    # In Datei schreiben (JSONL-Format)
                    await metrics_file.write(json.dumps(metric) + "\n")
                    await metrics_file.flush()
                    
                    # In Queue für SSE-Streaming
                    try:
                        metrics_queue.put_nowait(metric)
                    except asyncio.QueueFull:
                        # Queue voll, alte Einträge entfernen (FIFO)
                        logger.debug(f"Metrics-Queue voll für Run {run_id}, entferne ältesten Eintrag")
                        try:
                            metrics_queue.get_nowait()
                            metrics_queue.put_nowait(metric)
                        except asyncio.QueueEmpty:
                            pass
                    
                    metrics_count += 1
                    if metrics_count % 10 == 0:  # Alle 20 Sekunden (10 * 2s)
                        logger.debug(
                            f"Metrics-Monitoring für Run {run_id}: {metrics_count} Samples gesammelt "
                            f"(CPU: {cpu_percent:.1f}%, RAM: {ram_usage_mb:.1f}MB/{ram_limit_mb:.1f}MB)"
                        )
                    
                    # Rate-Limiting: Alle 2 Sekunden messen
                    await asyncio.sleep(2)
                    
                except Exception as e:
                    logger.warning(
                        f"Fehler beim Verarbeiten von Container-Stats für Run {run_id}: {e}",
                        exc_info=True
                    )
        
    except asyncio.CancelledError:
        # Task wurde abgebrochen (normal bei Container-Ende)
        logger.debug(f"Metrics-Monitoring-Task für Run {run_id} wurde abgebrochen (Container beendet)")
        pass
    except Exception as e:
        logger.error(
            f"Fehler beim Metrics-Monitoring für Run {run_id}: {e}",
            exc_info=True
        )
    finally:
        # Stream explizit schließen
        try:
            if 'stats_stream' in locals() and hasattr(stats_stream, 'close'):
                stats_stream.close()
                logger.debug(f"Stats-Stream für Run {run_id} geschlossen")
        except Exception as e:
            logger.warning(f"Fehler beim Schließen des Stats-Streams für Run {run_id}: {e}")
        
        logger.info(f"Metrics-Monitoring beendet für Run {run_id} ({metrics_count if 'metrics_count' in locals() else 0} Samples gesammelt)")


async def _iter_stats_stream(stream):
    """
    Iterator für Docker-Stats-Stream (asynchron).
    
    Args:
        stream: Docker-Stats-Stream
    
    Yields:
        Dict: Stats-Dictionary
    """
    while True:
        try:
            stats = await stream_pool.run(lambda: next(stream, None))
            if stats is None:
                break
            yield stats
        except StopIteration:
            break
        except Exception as e:
            logger.warning(f"Fehler beim Lesen aus Stats-Stream: {e}")
            break


async def _send_soft_limit_notification_async(
    run: PipelineRun,
    resource_type: str,
    current_value: float,
    limit_value: float
) -> None:
    """
    Interne Funktion zum asynchronen Senden von Soft-Limit-Benachrichtigungen.
    
    Args:
        run: PipelineRun-Objekt
        resource_type: Art der Ressource ("CPU" oder "RAM")
        current_value: Aktueller Wert
        limit_value: Soft-Limit-Wert
    """
    try:
        from app.services.notifications import send_soft_limit_notification
        await send_soft_limit_notification(run, resource_type, current_value, limit_value)
    except Exception as e:
        logger.error(f"Fehler beim Senden der Soft-Limit-Notification für Run {run.id}: {e}")


def _classify_exit_code(exit_code: int, oom_killed: bool = False) -> Optional[str]:
    """
    Klassifiziert Exit-Code in Fehler-Typ.
    
    Args:
        exit_code: Exit-Code des Container-Prozesses
        oom_killed: True wenn Container wegen OOM gekillt wurde
    
    Returns:
        Fehler-Typ-String oder None wenn nicht klassifizierbar
    """
    # OOM Detection: Prüfe OOMKilled Flag oder Exit-Code 137
    if oom_killed or exit_code == 137:
        return "OOM (Out of Memory) - Container wurde wegen Memory-Limit gekillt"
    elif exit_code == 125:
        return "Docker-Fehler - Container-Start fehlgeschlagen (z.B. Image nicht gefunden)"
    elif exit_code == 126:
        return "Command nicht ausführbar (z.B. 'uv' nicht gefunden im Container)"
    elif exit_code == 127:
        return "Command nicht gefunden (z.B. 'uv run' Befehl fehlgeschlagen)"
    elif exit_code == -1:
        return "Timeout - Container wurde wegen Timeout beendet"
    elif exit_code != 0:
        return f"Pipeline-Fehler (Exit-Code: {exit_code})"
    
    return None


def _calculate_cpu_percent(
    stats: Dict[str, Any],
    prev_cpu_stats: Optional[Dict[str, Any]],
    prev_system_cpu: Optional[Dict[str, Any]]
) -> Optional[float]:
    """
    Berechnet CPU-Usage-Prozentsatz aus Docker-Stats.
    
    Verwendet die Delta-Berechnung zwischen aktuellen und vorherigen CPU-Stats.
    Docker liefert automatisch 'precpu_stats' in jedem Stats-Objekt, daher werden
    die prev_cpu_stats Parameter nicht verwendet (für zukünftige Erweiterungen).
    
    Formel: (cpu_delta / system_delta) * online_cpus * 100.0
    
    Args:
        stats: Aktuelle Container-Stats (enthält cpu_stats und precpu_stats)
        prev_cpu_stats: Vorherige CPU-Stats (wird nicht verwendet, da precpu_stats in stats enthalten ist)
        prev_system_cpu: Vorherige System-CPU-Stats (wird nicht verwendet)
    
    Returns:
        CPU-Usage in Prozent (0.0-100.0) oder None wenn Berechnung nicht möglich
        (z.B. bei system_delta <= 0 oder fehlenden Stats)
    
    Notes:
        - Erste Iteration kann None zurückgeben, wenn precpu_stats noch leer ist
        - system_delta muss > 0 sein, sonst wird None zurückgegeben
    """
    cpu_stats = stats.get("cpu_stats", {})
    precpu_stats = stats.get("precpu_stats", {})
    
    # CPU-Delta berechnen (exakte Formel aus Plan)
    cpu_delta = (
        cpu_stats.get("cpu_usage", {}).get("total_usage", 0) -
        precpu_stats.get("cpu_usage", {}).get("total_usage", 0)
    )
    
    # System-CPU-Delta berechnen (exakte Formel aus Plan)
    system_delta = (
        cpu_stats.get("system_cpu_usage", 0) -
        precpu_stats.get("system_cpu_usage", 0)
    )
    
    if system_delta <= 0.0:
        return None
    
    # Online-CPUs aus cpu_stats
    online_cpus = cpu_stats.get("online_cpus", 1)
    if online_cpus == 0:
        online_cpus = 1
    
    # CPU-Prozentsatz berechnen (exakte Formel aus Plan)
    cpu_pct = (cpu_delta / system_delta) * online_cpus * 100.0
    
    return round(max(0.0, min(100.0, cpu_pct)), 2)  # Clamp zwischen 0 und 100, auf 2 Dezimalstellen runden


async def _update_pipeline_stats(
    pipeline_name: str,
    success: bool,
    session: Session,
    triggered_by: Optional[str] = None,
    run_date: Optional[date] = None,
) -> None:
    """
    Aktualisiert Pipeline-Statistiken (atomar) und ggf. tägliche Zähler für den Kalender.
    
    Args:
        pipeline_name: Name der Pipeline
        success: True wenn Run erfolgreich war, sonst False
        session: SQLModel Session
        triggered_by: Trigger-Quelle ("manual", "webhook", oder "scheduler")
        run_date: Datum des Runs (für persistente Daily-Stats; Kalender bleibt nach Cleanup erhalten)
    """
    try:
        # Atomare Updates (verhindert Race-Conditions)
        pipeline = session.get(Pipeline, pipeline_name)
        if pipeline:
            # Atomare Zähler-Updates
            # Wenn triggered_by == "webhook", auch webhook_runs erhöhen
            update_values = {
                "total_runs": Pipeline.total_runs + 1,
                "successful_runs": Pipeline.successful_runs + (1 if success else 0),
                "failed_runs": Pipeline.failed_runs + (1 if not success else 0)
            }
            
            # Webhook-Statistik aktualisieren
            if triggered_by == "webhook":
                update_values["webhook_runs"] = Pipeline.webhook_runs + 1
            
            stmt = (
                update(Pipeline)
                .where(Pipeline.pipeline_name == pipeline_name)
                .values(**update_values)
            )
            session.execute(stmt)

        # Persistente Daily-Stats (Kalender bleibt nach Log/Run-Cleanup erhalten)
        # Atomares Upsert: verhindert Race-Conditions bei parallelen Runs
        if run_date is not None:
            success_inc = 1 if success else 0
            failure_inc = 0 if success else 1
            session.execute(
                text(
                    """
                    INSERT INTO pipeline_daily_stats
                        (pipeline_name, day, total_runs, successful_runs, failed_runs)
                    VALUES
                        (:name, :day, 1, :success_inc, :failure_inc)
                    ON CONFLICT (pipeline_name, day) DO UPDATE SET
                        total_runs      = pipeline_daily_stats.total_runs + 1,
                        successful_runs = pipeline_daily_stats.successful_runs + :success_inc,
                        failed_runs     = pipeline_daily_stats.failed_runs + :failure_inc
                    """
                ),
                {
                    "name": pipeline_name,
                    "day": run_date,
                    "success_inc": success_inc,
                    "failure_inc": failure_inc,
                },
            )
        session.commit()
    except Exception as e:
        logger.error(f"Fehler beim Aktualisieren der Pipeline-Statistiken für {pipeline_name}: {e}")


async def _trigger_downstream_pipelines(
    upstream_pipeline_name: str,
    success: bool,
    session: Session,
    route: Optional[str] = None,
) -> None:
    """
    Triggert Downstream-Pipelines nach Abschluss einer Upstream-Pipeline.

    Kombiniert Trigger aus pipeline.json und DB. Startet jeden Downstream-Run
    mit triggered_by="downstream".

    Args:
        upstream_pipeline_name: Name der Upstream-Pipeline
        success: True wenn Upstream erfolgreich, False bei Fehlschlag
        session: SQLModel Session
        route: Optionaler Route-String aus FASTFLOW_ROUTE_FILE (nur bei SUCCESS)
    """
    try:
        pipelines_to_trigger = get_downstream_pipelines_to_trigger(
            upstream_pipeline_name, on_success=success, session=session, route=route
        )
        for downstream_name, run_config_id in pipelines_to_trigger:
            try:
                await run_pipeline(
                    name=downstream_name,
                    env_vars=None,
                    parameters=None,
                    session=session,
                    triggered_by="downstream",
                    run_config_id=run_config_id,
                )
                logger.info(
                    "Downstream-Pipeline '%s' gestartet (Upstream '%s' %s)%s",
                    downstream_name,
                    upstream_pipeline_name,
                    "erfolgreich" if success else "fehlgeschlagen",
                    f" (run_config_id={run_config_id})" if run_config_id else "",
                )
            except Exception as e:
                logger.warning(
                    "Downstream-Trigger fehlgeschlagen: Pipeline '%s' nach '%s': %s",
                    downstream_name,
                    upstream_pipeline_name,
                    e,
                )
    except Exception as e:
        logger.warning(
            "Fehler beim Abrufen der Downstream-Triggert für '%s': %s",
            upstream_pipeline_name,
            e,
        )


async def cancel_run(run_id: UUID, session: Session) -> bool:
    """
    Bricht einen laufenden Run ab (Container/Job stoppen).
    
    Args:
        run_id: Run-ID
        session: SQLModel Session
    
    Returns:
        True wenn Run erfolgreich abgebrochen wurde, sonst False
    """
    if config.PIPELINE_EXECUTOR == "kubernetes":
        from app.executor import kubernetes_backend
        return await kubernetes_backend.cancel_run(run_id, session)
    try:
        # Container aus Tracking-Dictionary abrufen
        async with _concurrency_lock:
            container = _running_containers.get(run_id)
        
        if container is None:
            # Container nicht gefunden (bereits beendet?)
            return False
        
        # Container stoppen (Control-Pool, damit der Abbruch auch bei voll
        # belegten Stream-Workern durchkommt)
        await control_pool.run(lambda: container.stop(timeout=10))
        
        # Status auf INTERRUPTED setzen
        run = session.get(PipelineRun, run_id)
        if run:
            run.status = RunStatus.INTERRUPTED
            run.finished_at = datetime.now(timezone.utc)
            session.add(run)
            session.commit()
            
            # Benachrichtigungen senden
            from app.services.notifications import send_notifications
            await send_notifications(run, RunStatus.INTERRUPTED)
        
        return True
        
    except Exception as e:
        logger.error(f"Fehler beim Abbrechen von Run {run_id}: {e}", exc_info=True)
        return False


def get_log_queue(run_id: UUID) -> Optional[asyncio.Queue]:
    """
    Gibt die Log-Queue für einen Run zurück (für SSE-Streaming).
    
    Args:
        run_id: Run-ID
    
    Returns:
        Log-Queue oder None wenn nicht vorhanden
    """
    return _log_queues.get(run_id)


def get_metrics_queue(run_id: UUID) -> Optional[asyncio.Queue]:
    """
    Gibt die Metrics-Queue für einen Run zurück (für SSE-Streaming).
    
    Args:
        run_id: Run-ID
    
    Returns:
        Metrics-Queue oder None wenn nicht vorhanden
    """
    return _metrics_queues.get(run_id)


async def reconcile_zombie_containers(session: Session) -> None:
    """
    Reconciliert Zombie-Container/Jobs (Crash-Recovery).
    
    Beim App-Start: Scannt laufende Runs (Docker-Container oder K8s-Jobs)
    und gleicht sie mit der Datenbank ab.
    
    Args:
        session: SQLModel Session
    """
    if config.PIPELINE_EXECUTOR == "kubernetes":
        from app.executor import kubernetes_backend
        await kubernetes_backend.reconcile_zombie_jobs(session)
        return
    try:
        client = _get_docker_client()
        
        # Alle Container mit fastflow-run-id Label finden
        containers = await control_pool.run(
            lambda: client.containers.list(
                filters={"label": "fastflow-run-id"},
                all=True  # Auch beendete Container
            )
        )
        
        for container in containers:
            run_id_str = container.labels.get("fastflow-run-id")
            if not run_id_str:
                continue
            
            try:
                run_id = UUID(run_id_str)
            except ValueError:
                logger.warning(f"Ungültige Run-ID in Container-Label: {run_id_str}")
                continue
            
            # Run in Datenbank finden
            run = session.get(PipelineRun, run_id)
            
            if run is None:
                # Run existiert nicht in DB (orphaned Container)
                logger.warning(f"Orphaned Container gefunden (Run-ID nicht in DB): {run_id}")
                # Container entfernen
                try:
                    await control_pool.run(lambda c=container: c.remove(force=True))
                except Exception as e:
                    logger.warning(f"Fehler beim Entfernen von orphaned Container {run_id}: {e}")
                continue
            
            # Container-Status prüfen
            container_status = container.status
            
            if container_status == "running":
                # Container läuft noch und wird vom aktuellen Orchestrator-Prozess
                # noch nicht getrackt (auch wenn run.status in der DB bereits RUNNING ist).
                async with _concurrency_lock:
                    already_tracked = run_id in _running_containers
                    if not already_tracked:
                        _running_containers[run_id] = container

                if not already_tracked:
                    logger.info(f"Re-attaching zu laufendem Container für Run {run_id}")
                    if run.status != RunStatus.RUNNING:
                        run.status = RunStatus.RUNNING
                        session.add(run)
                        session.commit()

                    # Eigene DB-Session in _re_attach_container, da der Aufrufer
                    # (startup.zombie_reconcile) seine Session nach Return schließt.
                    reattach_task = asyncio.create_task(_re_attach_container(run_id, container))
                    _reattach_tasks.add(reattach_task)
                    reattach_task.add_done_callback(_reattach_tasks.discard)
            
            elif container_status in ["exited", "stopped"]:
                # Container beendet, aber Run ist noch RUNNING in DB
                if run.status == RunStatus.RUNNING:
                    logger.info(f"Container beendet für Run {run_id}, Status aktualisieren")
                    # Exit-Code abrufen
                    await control_pool.run(container.reload)
                    exit_code = container.attrs.get("State", {}).get("ExitCode", -1)
                    
                    # OOM Detection
                    oom_killed = container.attrs.get("State", {}).get("OOMKilled", False)
                    if exit_code == 137:
                        oom_killed = True
                    
                    # Spezielle Exit-Code-Erkennung
                    error_type = _classify_exit_code(exit_code, oom_killed)
                    
                    run.exit_code = exit_code
                    run.finished_at = datetime.now(timezone.utc)
                    
                    if exit_code == 0:
                        run.status = RunStatus.SUCCESS
                    else:
                        run.status = RunStatus.FAILED
                        # Error-Type loggen
                        if error_type:
                            logger.warning(f"Run {run_id} fehlgeschlagen: {error_type} (Exit-Code: {exit_code})")
                    
                    session.add(run)
                    session.commit()
                    
                    # Pipeline-Statistiken aktualisieren
                    await _update_pipeline_stats(
                        run.pipeline_name, exit_code == 0, session, triggered_by=run.triggered_by,
                        run_date=run.started_at.date() if run.started_at else None,
                    )

                    # Container entfernen
                    try:
                        await control_pool.run(lambda c=container: c.remove(force=True))
                    except Exception as e:
                        logger.warning(f"Fehler beim Entfernen von beendetem Container {run_id}: {e}")
        
        logger.info(f"Zombie-Reconciliation abgeschlossen: {len(containers)} Container geprüft")
        
    except Exception as e:
        logger.error(f"Fehler bei Zombie-Reconciliation: {e}", exc_info=True)


async def _re_attach_container(
    run_id: UUID,
    container: docker.models.containers.Container,
    session: Optional[Session] = None,
) -> None:
    """
    Re-attacht zu einem laufenden Container (nach Crash-Recovery).
    
    Args:
        run_id: Run-ID
        container: Docker-Container-Objekt
        session: Optionale SQLModel Session (None = eigene Session erzeugen & schließen)
    """
    # Vor dem try gebunden, damit der Fehlerpfad die Streams auch dann beenden
    # kann, wenn die Exception zwischen Task-Start und Finalisierung auftritt.
    log_task: Optional[asyncio.Task] = None
    metrics_task: Optional[asyncio.Task] = None
    owns_session = session is None
    if owns_session:
        session_gen = get_session()
        session = next(session_gen)
    try:
        run = session.get(PipelineRun, run_id)
        if not run:
            return
        
        # Log-Datei-Pfad
        log_file_path = Path(run.log_file)
        
        # Metrics-Datei-Pfad
        metrics_file_path = Path(run.metrics_file) if run.metrics_file else None
        
        # Queues erstellen
        log_queue = asyncio.Queue()
        _log_queues[run_id] = log_queue
        
        metrics_queue = asyncio.Queue()
        _metrics_queues[run_id] = metrics_queue
        
        # Pipeline-Metadaten laden
        pipeline = get_pipeline(run.pipeline_name)
        if not pipeline:
            return
        
        # Log-Streaming und Metrics-Monitoring wieder aufnehmen
        env_vars = run.env_vars or {}
        log_cursor = _LogCursor()
        log_task = asyncio.create_task(
            _stream_logs(container, log_file_path, log_queue, run_id, cursor=log_cursor)
        )
        
        cpu_soft_limit = getattr(pipeline.metadata, "cpu_soft_limit", None)
        mem_soft_limit = getattr(pipeline.metadata, "mem_soft_limit", None)
        if metrics_file_path:
            metrics_task = asyncio.create_task(
                _monitor_metrics(
                    container, metrics_file_path, metrics_queue, pipeline, run_id, session, env_vars,
                    cpu_soft_limit=cpu_soft_limit, mem_soft_limit=mem_soft_limit,
                )
            )
        else:
            # Metrics-Datei-Pfad erstellen
            metrics_file_path = Path(config.LOGS_DIR / f"{run_id}_metrics.jsonl")
            metrics_task = asyncio.create_task(
                _monitor_metrics(
                    container, metrics_file_path, metrics_queue, pipeline, run_id, session, env_vars,
                    cpu_soft_limit=cpu_soft_limit, mem_soft_limit=mem_soft_limit,
                )
            )
            run.metrics_file = str(metrics_file_path)
            session.add(run)
            session.commit()
        
        # Container-Wait in Slices (< HAProxy 10m-Timeout)
        exit_code = await _wait_for_container(container, run_id)
        
        # Tasks beenden – wie im normalen Run-Pfad mit begrenztem Warten und
        # Nachlesen der letzten Logzeilen. Ohne das schneidet das Entfernen des
        # Containers weiter unten die Logdatei ab.
        await _finalize_run_streams(
            log_task, metrics_task, container, log_file_path, run_id,
            log_cursor=log_cursor,
        )
        
        # Exit-Code extrahieren
        exit_code_value = exit_code.get("StatusCode", -1) if isinstance(exit_code, dict) else exit_code
        
        # Spezielle Exit-Code-Erkennung
        # OOM Detection wird bereits in _run_container_task durchgeführt
        error_type = _classify_exit_code(exit_code_value, False)
        
        # Status aktualisieren
        run = session.get(PipelineRun, run_id)
        if run:
            run.exit_code = exit_code_value
            run.finished_at = datetime.now(timezone.utc)
            
            if exit_code_value == 0:
                run.status = RunStatus.SUCCESS
            else:
                run.status = RunStatus.FAILED
                # Error-Type in Log-Datei schreiben (für UI-Anzeige)
                if error_type:
                    logger.warning(f"Run {run_id} fehlgeschlagen: {error_type} (Exit-Code: {exit_code_value})")
            
            session.add(run)
            session.commit()
        
        # Pipeline-Statistiken aktualisieren
        await _update_pipeline_stats(
            run.pipeline_name, exit_code_value == 0, session, triggered_by=run.triggered_by,
            run_date=run.started_at.date() if run.started_at else None,
        )
        # Container entfernen (gibt die Streams des Runs frei)
        try:
            await _remove_container(container, run_id)
        except Exception as e:
            logger.error(
                "Container-Cleanup für Run %s endgültig fehlgeschlagen: %s. "
                "Container manuell entfernen: docker rm -f %.12s",
                run_id, e, getattr(container, "id", "unbekannt"),
            )
        
        # Container aus Tracking entfernen
        async with _concurrency_lock:
            _running_containers.pop(run_id, None)
        
        # Queues aufräumen
        _log_queues.pop(run_id, None)
        _metrics_queues.pop(run_id, None)
        
    except Exception as e:
        logger.error(f"Fehler beim Re-attach für Run {run_id}: {e}", exc_info=True)
        # Ohne das hier bleiben die Streams verwaist: bricht der Re-Attach ab –
        # etwa weil container.wait() die Verbindung zum Daemon verliert –, laufen
        # Log- und Metrics-Task bis zum Prozessende weiter und belegen je einen
        # Worker im Stream-Pool. Der Run bliebe ausserdem im Tracking stehen und
        # gälte damit dauerhaft als laufend.
        await _stop_stream_task(
            log_task, run_id, "Log-Streaming", LOG_TASK_SHUTDOWN_TIMEOUT_SECONDS
        )
        await _stop_stream_task(
            metrics_task, run_id, "Metrics-Monitoring", METRICS_TASK_SHUTDOWN_TIMEOUT_SECONDS
        )
        async with _concurrency_lock:
            _running_containers.pop(run_id, None)
        _log_queues.pop(run_id, None)
        _metrics_queues.pop(run_id, None)
        # Status bleibt RUNNING: der Container läuft womöglich noch, und die
        # Zombie-Reconciliation beim nächsten Start hängt sich nur an solche
        # Runs wieder an bzw. schreibt beendete Container fort.
    finally:
        if owns_session and session is not None:
            try:
                session.close()
            except Exception:
                pass


async def check_container_health(run_id: UUID, session: Session) -> Dict[str, Any]:
    """
    Führt einen Health-Check für einen laufenden Run (Container oder Job) durch.
    
    Args:
        run_id: Run-ID
        session: SQLModel Session
    
    Returns:
        Dictionary mit Health-Status-Informationen
    """
    if config.PIPELINE_EXECUTOR == "kubernetes":
        from app.executor import kubernetes_backend
        return await kubernetes_backend.check_container_health(run_id, session)
    try:
        # Container aus Tracking-Dictionary abrufen
        async with _concurrency_lock:
            container = _running_containers.get(run_id)
        
        if container is None:
            return {
                "healthy": False,
                "reason": "Container nicht gefunden (bereits beendet?)"
            }
        
        # Container-Status prüfen
        await control_pool.run(container.reload)
        container_status = container.status
        
        if container_status != "running":
            return {
                "healthy": False,
                "reason": f"Container-Status: {container_status}"
            }
        
        # Health-Check-Status prüfen (falls konfiguriert)
        health_status = container.attrs.get("State", {}).get("Health", {}).get("Status")
        
        if health_status:
            return {
                "healthy": health_status == "healthy",
                "status": health_status,
                "container_status": container_status
            }
        
        # Kein Health-Check konfiguriert, aber Container läuft
        return {
            "healthy": True,
            "status": "running",
            "container_status": container_status
        }
        
    except Exception as e:
        logger.error(f"Fehler beim Health-Check für Run {run_id}: {e}", exc_info=True)
        return {
            "healthy": False,
            "reason": f"Fehler: {str(e)}"
        }


async def graceful_shutdown(session: Session) -> None:
    """
    Führt einen Graceful Shutdown durch (alle laufenden Runs beenden).
    
    Wird beim App-Shutdown aufgerufen, um alle laufenden Container/Jobs
    sauber zu beenden und Status in DB zu aktualisieren.
    
    Args:
        session: SQLModel Session
    """
    if config.PIPELINE_EXECUTOR == "kubernetes":
        from app.executor import kubernetes_backend
        await kubernetes_backend.graceful_shutdown(session)
        return
    logger.info("Graceful Shutdown: Beende alle laufenden Runs...")
    
    # Alle RUNNING-Runs in DB finden
    runs = session.exec(
        select(PipelineRun).where(PipelineRun.status == RunStatus.RUNNING)
    ).all()
    if not runs:
        logger.info("Graceful Shutdown abgeschlossen: keine laufenden Runs")
        return

    budget = max(1, config.GRACEFUL_SHUTDOWN_TIMEOUT)
    # Docker sendet nach `t` Sekunden SIGKILL an den Container. Der Wert muss
    # unter dem Gesamtbudget liegen, damit die Antwort noch ankommt.
    stop_timeout = max(1, budget - SHUTDOWN_STOP_RESERVE_SECONDS)

    async with _concurrency_lock:
        containers = {run.id: _running_containers.get(run.id) for run in runs}

    # Parallel statt nacheinander: ein einzelner container.stop() blockiert bis
    # zu `stop_timeout` plus dem Client-Timeout von docker-py. Sequenziell wäre
    # das Budget nach dem ersten Container aufgebraucht, und alles Weitere
    # erledigte erst die Zombie-Reconciliation beim nächsten Start.
    tasks = {
        run.id: asyncio.create_task(
            _stop_container_for_shutdown(run.id, containers.get(run.id), stop_timeout),
            name=f"shutdown-stop-{run.id}",
        )
        for run in runs
    }
    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks.values(), return_exceptions=True), timeout=budget
        )
    except asyncio.TimeoutError:
        unfinished = sum(1 for t in tasks.values() if t.cancelled() or not t.done())
        logger.warning(
            "Graceful Shutdown: Budget von %ds erschöpft – %d von %d Containern nicht "
            "mehr gestoppt. Ihre Runs bleiben auf RUNNING und werden beim nächsten "
            "Start reconciliert.",
            budget, unfinished, len(runs),
        )
        for task in tasks.values():
            task.cancel()

    finished_at = datetime.now(timezone.utc)
    stopped = updated = 0
    for run in runs:
        task = tasks[run.id]
        if not task.done() or task.cancelled():
            # Nicht mehr geschafft: bewusst auf RUNNING lassen. Die
            # Zombie-Reconciliation beim nächsten Start hängt sich an noch
            # laufende Container wieder an und schreibt beendete fort; ein
            # anderer Status würde genau das verhindern.
            continue
        if task.exception() is not None or not task.result():
            run.status = RunStatus.WARNING
        else:
            run.status = RunStatus.INTERRUPTED
            stopped += 1
        run.finished_at = finished_at
        session.add(run)
        updated += 1

    if updated:
        try:
            session.commit()
        except Exception as e:
            session.rollback()
            logger.error("Graceful Shutdown: Status-Update fehlgeschlagen: %s", e)

    logger.info(
        "Graceful Shutdown abgeschlossen: %d von %d Runs gestoppt, %d als WARNING markiert "
        "(Stop fehlgeschlagen oder Container nicht mehr getrackt), %d ohne Status-Update "
        "(werden bei der nächsten Zombie-Reconciliation aufgeräumt)",
        stopped, len(runs), updated - stopped, len(runs) - updated,
    )


async def _stop_container_for_shutdown(
    run_id: UUID,
    container: Optional[docker.models.containers.Container],
    stop_timeout: int,
) -> bool:
    """
    Stoppt einen Container beim Shutdown.

    Args:
        run_id: Run-ID (für Logging)
        container: Docker-Container-Objekt oder None, wenn nicht mehr getrackt
        stop_timeout: Sekunden bis Docker SIGKILL sendet

    Returns:
        True, wenn der Container gestoppt wurde; False, wenn er nicht mehr
        getrackt war oder das Stoppen fehlschlug.
    """
    if container is None:
        return False
    try:
        await control_pool.run(lambda: container.stop(timeout=stop_timeout))
        return True
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Fehler beim Stoppen von Container für Run %s: %s", run_id, e)
        return False
