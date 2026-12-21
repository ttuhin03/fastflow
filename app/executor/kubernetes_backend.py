"""
Kubernetes Job Execution Backend.

Führt Pipeline-Runs als Kubernetes Jobs aus (für containerd-only/Talos-Cluster).
- Erstellt Job mit gleichen Env/Limits wie Docker-Pfad
- Kopiert Pipeline in shared RWM-Volume (pipeline_runs/<run_id>)
- Streamt Pod-Logs in Log-Queue, optionale Metrics
- Cancel, Reconcile, Graceful Shutdown
"""

import asyncio
import json
import logging
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Set
from uuid import UUID

from kubernetes import client, config
from kubernetes.client.rest import ApiException
from sqlmodel import Session, select

from app.core.config import config as app_config
from app.core.database import get_session
from app.metrics_prometheus import track_run_finished, track_run_started
from app.models import Pipeline, PipelineRun, RunStatus
from app.services.pipeline_discovery import DiscoveredPipeline, get_pipeline
from app.services.downstream_triggers import get_downstream_pipelines_to_trigger
from app.services.run_env import secret_env_keys
from app.resilience.retry_strategy import wait_for_retry

# Notebook-Zellen-Protokoll und gepufferte Persistenz (geteilt mit dem Docker-Pfad)
from app.executor.cell_logs import (
    PREFIX_CELL_END,
    PREFIX_CELL_OUTPUT,
    PREFIX_CELL_START,
    CellLogBuffer,
)
from app.executor.core import LOG_FILE_FLUSH_INTERVAL_SECONDS
from app.executor.thread_pools import control_pool, stream_pool
from app.executor.worker_runtime import (
    build_k8s_container_security_context,
    build_k8s_pod_security_context,
    k8s_worker_volume_mount_specs,
    resolve_shared_pipelines_dir,
    worker_base_env,
)

logger = logging.getLogger(__name__)

# K8s API-Clients (bei init gesetzt)
_batch_api: Optional[client.BatchV1Api] = None
_core_api: Optional[client.CoreV1Api] = None
_initialized = False

# Label für Run-Zuordnung
JOB_LABEL_RUN_ID = "fastflow-run-id"
JOB_LABEL_PIPELINE = "fastflow-pipeline"

#: API-Calls pro Run im Graceful Shutdown: Job-Liste und Job-Löschung. Das
#: Shutdown-Budget wird gleichmässig auf beide verteilt, damit auch der zweite
#: Call noch hineinpasst.
SHUTDOWN_API_CALLS_PER_RUN = 2

def init_kubernetes_client() -> None:
    """Lädt Kubeconfig (in-cluster oder KUBECONFIG) und initialisiert API-Clients."""
    global _batch_api, _core_api, _initialized
    try:
        try:
            config.load_incluster_config()
            logger.info("Kubernetes in-cluster config geladen")
        except config.ConfigException:
            config.load_kube_config()
            logger.info("Kubernetes kubeconfig geladen")
        _batch_api = client.BatchV1Api()
        _core_api = client.CoreV1Api()
        _initialized = True
    except Exception as e:
        logger.error("Kubernetes-Client-Initialisierung fehlgeschlagen: %s", e)
        raise RuntimeError(f"Kubernetes-Client fehlgeschlagen: {e}") from e


def _get_apis() -> tuple:
    if not _initialized or _batch_api is None or _core_api is None:
        raise RuntimeError("Kubernetes-Backend nicht initialisiert (init_kubernetes_client aufrufen)")
    return _batch_api, _core_api


def _shared_pipeline_run_path(run_id: UUID) -> Path:
    """Pfad für Pipeline-Kopie im shared Volume (Orchestrator + Job).

    run_id wird über UUID() kanonisiert: das Ergebnis besteht nur aus [0-9a-f-],
    enthält also keine Separatoren/Traversal-Sequenzen (Path-Injection-Schranke)."""
    base = Path(app_config.KUBERNETES_SHARED_CACHE_MOUNT_PATH)
    safe_id = str(UUID(str(run_id)))
    return base / "pipeline_runs" / safe_id


def _copy_pipeline_to_shared(pipeline: DiscoveredPipeline, run_id: UUID) -> Path:
    """Kopiert Pipeline-Verzeichnis nach shared Volume; gibt Zielpfad zurück."""
    dest = _shared_pipeline_run_path(run_id)
    dest.mkdir(parents=True, exist_ok=True)
    # Ziel leeren falls vorheriger Run abgebrochen
    for p in dest.iterdir():
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    shutil.copytree(pipeline.path, dest, dirs_exist_ok=True)
    shared_dir = resolve_shared_pipelines_dir(app_config.PIPELINES_DIR)
    if shared_dir is not None and not (dest / "shared").exists():
        shutil.copytree(shared_dir, dest / "shared", dirs_exist_ok=True)
    # copytree schliesst mit copystat(src, dest) ab und hängt dem Ziel damit die
    # mtime der *Quelle* an — beim Pipeline-Verzeichnis aus dem Git-Checkout also
    # ein Datum von vor Wochen. Der Waisen-Sweep misst an dieser mtime das Alter
    # des Verzeichnisses; ohne den Stempel hier ist eine frische Kopie für ihn
    # sofort alt und die Schonfrist in cleanup_orphaned_shared_pipeline_runs
    # wirkungslos.
    try:
        os.utime(dest, None)
    except OSError as e:
        # Der Sweep hat mit dem Run-Status eine zweite, unabhängige Schranke.
        # Ein fehlender Stempel kostet die Schonfrist, nicht den Run.
        logger.warning("Zeitstempel für pipeline_runs/%s nicht gesetzt: %s", run_id, e)
    return dest


def _cleanup_shared_pipeline_run(run_id: UUID) -> None:
    """Löscht das Pipeline-Run-Verzeichnis im shared Volume (nach Run-Ende, um Speicher freizugeben)."""
    # Pfad ist über UUID()-Kanonisierung in _shared_pipeline_run_path abgesichert.
    path = _shared_pipeline_run_path(run_id)
    if not path.exists():
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            logger.warning("Cleanup pipeline_runs/%s: Verzeichnis nicht vollständig gelöscht", run_id)
        else:
            logger.debug("Cleanup pipeline_runs/%s ok", run_id)
    except Exception as e:
        logger.warning("Cleanup pipeline_runs/%s fehlgeschlagen: %s", run_id, e)


# Ein Run-Verzeichnis darf nur verschwinden, wenn der Run nachweislich beendet
# ist. Deshalb die explizite Liste der Endzustände statt "alles ausser RUNNING":
# käme ein Status dazu, würde die Negativform das Verzeichnis eines noch
# laufenden Runs löschen.
_TERMINAL_RUN_STATUSES = frozenset({
    RunStatus.SUCCESS,
    RunStatus.FAILED,
    RunStatus.INTERRUPTED,
    RunStatus.WARNING,
})

# Schonfrist für frische Verzeichnisse. run_container_task legt die Kopie an,
# bevor es den Run auf RUNNING setzt — dazwischen ist der Run PENDING, und der
# Statuswechsel kann in einer noch nicht committeten Transaktion stecken. Der
# Sweep liest aus einer eigenen Session und sieht dann womöglich gar keinen Run,
# würde also einem gerade startenden Run die Dateien unter den Füssen wegräumen.
# Solange der Sweep nur beim Start lief, war das folgenlos (es läuft nichts);
# im periodischen Lauf ist es das nicht.
_ORPHAN_SWEEP_MIN_AGE_SECONDS = 15 * 60


def cleanup_orphaned_shared_pipeline_runs(session: Session) -> int:
    """
    Löscht pipeline_runs/<run_id>-Verzeichnisse beendeter Runs im shared Volume.

    Gelöscht wird nur, was beides erfüllt: der Run steht in einem Endzustand (oder
    fehlt in der DB) *und* das Verzeichnis ist älter als
    _ORPHAN_SWEEP_MIN_AGE_SECONDS. Übrig bleiben damit genau die Verzeichnisse,
    die der finally-Block von run_container_task nicht mehr erreicht hat — etwa
    weil der Pod mitten im Run gestorben ist.

    Läuft beim App-Start und danach periodisch (siehe startup.py).
    Returns: Anzahl gelöschter Verzeichnisse.
    """
    base = Path(app_config.KUBERNETES_SHARED_CACHE_MOUNT_PATH) / "pipeline_runs"
    if not base.is_dir():
        return 0
    cutoff = time.time() - _ORPHAN_SWEEP_MIN_AGE_SECONDS
    deleted = 0
    for entry in base.iterdir():
        if not entry.is_dir():
            continue
        try:
            run_id = UUID(entry.name)
        except ValueError:
            logger.debug("pipeline_runs-Cleanup: ignoriere Nicht-UUID-Verzeichnis %s", entry.name)
            continue
        if not _is_finished_run_dir(entry, run_id, cutoff, session):
            continue
        _cleanup_shared_pipeline_run(run_id)
        deleted += 1
    if deleted:
        logger.info("pipeline_runs-Cleanup: %d Verzeichnis(se) beendeter Runs gelöscht", deleted)
    return deleted


def sweep_orphaned_shared_pipeline_runs() -> None:
    """
    Parameterloser Einstieg für den Scheduler; öffnet und schliesst seine Session selbst.

    Muss auf Modulebene liegen: APScheduler legt seine Jobs im SQLAlchemyJobStore
    ab und braucht dafür eine importierbare Referenz auf die Callable
    (``modul:name``). Eine in run_startup_tasks verschachtelte Funktion hat keine
    — ``add_job`` lehnt sie mit "cannot be serialized" ab, der Startup-Schritt
    wird als "nicht kritisch" geloggt, und der Job läuft nie.
    """
    session_gen = get_session()
    session = next(session_gen)
    try:
        cleanup_orphaned_shared_pipeline_runs(session)
    finally:
        session.close()


def _is_finished_run_dir(entry: Path, run_id: UUID, cutoff: float, session: Session) -> bool:
    """True wenn das Verzeichnis zu einem beendeten Run gehört und älter als cutoff ist."""
    # Die mtime taugt als Alter nur, weil _copy_pipeline_to_shared sie nach dem
    # copytree ausdrücklich auf "jetzt" setzt — copytree selbst vererbt dem Ziel
    # die mtime der Quelle. Wer das dort entfernt, nimmt dieser Schranke die
    # Grundlage; der Run-Status unten bleibt dann die einzige.
    try:
        if entry.stat().st_mtime > cutoff:
            return False
    except OSError:
        # Zwischen iterdir() und stat() verschwunden — dann gibt es nichts zu tun.
        return False
    run = session.get(PipelineRun, run_id)
    return run is None or run.status in _TERMINAL_RUN_STATUSES


def _memory_to_quantity(mem_limit: str) -> str:
    """Konvertiert Memory-Limit (z. B. '512m', '1g') in K8s quantity."""
    s = (mem_limit or "").strip().lower()
    if not s:
        return ""
    if s.endswith("i"):  # Ki, Mi, Gi
        return s
    if s.endswith("mb"):
        return s[:-2].strip() + "Mi"
    if s.endswith("m") and not s.endswith("em"):
        return s[:-1].strip() + "Mi"
    if s.endswith("gb"):
        return s[:-2].strip() + "Gi"
    if s.endswith("g") and not s.endswith("ig"):
        return s[:-1].strip() + "Gi"
    if s.endswith("k"):
        return s[:-1].strip() + "Ki"
    return s


def _classify_exit_code(exit_code: int, oom_killed: bool = False) -> Optional[str]:
    """Exit-Code in Fehlertyp (wie in core)."""
    if oom_killed or exit_code == 137:
        return "OOM (Out of Memory) - Container wurde wegen Memory-Limit gekillt"
    if exit_code == 125:
        return "Container-Start fehlgeschlagen"
    if exit_code == 126:
        return "Command nicht ausführbar"
    if exit_code == 127:
        return "Command nicht gefunden"
    if exit_code == -1:
        return "Timeout - Container wurde wegen Timeout beendet"
    if exit_code != 0:
        return f"Pipeline-Fehler (Exit-Code: {exit_code})"
    return None


async def run_container_task(
    run_id: UUID,
    pipeline: DiscoveredPipeline,
    env_vars: Dict[str, str],
    pre_heating_lock: asyncio.Lock,
) -> None:
    """
    Führt einen Pipeline-Run als Kubernetes Job aus.
    Erstellt Log/Metrics-Queues in core, kopiert Pipeline ins shared Volume,
    erstellt Job, streamt Logs, wartet auf Abschluss, aktualisiert DB.
    """
    from app.executor import core as executor_core

    session_gen = get_session()
    session = next(session_gen)
    log_queue: Optional[asyncio.Queue] = None
    metrics_queue: Optional[asyncio.Queue] = None
    job_name: Optional[str] = None

    try:
        run = session.get(PipelineRun, run_id)
        if not run:
            logger.error("Run %s nicht in Datenbank gefunden", run_id)
            return

        # Effektive Limits/Timeout/Retry (wie in _run_container_task)
        schedule_config: Optional[Dict[str, Any]] = None
        if getattr(run, "run_config_id", None) and getattr(pipeline.metadata, "schedules", None):
            for s in pipeline.metadata.schedules:
                if s.get("id") == run.run_config_id:
                    schedule_config = s
                    break
        _cpu = schedule_config.get("cpu_hard_limit") if schedule_config else None
        effective_cpu = _cpu if _cpu is not None else getattr(pipeline.metadata, "cpu_hard_limit", None)
        _mem = schedule_config.get("mem_hard_limit") if schedule_config else None
        effective_mem = _mem if _mem is not None else getattr(pipeline.metadata, "mem_hard_limit", None)
        _timeout = schedule_config.get("timeout") if schedule_config else None
        effective_timeout = None
        if _timeout is not None:
            effective_timeout = None if _timeout == 0 else _timeout
        else:
            t = pipeline.get_timeout()
            effective_timeout = None if t == 0 else t
        # Globaler Container-Timeout aus Einstellungen (Pipeline & Runs), falls weder Schedule noch Pipeline einen setzen
        if effective_timeout is None:
            effective_timeout = app_config.CONTAINER_TIMEOUT
        _retry = schedule_config.get("retry_attempts") if schedule_config else None
        effective_retry = _retry if _retry is not None else getattr(pipeline.metadata, "retry_attempts", None)
        _retry_strat = schedule_config.get("retry_strategy") if schedule_config else None
        effective_retry_strategy = _retry_strat if _retry_strat is not None else getattr(pipeline.metadata, "retry_strategy", None)

        if app_config.UV_PRE_HEAT:
            async with pre_heating_lock:
                pass

        py_version = pipeline.get_python_version()
        try:
            from app.git_sync.sync import ensure_python_version
            # Stream-Pool: fehlt der Interpreter, startet uv einen Download, der
            # Minuten dauern kann.
            await stream_pool.run(lambda: ensure_python_version(py_version))
        except Exception as e:
            logger.warning("Python-Version %s sicherstellen fehlgeschlagen: %s", py_version, e)

        log_file_path = Path(run.log_file)
        log_file_path.parent.mkdir(parents=True, exist_ok=True)
        if not log_file_path.exists():
            log_file_path.touch()
        metrics_file_path = Path(app_config.LOGS_DIR / f"{run_id}_metrics.jsonl")

        log_queue = asyncio.Queue()
        metrics_queue = asyncio.Queue()
        executor_core._log_queues[run_id] = log_queue
        executor_core._metrics_queues[run_id] = metrics_queue

        # Pipeline ins shared Volume kopieren; UV-Cache-Verzeichnisse anlegen
        _copy_pipeline_to_shared(pipeline, run_id)
        base = Path(app_config.KUBERNETES_SHARED_CACHE_MOUNT_PATH)
        (base / "uv_cache").mkdir(parents=True, exist_ok=True)
        (base / "uv_python").mkdir(parents=True, exist_ok=True)

        namespace = app_config.KUBERNETES_NAMESPACE
        pvc_name = app_config.KUBERNETES_CACHE_PVC_NAME
        sub_path_run = f"pipeline_runs/{run_id}"
        run_id_short = str(run_id).replace("-", "")[:8]
        pipeline_slug = (pipeline.name or "run").replace("_", "-").lower()
        if not pipeline_slug.replace("-", "").isalnum():
            pipeline_slug = "run"
        job_name = f"ff-{pipeline_slug}-{run_id_short}"[:63]

        base_env = worker_base_env(env_vars)
        container_env = [client.V1EnvVar(name=k, value=str(v)) for k, v in base_env.items()]

        resources: Dict[str, Any] = {}
        if effective_mem:
            resources["limits"] = {"memory": _memory_to_quantity(effective_mem)}
        if effective_cpu:
            resources.setdefault("limits", {})["cpu"] = str(effective_cpu)
            # Request wenig CPU, damit der Pod auch auf kleinen Nodes (z. B. Minikube) geplant werden kann
            resources.setdefault("requests", {})["cpu"] = "100m"

        volume = client.V1Volume(
            name="cache",
            persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(claim_name=pvc_name),
        )
        tmp_volume = client.V1Volume(
            name="tmp",
            empty_dir=client.V1EmptyDirVolumeSource(),
        )
        mounts = [
            client.V1VolumeMount(
                name=spec["name"],
                mount_path=spec["mount_path"],
                sub_path=spec["sub_path"],
                read_only=spec["read_only"],
            )
            for spec in k8s_worker_volume_mount_specs(sub_path_run)
        ]
        container = client.V1Container(
            name="pipeline",
            image=app_config.WORKER_BASE_IMAGE,
            image_pull_policy="IfNotPresent",
            command=executor_core._build_container_command(pipeline),
            env=container_env,
            volume_mounts=mounts,
            resources=client.V1ResourceRequirements(**resources) if resources else None,
            security_context=build_k8s_container_security_context(client),
        )
        pod_spec = client.V1PodSpec(
            restart_policy="Never",
            containers=[container],
            volumes=[volume, tmp_volume],
            security_context=build_k8s_pod_security_context(client),
        )
        template = client.V1PodTemplateSpec(
            metadata=client.V1ObjectMeta(
                labels={
                    "app": "fastflow-runner",
                    JOB_LABEL_RUN_ID: str(run_id),
                    JOB_LABEL_PIPELINE: pipeline.name,
                }
            ),
            spec=pod_spec,
        )
        job = client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=client.V1ObjectMeta(
                name=job_name,
                labels={
                    "app": "fastflow-runner",
                    JOB_LABEL_RUN_ID: str(run_id),
                    JOB_LABEL_PIPELINE: pipeline.name,
                },
            ),
            spec=client.V1JobSpec(
                ttl_seconds_after_finished=app_config.KUBERNETES_JOB_TTL_SECONDS_AFTER_FINISHED or None,
                backoff_limit=0,
                template=template,
                active_deadline_seconds=int(effective_timeout) if effective_timeout else None,
            ),
        )
        batch_api, core_api = _get_apis()
        batch_api.create_namespaced_job(namespace=namespace, body=job)
        logger.info("Job %s für Run %s erstellt", job_name, run_id)
        job_creation_time = datetime.now(timezone.utc)

        run.status = RunStatus.RUNNING
        session.add(run)
        session.commit()

        setup_start = time.time()
        try:
            track_run_started(pipeline.name)
        except Exception:
            pass

        first_log_event = asyncio.Event()
        setup_container_ts_queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        log_task = asyncio.create_task(
            _stream_pod_logs(
                run_id, namespace, job_name, log_file_path, log_queue, first_log_event,
                setup_container_ts_queue=setup_container_ts_queue,
            )
        )
        metrics_task = asyncio.create_task(
            _emit_placeholder_metrics(
                metrics_file_path, metrics_queue, run_id,
                namespace=namespace, job_name=job_name,
            )
        )

        try:
            await asyncio.wait_for(first_log_event.wait(), timeout=120.0)
            try:
                setup_container_ts = setup_container_ts_queue.get_nowait()
                setup_duration = (setup_container_ts - job_creation_time).total_seconds()
            except asyncio.QueueEmpty:
                setup_duration = time.time() - setup_start
        except asyncio.TimeoutError:
            setup_duration = None
        run = session.get(PipelineRun, run_id)
        if run:
            run.setup_duration = setup_duration
            session.add(run)
            session.commit()

        # Warten auf Job-Ende
        exit_code_value, oom_killed = await _wait_for_job_completion(
            run_id, namespace, job_name, effective_timeout
        )

        await asyncio.sleep(0.5)
        log_task.cancel()
        try:
            await asyncio.wait_for(log_task, timeout=2.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        metrics_task.cancel()
        try:
            await asyncio.wait_for(metrics_task, timeout=1.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass

        error_type = _classify_exit_code(exit_code_value, oom_killed)
        run = session.get(PipelineRun, run_id)
        if not run:
            logger.error("Run %s beim Status-Update nicht gefunden", run_id)
            return
        if run.status not in (RunStatus.PENDING, RunStatus.RUNNING):
            logger.info(
                "Run %s bereits in nicht-laufendem Status %s (z.B. durch Cancel), "
                "überspringe Completion-Update",
                run_id, run.status.value,
            )
            return
        run.exit_code = exit_code_value
        run.finished_at = datetime.now(timezone.utc)
        if exit_code_value == 0:
            run.status = RunStatus.SUCCESS
        else:
            run.status = RunStatus.FAILED
            if run.env_vars is None:
                run.env_vars = {}
            run.env_vars["_fastflow_error_type"] = "pipeline_error"
            if error_type:
                run.env_vars["_fastflow_error_message"] = error_type
        if metrics_file_path.exists():
            run.metrics_file = str(metrics_file_path)
        session.add(run)
        session.commit()

        duration_seconds = (run.finished_at - run.started_at).total_seconds() if run.finished_at and run.started_at else 0.0
        if exit_code_value == 0:
            try:
                track_run_finished(pipeline.name, "completed", duration_seconds)
            except Exception:
                pass
        else:
            try:
                track_run_finished(pipeline.name, "failed", duration_seconds)
            except Exception:
                pass

        await executor_core._update_pipeline_stats(
            pipeline.name, exit_code_value == 0, session, triggered_by=run.triggered_by,
            run_date=run.started_at.date() if run.started_at else None,
        )
        if exit_code_value == 0:
            await executor_core._trigger_downstream_pipelines(pipeline.name, success=True, session=session)

        # Retry
        if exit_code_value != 0 and pipeline.get_entry_type() != "notebook":
            run = session.get(PipelineRun, run_id)
            retry_attempts = effective_retry or app_config.RETRY_ATTEMPTS
            if run and retry_attempts and retry_attempts > 0:
                current_retry_count = (run.env_vars or {}).get("_fastflow_retry_count", "0")
                try:
                    current_retry_count = int(current_retry_count)
                except (ValueError, TypeError):
                    current_retry_count = 0
                if current_retry_count < retry_attempts:
                    await wait_for_retry(current_retry_count + 1, effective_retry_strategy)
                    new_env = run.env_vars.copy()
                    new_env["_fastflow_retry_count"] = str(current_retry_count + 1)
                    new_env["_fastflow_previous_run_id"] = str(run.id)
                    from app.executor.core import run_pipeline
                    await run_pipeline(
                        run.pipeline_name,
                        env_vars=new_env,
                        parameters=None,
                        session=session,
                        triggered_by=f"{run.triggered_by}_retry",
                        run_config_id=run.run_config_id,
                        inherited_secret_keys=secret_env_keys(run),
                    )
                    return
        if exit_code_value != 0 and run:
            from app.services.notifications import send_notifications
            await send_notifications(run, RunStatus.FAILED)
    except Exception as e:
        logger.exception("Kubernetes run_container_task Fehler für Run %s: %s", run_id, e)
        run = session.get(PipelineRun, run_id)
        if run:
            run.status = RunStatus.FAILED
            run.finished_at = datetime.now(timezone.utc)
            run.exit_code = -1
            executor_core.mark_infrastructure_error(run, e)
            session.add(run)
            session.commit()
            await executor_core._update_pipeline_stats(
                run.pipeline_name, False, session, triggered_by=run.triggered_by,
                run_date=run.started_at.date() if run.started_at else None,
            )
    finally:
        executor_core._log_queues.pop(run_id, None)
        executor_core._metrics_queues.pop(run_id, None)
        _cleanup_shared_pipeline_run(run_id)
        try:
            next(session_gen)
        except StopIteration:
            pass


def _is_only_k8s_timestamp(line: str) -> bool:
    """True wenn die Zeile nur ein K8s RFC3339-Timestamp ist (Chunk-Grenze trennt Timestamp und Inhalt)."""
    s = (line or "").strip()
    if len(s) < 20 or s[-1] != "Z":
        return False
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _format_k8s_log_timestamp(line: str):
    """
    Extrahiert K8s-Log-Timestamp (RFC3339 am Zeilenanfang) und gibt (display_ts, content, dt) zurück.
    Bei timestamps=True: "2026-02-13T14:37:41.123456789Z Log text" oder "…Z\\tLog text".
    Returns: (display_ts, content, datetime|None) oder None wenn kein K8s-Timestamp.
    """
    if not line or len(line) < 20:
        return None
    # K8s nutzt Space oder Tab nach dem Z
    idx_space = line.find("Z ")
    idx_tab = line.find("Z\t")
    idx = -1
    if idx_space >= 20:
        idx = idx_space
    if idx_tab >= 20 and (idx < 0 or idx_tab < idx):
        idx = idx_tab
    if idx < 20:
        return None
    ts_str = line[: idx + 1]
    content = line[idx + 2 :].lstrip()
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        display = dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        return (display, content, dt)
    except ValueError:
        return None


def _parse_leading_rfc3339(content: str):
    """
    Wenn der Log-Inhalt mit einem RFC3339-Timestamp beginnt (vom Skript gedruckt), diesen für
    die Anzeige nutzen. Returns (display_ts, rest_content) oder None.
    """
    if not content or len(content) < 20:
        return None
    for sep in ("Z ", "Z\t"):
        idx = content.find(sep)
        if idx >= 20:
            ts_str = content[: idx + 1]
            rest = content[idx + 2 :].lstrip()
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                display = dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                return (display, rest)
            except ValueError:
                pass
    return None


async def _stream_pod_logs(
    run_id: UUID,
    namespace: str,
    job_name: str,
    log_file_path: Path,
    log_queue: asyncio.Queue,
    first_log_event: asyncio.Event,
    setup_container_ts_queue: Optional[asyncio.Queue] = None,
) -> None:
    """Streamt Pod-Logs in Datei und Queue (Zeilen mit Timestamp)."""
    import aiofiles
    batch_api, core_api = _get_apis()
    SETUP_READY = "FASTFLOW_SETUP_READY"
    pending_ts_line: Optional[str] = None

    def _get_pod_name() -> Optional[str]:
        try:
            jobs = batch_api.list_namespaced_job(namespace=namespace, label_selector=f"{JOB_LABEL_RUN_ID}={run_id}")
            if not jobs.items:
                return None
            job = jobs.items[0]
            if not job.metadata or not job.metadata.name:
                return None
            pods = core_api.list_namespaced_pod(
                namespace=namespace,
                label_selector=f"job-name={job.metadata.name}",
            )
            if not pods.items:
                return None
            return pods.items[0].metadata.name
        except ApiException:
            return None

    pod_name = None
    for _ in range(60):
        pod_name = await control_pool.run(_get_pod_name)
        if pod_name:
            break
        await asyncio.sleep(1)
    if not pod_name:
        logger.warning("Pod für Job %s (Run %s) nicht gefunden", job_name, run_id)
        return

    def _can_stream_pod_logs() -> bool:
        """True wenn Log-Stream starten kann: Container läuft ODER Pod bereits beendet (dann Logs trotzdem lesbar)."""
        try:
            pod = core_api.read_namespaced_pod(name=pod_name, namespace=namespace)
            if not pod.status:
                return False
            if pod.status.phase == "Running":
                for cs in (pod.status.container_statuses or []):
                    if cs.name == "pipeline" and cs.ready:
                        return True
            if pod.status.phase in ("Succeeded", "Failed"):
                return True
        except ApiException:
            pass
        return False

    for _ in range(120):
        if await control_pool.run(_can_stream_pod_logs):
            break
        await asyncio.sleep(1)
    else:
        logger.warning("Pod %s (Run %s) weder Running noch beendet – Log-Stream übersprungen", pod_name, run_id)
        return

    # Zellen-Logs gebündelt schreiben statt pro Zeile (siehe app.executor.cell_logs).
    cell_buffer = CellLogBuffer(run_id)
    cell_buffer.start()

    try:
        resp = core_api.read_namespaced_pod_log(
            name=pod_name,
            namespace=namespace,
            container="pipeline",
            follow=True,
            timestamps=True,
            _preload_content=False,
        )
        async with aiofiles.open(log_file_path, "a", encoding="utf-8") as log_file:
            line_buffer = b""
            line_count = 0
            last_flush = time.monotonic()
            last_size_check = time.monotonic()
            while True:
                try:
                    chunk = await stream_pool.run(resp.read, 4096)
                    if not chunk:
                        break
                    line_buffer += chunk
                    while b"\n" in line_buffer:
                        line_part, line_buffer = line_buffer.split(b"\n", 1)
                        try:
                            line = line_part.decode("utf-8").rstrip()
                        except UnicodeDecodeError:
                            line = line_part.decode("utf-8", errors="replace").rstrip()
                        if not line:
                            continue
                        if _is_only_k8s_timestamp(line):
                            pending_ts_line = line.strip()
                            if not pending_ts_line.endswith(" "):
                                pending_ts_line += " "
                            continue
                        if pending_ts_line is not None:
                            line = pending_ts_line + line
                            pending_ts_line = None
                        parsed = _format_k8s_log_timestamp(line)
                        if parsed is not None:
                            ts_display, content_part, dt = parsed
                            if content_part.strip() == SETUP_READY:
                                first_log_event.set()
                                if setup_container_ts_queue is not None and dt is not None:
                                    try:
                                        setup_container_ts_queue.put_nowait(dt)
                                    except asyncio.QueueFull:
                                        pass
                                continue
                        elif line.strip() == SETUP_READY:
                            first_log_event.set()
                            continue
                        if parsed is not None:
                            ts_display, content, _ = parsed
                        else:
                            ts_display = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                            content = line
                        # Bevorzuge Timestamp aus dem Log-Inhalt (vom Skript), falls vorhanden
                        app_ts = _parse_leading_rfc3339(content)
                        if app_ts is not None:
                            ts_display, content = app_ts
                        is_cell_protocol = (
                            content.startswith(PREFIX_CELL_START)
                            or content.startswith(PREFIX_CELL_END)
                            or content.startswith(PREFIX_CELL_OUTPUT)
                        )
                        if is_cell_protocol:
                            await cell_buffer.handle_line(content)
                        log_line = f"[{ts_display}] {content}"
                        await log_file.write(log_line + "\n")
                        line_count += 1
                        # Zeitgetaktet flushen statt pro Zeile: über aiofiles ist
                        # jedes flush() ein Thread-Hop plus Syscall.
                        jetzt = time.monotonic()
                        if jetzt - last_flush >= LOG_FILE_FLUSH_INTERVAL_SECONDS:
                            await log_file.flush()
                            last_flush = jetzt
                        # Größencheck ebenfalls getaktet – vorher ein stat() pro Zeile.
                        if app_config.LOG_MAX_SIZE_MB and (
                            line_count % 1000 == 0 or jetzt - last_size_check > 10
                        ):
                            last_size_check = jetzt
                            await log_file.flush()
                            last_flush = jetzt
                            if log_file_path.exists():
                                file_size_mb = log_file_path.stat().st_size / (1024 * 1024)
                                if file_size_mb > app_config.LOG_MAX_SIZE_MB:
                                    logger.warning(
                                        "Log-Datei für Run %s überschreitet LOG_MAX_SIZE_MB (%s MB): %.2f MB – Stream gekappt",
                                        run_id, app_config.LOG_MAX_SIZE_MB, file_size_mb,
                                    )
                                    break
                        try:
                            log_queue.put_nowait(log_line)
                        except asyncio.QueueFull:
                            try:
                                log_queue.get_nowait()
                                log_queue.put_nowait(log_line)
                            except asyncio.QueueEmpty:
                                pass
                except (StopIteration, AttributeError):
                    break
            await log_file.flush()
        await cell_buffer.flush()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.warning("Log-Stream für Run %s: %s", run_id, e)
    finally:
        # Hintergrund-Flush beenden und Verbliebenes wegschreiben. Synchron, weil
        # auf dem Abbruchpfad kein await mehr verlässlich durchläuft.
        try:
            cell_buffer.drain_sync()
        except Exception as e:
            logger.warning(
                "Restliche Zellen-Logs für Run %s nicht geschrieben: %s", run_id, e
            )


def _parse_cpu_quantity(s: str) -> float:
    """Konvertiert K8s CPU-Quantity (z. B. '100m', '1') in Kerne (float). 1 Kern = 100%."""
    if not s:
        return 0.0
    s = s.strip()
    if s.endswith("n"):
        return int(s[:-1]) / 1_000_000_000.0
    if s.endswith("u"):
        return int(s[:-1]) / 1_000_000.0
    if s.endswith("m"):
        return int(s[:-1]) / 1000.0
    return float(s)


def _parse_memory_quantity_to_mb(s: str) -> float:
    """Konvertiert K8s Memory-Quantity (z. B. '128Ki', '50Mi') in MB."""
    if not s:
        return 0.0
    s = s.strip()
    num = 0
    i = 0
    while i < len(s) and (s[i].isdigit() or s[i] == "."):
        i += 1
    try:
        num = float(s[:i]) if s[:i] else 0.0
    except ValueError:
        return 0.0
    suffix = s[i:].lower() if i < len(s) else ""
    if suffix in ("", "b"):
        return num / (1024 * 1024)
    if suffix == "ki":
        return num / 1024
    if suffix == "mi":
        return num
    if suffix == "gi":
        return num * 1024
    return num / (1024 * 1024)


def _get_pod_metrics_from_api(namespace: str, pod_name: str) -> tuple:
    """Liest Pod-Metriken von metrics.k8s.io (falls metrics-server läuft). Returns (cpu_percent, ram_mb)."""
    try:
        custom_api = client.CustomObjectsApi()
        obj = custom_api.get_namespaced_custom_object(
            "metrics.k8s.io", "v1beta1", namespace, "pods", pod_name
        )
        containers = obj.get("containers", [])
        total_cpu = 0.0
        total_mem_mb = 0.0
        for c in containers:
            usage = c.get("usage", {})
            cpu_str = usage.get("cpu", "0")
            mem_str = usage.get("memory", "0")
            total_cpu += _parse_cpu_quantity(cpu_str)
            total_mem_mb += _parse_memory_quantity_to_mb(mem_str)
        return (total_cpu * 100.0, total_mem_mb)
    except Exception:
        return (0.0, 0.0)


def get_kubernetes_system_metrics() -> Dict[str, Any]:
    """
    Liefert System-Metriken für laufende Pipeline-Jobs (für /settings/system-metrics).
    Returns: active_containers, containers_ram_mb, containers_cpu_percent, container_details.
    """
    out = {
        "active_containers": 0,
        "containers_ram_mb": 0.0,
        "containers_cpu_percent": 0.0,
        "container_details": [],
    }
    try:
        batch_api, core_api = _get_apis()
        namespace = app_config.KUBERNETES_NAMESPACE
        jobs = batch_api.list_namespaced_job(
            namespace=namespace,
            label_selector="app=fastflow-runner",
        )
        total_ram_mb = 0.0
        total_cpu_percent = 0.0
        details = []
        for job in jobs.items or []:
            if not job.status or not getattr(job.status, "active", None) or job.status.active < 1:
                continue
            run_id_str = (job.metadata.labels or {}).get(JOB_LABEL_RUN_ID, "unknown")
            pipeline_name = (job.metadata.labels or {}).get(JOB_LABEL_PIPELINE, "unknown")
            job_name_val = job.metadata.name if job.metadata else None
            if not job_name_val:
                continue
            pods = core_api.list_namespaced_pod(
                namespace=namespace,
                label_selector=f"job-name={job_name_val}",
            )
            pod_name = pods.items[0].metadata.name if pods.items else None
            ram_mb, cpu_percent = 0.0, 0.0
            if pod_name:
                cpu_percent, ram_mb = _get_pod_metrics_from_api(namespace, pod_name)
            total_ram_mb += ram_mb
            total_cpu_percent += cpu_percent
            details.append({
                "run_id": run_id_str,
                "pipeline_name": pipeline_name,
                "container_id": pod_name[:12] if pod_name else "-",
                "ram_mb": round(ram_mb, 2),
                "ram_percent": 0.0,
                "cpu_percent": round(cpu_percent, 2),
                "status": "running",
            })
        out["active_containers"] = len(details)
        out["containers_ram_mb"] = round(total_ram_mb, 2)
        out["containers_cpu_percent"] = round(total_cpu_percent, 2)
        out["container_details"] = details
    except RuntimeError:
        pass
    except Exception as e:
        logger.warning("Kubernetes-System-Metriken: %s", e)
    return out


async def _emit_placeholder_metrics(
    metrics_file_path: Path,
    metrics_queue: asyncio.Queue,
    run_id: UUID,
    namespace: Optional[str] = None,
    job_name: Optional[str] = None,
) -> None:
    """Sendet Metrics: bei namespace+job_name wird die K8s Metrics-API (metrics-server) genutzt, sonst 0."""
    import aiofiles

    def _get_pod_name() -> Optional[str]:
        if not namespace or not job_name:
            return None
        try:
            _, core_api = _get_apis()
            pods = core_api.list_namespaced_pod(
                namespace=namespace,
                label_selector=f"job-name={job_name}",
            )
            if pods.items:
                return pods.items[0].metadata.name
        except Exception:
            pass
        return None

    try:
        async with aiofiles.open(metrics_file_path, "a", encoding="utf-8") as f:
            while True:
                cpu_percent, ram_mb = 0.0, 0.0
                if namespace and job_name:
                    # Stream-Pool: einzeln kurze Calls, die aber über die gesamte
                    # Laufzeit des Runs alle 2 s wiederkehren. Sie gehören damit
                    # ins Budget dieses Runs und nicht in den Control-Pool, der
                    # für Abbruch und Aufräumen freibleiben muss.
                    pod_name = await stream_pool.run(_get_pod_name)
                    if pod_name:
                        cpu_percent, ram_mb = await stream_pool.run(
                            lambda: _get_pod_metrics_from_api(namespace, pod_name)
                        )
                metric = {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "cpu_percent": round(cpu_percent, 2),
                    "ram_mb": round(ram_mb, 2),
                    "ram_limit_mb": 0.0,
                    "soft_limit_exceeded": False,
                }
                await f.write(json.dumps(metric) + "\n")
                await f.flush()
                try:
                    metrics_queue.put_nowait(metric)
                except asyncio.QueueFull:
                    try:
                        metrics_queue.get_nowait()
                        metrics_queue.put_nowait(metric)
                    except asyncio.QueueEmpty:
                        pass
                await asyncio.sleep(2)
    except asyncio.CancelledError:
        pass


async def _wait_for_job_completion(
    run_id: UUID,
    namespace: str,
    job_name: str,
    timeout_seconds: Optional[int],
) -> tuple:
    """Wartet auf Job-Ende; gibt (exit_code, oom_killed) zurück."""
    batch_api, core_api = _get_apis()
    deadline = (time.time() + timeout_seconds) if timeout_seconds else None
    oom_killed = False
    exit_code = -1

    while True:
        try:
            job = batch_api.read_namespaced_job(name=job_name, namespace=namespace)
        except ApiException as e:
            if e.status == 404:
                return -1, False
            raise
        if job.status.succeeded is not None and job.status.succeeded > 0:
            exit_code = 0
            break
        if job.status.failed is not None and job.status.failed > 0:
            # Exit-Code aus Pod-Container-Status
            pods = core_api.list_namespaced_pod(
                namespace=namespace,
                label_selector=f"job-name={job_name}",
            )
            for pod in pods.items or []:
                for cs in (pod.status.container_statuses or []):
                    if cs.name != "pipeline":
                        continue
                    if cs.state and cs.state.terminated:
                        exit_code = cs.state.terminated.exit_code or -1
                        if getattr(cs.state.terminated, "reason", None) == "OOMKilled":
                            oom_killed = True
                    break
            break
        if deadline and time.time() > deadline:
            exit_code = -1
            try:
                batch_api.delete_namespaced_job(name=job_name, namespace=namespace, propagation_policy="Background")
            except ApiException:
                pass
            break
        await asyncio.sleep(2)
    return exit_code, oom_killed


async def cancel_run(run_id: UUID, session: Session) -> bool:
    """Löscht den Job für run_id."""
    batch_api, _ = _get_apis()
    namespace = app_config.KUBERNETES_NAMESPACE

    def _mark_interrupted() -> None:
        run = session.get(PipelineRun, run_id)
        if run and run.status in (RunStatus.PENDING, RunStatus.RUNNING):
            run.status = RunStatus.INTERRUPTED
            run.finished_at = datetime.now(timezone.utc)
            session.add(run)
            session.commit()
        _cleanup_shared_pipeline_run(run_id)

    try:
        jobs = batch_api.list_namespaced_job(
            namespace=namespace,
            label_selector=f"{JOB_LABEL_RUN_ID}={run_id}",
        )
    except ApiException as e:
        logger.error("Job-Liste für Run %s fehlgeschlagen: %s", run_id, e, exc_info=True)
        return False

    job_names = [
        job.metadata.name for job in (jobs.items or []) if job.metadata and job.metadata.name
    ]

    if not job_names:
        logger.info(
            "Run %s: kein Job gefunden, vermutlich bereits beendet (z.B. durch TTL-Controller aufgeräumt)",
            run_id,
        )
        _mark_interrupted()
        return True

    for job_name in job_names:
        try:
            batch_api.delete_namespaced_job(
                name=job_name,
                namespace=namespace,
                propagation_policy="Background",
            )
        except ApiException as e:
            if e.status == 404:
                logger.info(
                    "Run %s: Job %s war beim Löschen bereits weg (Race mit TTL-Controller "
                    "oder parallelem Cancel-Call), behandle als bereits beendet",
                    run_id, job_name,
                )
                continue
            logger.error(
                "Job-Löschung für Run %s (Job %s) fehlgeschlagen: %s",
                run_id, job_name, e, exc_info=True,
            )
            return False

    _mark_interrupted()
    return True


async def check_container_health(run_id: UUID, session: Session) -> Dict[str, Any]:
    """Health-Check für laufenden Job."""
    batch_api, _ = _get_apis()
    namespace = app_config.KUBERNETES_NAMESPACE
    try:
        jobs = batch_api.list_namespaced_job(
            namespace=namespace,
            label_selector=f"{JOB_LABEL_RUN_ID}={run_id}",
        )
        if not jobs.items:
            return {"healthy": False, "reason": "Job nicht gefunden"}
        job = jobs.items[0]
        if job.status.succeeded and job.status.succeeded > 0:
            return {"healthy": True, "reason": "Job erfolgreich beendet"}
        if job.status.failed and job.status.failed > 0:
            return {"healthy": False, "reason": "Job fehlgeschlagen"}
        return {"healthy": True, "reason": "Job läuft"}
    except ApiException as e:
        return {"healthy": False, "reason": str(e)}


async def reconcile_zombie_jobs(session: Session) -> None:
    """Reconciliert Jobs mit DB (orphaned beenden, laufende ggf. re-attach)."""
    batch_api, _ = _get_apis()
    namespace = app_config.KUBERNETES_NAMESPACE
    seen_run_ids: Set[UUID] = set()
    try:
        jobs = batch_api.list_namespaced_job(
            namespace=namespace,
            label_selector=JOB_LABEL_RUN_ID,
        )
        for job in jobs.items or []:
            run_id_str = job.metadata.labels.get(JOB_LABEL_RUN_ID) if job.metadata and job.metadata.labels else None
            if not run_id_str:
                continue
            try:
                run_id = UUID(run_id_str)
            except ValueError:
                continue
            seen_run_ids.add(run_id)
            run = session.get(PipelineRun, run_id)
            if run is None:
                try:
                    batch_api.delete_namespaced_job(
                        name=job.metadata.name,
                        namespace=namespace,
                        propagation_policy="Background",
                    )
                    logger.info("Orphaned Job %s (Run %s) gelöscht", job.metadata.name, run_id)
                except ApiException:
                    pass
                _cleanup_shared_pipeline_run(run_id)
                continue
            if job.status.succeeded and job.status.succeeded > 0 and run.status == RunStatus.RUNNING:
                run.status = RunStatus.SUCCESS
                run.finished_at = datetime.now(timezone.utc)
                run.exit_code = 0
                session.add(run)
                session.commit()
                _cleanup_shared_pipeline_run(run_id)
            elif job.status.failed and job.status.failed > 0 and run.status == RunStatus.RUNNING:
                run.status = RunStatus.FAILED
                run.finished_at = datetime.now(timezone.utc)
                run.exit_code = -1
                session.add(run)
                session.commit()
                _cleanup_shared_pipeline_run(run_id)
    except Exception as e:
        logger.error("Zombie-Reconciliation Fehler: %s", e, exc_info=True)
        # Ohne vollständig durchlaufene Job-Liste wird unten nichts aufgelöst:
        # sonst räumt ein Fehler des API-Servers alle laufenden Runs ab.
        return

    # Ein Continue-Token heisst, die Antwort war nur eine Seite. Die fehlenden
    # Jobs stünden unten als "kein Job vorhanden" da — deshalb lieber nichts tun.
    if getattr(getattr(jobs, "metadata", None), "_continue", None):
        logger.warning(
            "Zombie-Reconciliation: Job-Liste unvollständig (Continue-Token) – "
            "RUNNING-Runs ohne Job bleiben unangetastet"
        )
    else:
        _resolve_running_runs_without_job(session, seen_run_ids)
    logger.info("Kubernetes Zombie-Reconciliation abgeschlossen")


def _resolve_running_runs_without_job(session: Session, seen_run_ids: Set[UUID]) -> int:
    """
    Schliesst offene Runs ab, zu denen es im Cluster keinen Job mehr gibt.

    Die Schleife darüber sieht nur noch existierende Jobs. Ein Run, dessen Job
    weg ist, bliebe damit für immer auf RUNNING — und das ist kein Randfall:
    der Job verschwindet nach seinem Ende durch den TTL-Controller
    (``KUBERNETES_JOB_TTL_SECONDS_AFTER_FINISHED``, Default 300 s), und der
    Graceful Shutdown löscht ihn sogar selbst. Wird der Orchestrator dabei per
    SIGKILL beendet, bevor er den Status schreiben konnte, ist genau diese
    Kombination erreicht: Job gelöscht, Run RUNNING.

    Aufgelöst wird nach INTERRUPTED, nicht nach SUCCESS/FAILED: der Cluster hat
    keine Information mehr über den Ausgang, und ein geratener Ausgang wäre
    schlechter als ein ehrliches "abgebrochen".

    PENDING zählt mit, und das war eine Lücke: Wird der Orchestrator zwischen dem
    Anlegen der Run-Zeile und dem Wechsel auf RUNNING abgeschossen, bleibt sie auf
    PENDING — dieselbe Ursache, nur einen Schritt früher, und bisher von niemandem
    aufgelöst. Solche Zeilen blieben für immer offen, liessen den Run in der UI
    ewig als ausstehend erscheinen und galten jeder Prüfung auf "läuft gerade was"
    als laufender Run.

    Sicher ist das, weil die Reconciliation beim Start läuft, bevor Scheduler
    und API eigene Runs starten (siehe ``app/startup.py``): jeder offene Run
    stammt aus einem früheren Prozess.

    Args:
        session: SQLModel Session
        seen_run_ids: Run-IDs, zu denen gerade ein Job im Cluster liegt

    Returns:
        Anzahl der aufgelösten Runs.
    """
    runs = session.exec(
        select(PipelineRun).where(
            PipelineRun.status.in_((RunStatus.PENDING, RunStatus.RUNNING))
        )
    ).all()
    stale = [run for run in runs if run.id not in seen_run_ids]
    if not stale:
        return 0
    finished_at = datetime.now(timezone.utc)
    for run in stale:
        run.status = RunStatus.INTERRUPTED
        run.finished_at = finished_at
        session.add(run)
    # IDs vor dem Commit einsammeln: danach sind die Objekte expired.
    resolved = [run.id for run in stale]
    try:
        session.commit()
    except Exception as e:
        session.rollback()
        logger.error("Zombie-Reconciliation: Status-Update fehlgeschlagen: %s", e)
        return 0
    for run_id in resolved:
        _cleanup_shared_pipeline_run(run_id)
    logger.warning(
        "Zombie-Reconciliation: %d offene(r) Run(s) ohne Job auf INTERRUPTED gesetzt "
        "(Job beendet und aufgeräumt, oder Orchestrator im Shutdown abgeschossen)",
        len(resolved),
    )
    return len(resolved)


async def graceful_shutdown(session: Session) -> None:
    """
    Beendet alle laufenden Runs (Jobs löschen, DB auf INTERRUPTED/WARNING).

    Das Gesamtbudget ist ``GRACEFUL_SHUTDOWN_TIMEOUT``; es muss unter der
    ``terminationGracePeriodSeconds`` des Deployments liegen, sonst kommt
    SIGKILL mitten hinein. Deshalb laufen die Runs parallel und nicht
    nacheinander: pro Run sind zwei API-Calls fällig, und schon ein einziger
    nicht antwortender Call hätte sequenziell das Budget aller übrigen Runs
    aufgebraucht.

    Was im Budget nicht mehr geschafft wird, bleibt bewusst auf RUNNING —
    dieselbe Zusage wie im Docker-Pfad. Dahinter steht
    ``reconcile_zombie_jobs()`` beim nächsten Start, und zwar in beiden
    Richtungen: existiert der Job noch, wird sein tatsächlicher Ausgang
    fortgeschrieben; ist er weg, löst ``_resolve_running_runs_without_job()``
    den Run nach INTERRUPTED auf. Ein hier geratener Endstatus wäre schlechter,
    denn er würde den echten Ausgang eines noch laufenden Jobs verdecken — und
    er hülfe ohnehin nur, wenn dieser Code noch zum Schreiben kommt, also genau
    dann nicht, wenn SIGKILL ihn unterbricht.

    Das Verzeichnis im shared Volume räumt hier nichts mehr ab: ``rmtree`` über
    ein RWX-Volume ist blockierende I/O ohne Obergrenze und gehört nicht ins
    Budget. ``cleanup_orphaned_shared_pipeline_runs()`` erledigt das beim
    nächsten Start für jeden Run, der dann nicht mehr RUNNING ist.

    Args:
        session: SQLModel Session
    """
    logger.info("Graceful Shutdown (Kubernetes): Beende alle laufenden Runs...")
    runs = session.exec(select(PipelineRun).where(PipelineRun.status == RunStatus.RUNNING)).all()
    if not runs:
        logger.info("Graceful Shutdown (Kubernetes) abgeschlossen: keine laufenden Runs")
        return

    batch_api, _ = _get_apis()
    namespace = app_config.KUBERNETES_NAMESPACE
    budget = max(1, app_config.GRACEFUL_SHUTDOWN_TIMEOUT)
    # Der K8s-Client hat kein Default-Timeout: gegen einen nicht erreichbaren
    # API-Server blockiert ein Call unbegrenzt. Das Budget unten beendet nur das
    # Warten, nicht den Call — der Thread im Control-Pool bliebe belegt und
    # hielte am Ende den Prozess-Exit auf (ThreadPoolExecutor joint seine
    # Threads beim Interpreter-Exit). Deshalb zusätzlich ein Client-Timeout, das
    # so bemessen ist, dass beide Calls eines Runs ins Budget passen.
    # Ganzzahlig, weil der Client nur int und (connect, read)-Tupel auswertet
    # und einen float still verwirft — das urllib3-Timeout bliebe dann None.
    request_timeout = max(1, budget // SHUTDOWN_API_CALLS_PER_RUN)

    tasks = {
        run.id: asyncio.create_task(
            _delete_jobs_for_shutdown(batch_api, namespace, run.id, request_timeout),
            name=f"shutdown-delete-{run.id}",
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
            "Graceful Shutdown (Kubernetes): Budget von %ds erschöpft – %d von %d Runs "
            "nicht mehr abgeräumt. Sie bleiben auf RUNNING und werden bei der nächsten "
            "Zombie-Reconciliation aufgelöst.",
            budget, unfinished, len(runs),
        )
        for task in tasks.values():
            task.cancel()

    finished_at = datetime.now(timezone.utc)
    deleted = updated = 0
    for run in runs:
        task = tasks[run.id]
        if not task.done() or task.cancelled():
            continue
        if task.exception() is not None or not task.result():
            run.status = RunStatus.WARNING
        else:
            run.status = RunStatus.INTERRUPTED
            deleted += 1
        run.finished_at = finished_at
        session.add(run)
        updated += 1

    if updated:
        try:
            session.commit()
        except Exception as e:
            session.rollback()
            logger.error("Graceful Shutdown (Kubernetes): Status-Update fehlgeschlagen: %s", e)

    logger.info(
        "Graceful Shutdown (Kubernetes) abgeschlossen: %d von %d Runs beendet, %d als "
        "WARNING markiert (API-Fehler), %d ohne Status-Update (werden bei der nächsten "
        "Zombie-Reconciliation aufgeräumt)",
        deleted, len(runs), updated - deleted, len(runs) - updated,
    )


async def _delete_jobs_for_shutdown(
    batch_api: client.BatchV1Api,
    namespace: str,
    run_id: UUID,
    request_timeout: int,
) -> bool:
    """
    Löscht die Jobs eines Runs beim Shutdown.

    Läuft über den Control-Pool, weil die K8s-Client-Aufrufe synchron sind und
    sonst den Event-Loop während des Shutdowns blockieren würden.

    Args:
        batch_api: BatchV1Api-Client
        namespace: Namespace der Jobs
        run_id: Run-ID (Label-Selektor und Logging)
        request_timeout: Client-Timeout je API-Call in Sekunden

    Returns:
        True, wenn zu dem Run kein Job mehr im Cluster liegt (gelöscht oder
        schon weg); False, wenn die API nicht antwortete oder das Löschen
        fehlschlug.
    """
    try:
        jobs = await control_pool.run(
            lambda: batch_api.list_namespaced_job(
                namespace=namespace,
                label_selector=f"{JOB_LABEL_RUN_ID}={run_id}",
                _request_timeout=request_timeout,
            )
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Graceful Shutdown: Job-Liste für Run %s fehlgeschlagen: %s", run_id, e)
        return False

    job_names = [
        job.metadata.name for job in (jobs.items or []) if job.metadata and job.metadata.name
    ]
    if not job_names:
        # Antwort des API-Servers, nicht bloss eine Lücke im lokalen Tracking:
        # zu diesem Run läuft nichts mehr. Der Docker-Pfad markiert einen nicht
        # mehr getrackten Container dagegen als WARNING, weil er über dessen
        # Zustand nichts weiss.
        logger.info("Graceful Shutdown: Run %s hat keinen Job mehr", run_id)
        return True

    all_gone = True
    for job_name in job_names:
        try:
            await control_pool.run(
                lambda name=job_name: batch_api.delete_namespaced_job(
                    name=name,
                    namespace=namespace,
                    propagation_policy="Background",
                    _request_timeout=request_timeout,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Breit gefangen, nicht nur ApiException: ein abgelaufenes
            # Client-Timeout kommt als urllib3-Fehler durch.
            if isinstance(e, ApiException) and e.status == 404:
                continue  # Race mit TTL-Controller oder Cancel: schon weg
            logger.warning(
                "Graceful Shutdown: Job %s für Run %s nicht gelöscht: %s", job_name, run_id, e
            )
            all_gone = False
    return all_gone
