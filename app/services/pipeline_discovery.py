"""
Pipeline Discovery & Validation Module.

Dieses Modul scannt das Pipelines-Verzeichnis und erkennt verfügbare Pipelines:
- Pipeline-Name-Erkennung (Verzeichnisname)
- Pipeline-Validierung (main.py erforderlich)
- Metadaten-JSON-Erkennung (pipeline.json oder {pipeline_name}.json)
- Cache für Pipeline-Liste
"""

import json
import threading
from pathlib import Path
from typing import Dict, List, Optional, Any
from datetime import datetime, timezone
from app.core.config import config
from app.core.python_version import is_valid_python_version, sanitize_python_version


class PipelineMetadata:
    """
    Pipeline-Metadaten aus JSON-Datei.
    
    Enthält alle optionalen Metadaten-Felder aus pipeline.json oder
    {pipeline_name}.json. Alle Felder sind optional.
    """
    
    def __init__(
        self,
        cpu_hard_limit: Optional[float] = None,
        mem_hard_limit: Optional[str] = None,
        cpu_soft_limit: Optional[float] = None,
        mem_soft_limit: Optional[str] = None,
        timeout: Optional[int] = None,
        retry_attempts: Optional[int] = None,
        retry_strategy: Optional[Dict[str, Any]] = None,
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        enabled: bool = True,
        default_env: Optional[Dict[str, str]] = None,
        webhook_key: Optional[str] = None,
        python_version: Optional[str] = None,
        type: Optional[str] = None,
        schedule_cron: Optional[str] = None,
        schedule_interval_seconds: Optional[int] = None,
        schedule_start: Optional[str] = None,
        schedule_end: Optional[str] = None,
        run_once_at: Optional[str] = None,
        restart_on_crash: bool = False,
        restart_cooldown: int = 60,
        restart_interval: Optional[str] = None,
        max_instances: Optional[int] = None,
        downstream_triggers: Optional[List[Dict[str, Any]]] = None,
        encrypted_env: Optional[Dict[str, str]] = None,
        schedules: Optional[List[Dict[str, Any]]] = None,
        secrets: Optional[List[str]] = None,
        tmpfs_size: Optional[str] = None,
    ):
        """
        Initialisiert Pipeline-Metadaten.
        
        Args:
            cpu_hard_limit: CPU-Limit in Kernen (z.B. 1.0 = 1 Kern)
            mem_hard_limit: Memory-Limit (z.B. "512m", "1g")
            cpu_soft_limit: CPU-Soft-Limit für Monitoring (wird überwacht, keine Limitierung)
            mem_soft_limit: Memory-Soft-Limit für Monitoring (wird überwacht, keine Limitierung)
            timeout: Timeout in Sekunden (pipeline-spezifisch, überschreibt CONTAINER_TIMEOUT)
            retry_attempts: Retry-Versuche bei Fehlern (pipeline-spezifisch, überschreibt RETRY_ATTEMPTS)
            retry_strategy: Retry-Strategie (Dict mit "type" und weiteren Parametern)
                - type: "exponential_backoff", "fixed_delay", oder "custom_schedule"
                - Für exponential_backoff: "initial_delay" (Sekunden), "max_delay" (Sekunden), "multiplier" (Float)
                - Für fixed_delay: "delay" (Sekunden)
                - Für custom_schedule: "delays" (Liste von Sekunden)
            description: Beschreibung der Pipeline (wird in UI angezeigt)
            tags: Tags für Kategorisierung/Filterung in UI
            enabled: Pipeline aktiviert/deaktiviert (Standard: true)
            default_env: Pipeline-spezifische Default-Env-Vars (werden bei jedem Start gesetzt)
            webhook_key: Webhook-Schlüssel für externe Trigger (optional, None oder leer = Webhooks deaktiviert)
            python_version: Python-Version (z.B. "3.11", "3.12"). Fehlt: DEFAULT_PYTHON_VERSION wird genutzt.
            type: "script" (Default) oder "notebook". Bei "notebook" muss main.ipynb existieren.
            schedule_cron: Optionale 5-Teile-Cron-Expression (z.B. "0 9 * * *"). Entweder dies oder schedule_interval_seconds.
            schedule_interval_seconds: Optionales Intervall in Sekunden. Entweder dies oder schedule_cron.
            schedule_start: Optionales ISO-Datum/Zeit – Start des Zeitraums, in dem der Schedule läuft.
            schedule_end: Optionales ISO-Datum/Zeit – Ende des Zeitraums.
            run_once_at: Optionales ISO-Datum/Zeit – Pipeline einmalig zu diesem Zeitpunkt ausführen.
            restart_on_crash: Bei Crash (FAILED) Pipeline automatisch neu starten (Dauerläufer).
            restart_cooldown: Sekunden zwischen Stop und Restart (Dauerläufer).
            restart_interval: Regelmäßiger Neustart – Cron (z.B. "0 3 * * *") oder Intervall in Sekunden.
            max_instances: Maximale Anzahl gleichzeitiger Runs dieser Pipeline (None = nur globales Limit).
            downstream_triggers: Liste von Downstream-Triggern (pipeline, on_success, on_failure).
            encrypted_env: Verschluesselte Env-Vars (Key -> Ciphertext); Nutzer traegt Ciphertext manuell in pipeline.json ein.
            schedules: Optionale Liste von Run-Konfigurationen (id, schedule_cron/schedule_interval_seconds, default_env, encrypted_env pro Eintrag). Wenn gesetzt, nur diese Runs; Top-Level-Schedule wird ignoriert.
            secrets: Liste von Secret-Keys aus dem globalen DB-Secrets-Store, auf die diese Pipeline zugreifen darf.
                Nur diese namentlich freigegebenen Secrets werden zur Laufzeit in die Env-Vars injiziert (Least-Privilege;
                verhindert, dass jede Pipeline standardmäßig alle jemals gespeicherten Secrets sieht).
        """
        self.cpu_hard_limit = cpu_hard_limit
        self.mem_hard_limit = mem_hard_limit
        self.cpu_soft_limit = cpu_soft_limit
        self.mem_soft_limit = mem_soft_limit
        self.timeout = timeout
        self.retry_attempts = retry_attempts
        self.retry_strategy = retry_strategy
        self.description = description
        self.tags = tags or []
        self.enabled = enabled
        self.default_env = (
            {str(k): str(v) for k, v in default_env.items() if isinstance(k, str) and k.strip() and isinstance(v, str)}
            if default_env
            else {}
        )
        # Normalize empty strings to None (webhooks disabled)
        self.webhook_key = webhook_key if webhook_key and webhook_key.strip() else None
        # Nur validierte Versionsangaben übernehmen: der Wert wird als `uv --python`
        # an Subprozesse übergeben, und uv führt dort angegebene Pfade aus
        # (siehe app.core.python_version). Ungültige Werte fallen still auf None
        # zurück -> DEFAULT_PYTHON_VERSION; die operator-sichtbare Warnung kommt
        # aus _load_pipeline_metadata, das den Pipeline-Namen kennt.
        self.python_version = python_version if is_valid_python_version(python_version) else None
        self.type = (type or "script").strip().lower() if type else "script"
        if self.type not in ("script", "notebook"):
            self.type = "script"
        self.schedule_cron = schedule_cron.strip() if isinstance(schedule_cron, str) and schedule_cron.strip() else None
        self.schedule_interval_seconds = schedule_interval_seconds if isinstance(schedule_interval_seconds, int) and schedule_interval_seconds > 0 else None
        self.schedule_start = schedule_start.strip() if isinstance(schedule_start, str) and schedule_start.strip() else None
        self.schedule_end = schedule_end.strip() if isinstance(schedule_end, str) and schedule_end.strip() else None
        self.run_once_at = run_once_at.strip() if isinstance(run_once_at, str) and run_once_at.strip() else None
        self.restart_on_crash = bool(restart_on_crash)
        self.restart_cooldown = int(restart_cooldown) if restart_cooldown is not None and int(restart_cooldown) >= 0 else 60
        if isinstance(restart_interval, str) and restart_interval.strip():
            self.restart_interval = restart_interval.strip()
        else:
            self.restart_interval = None
        self.max_instances = (
            int(max_instances) if max_instances is not None and int(max_instances) > 0 else None
        )
        self.downstream_triggers = self._normalize_downstream_triggers(downstream_triggers or [])
        self.encrypted_env = self._normalize_encrypted_env(encrypted_env)
        self.schedules = self._normalize_schedules(schedules) if schedules else []
        self.secrets = self._normalize_secrets(secrets)
        self.tmpfs_size = (
            str(tmpfs_size).strip()
            if isinstance(tmpfs_size, str) and tmpfs_size.strip()
            else None
        )
        self._validate_webhook_keys_no_duplicates()

    @staticmethod
    def _normalize_schedules(raw: Optional[List[Any]]) -> List[Dict[str, Any]]:
        """Normalisiert schedules-Array aus JSON: Liste von Dicts mit id, schedule_cron oder schedule_interval_seconds, optional default_env/encrypted_env."""
        if not raw or not isinstance(raw, list):
            return []
        result: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            sid = item.get("id")
            if not sid or not str(sid).strip():
                continue
            cron = item.get("schedule_cron")
            if cron == "" or cron is None:
                cron = None
            else:
                cron = str(cron).strip() or None
            interval = item.get("schedule_interval_seconds")
            if interval is not None:
                try:
                    interval = int(interval)
                except (TypeError, ValueError):
                    interval = None
            if cron and interval is not None:
                interval = None
            if not cron and interval is None:
                continue
            start_s = item.get("schedule_start")
            if start_s == "" or start_s is None:
                start_s = None
            else:
                start_s = str(start_s).strip() or None
            end_s = item.get("schedule_end")
            if end_s == "" or end_s is None:
                end_s = None
            else:
                end_s = str(end_s).strip() or None
            default_env = item.get("default_env")
            if default_env is not None and isinstance(default_env, dict):
                default_env = {str(k): str(v) for k, v in default_env.items() if isinstance(k, str) and k.strip() and isinstance(v, str)}
            else:
                default_env = {}
            enc_raw = item.get("encrypted_env")
            enc_env = PipelineMetadata._normalize_encrypted_env(enc_raw if isinstance(enc_raw, dict) else None)
            enabled = item.get("enabled", True)
            if not isinstance(enabled, bool):
                enabled = bool(enabled)
            # Optionale pro-Schedule-Overrides: CPU, Memory, Timeout, Retry
            cpu_hard = item.get("cpu_hard_limit")
            cpu_hard_limit = float(cpu_hard) if cpu_hard is not None and isinstance(cpu_hard, (int, float)) else None
            mem_hard = item.get("mem_hard_limit")
            mem_hard_limit = str(mem_hard).strip() if mem_hard is not None and str(mem_hard).strip() else None
            cpu_soft = item.get("cpu_soft_limit")
            cpu_soft_limit = float(cpu_soft) if cpu_soft is not None and isinstance(cpu_soft, (int, float)) else None
            mem_soft = item.get("mem_soft_limit")
            mem_soft_limit = str(mem_soft).strip() if mem_soft is not None and str(mem_soft).strip() else None
            tmpfs_raw = item.get("tmpfs_size")
            tmpfs_size_schedule = (
                str(tmpfs_raw).strip()
                if isinstance(tmpfs_raw, str) and tmpfs_raw.strip()
                else None
            )
            timeout_val = item.get("timeout")
            if timeout_val is not None:
                try:
                    timeout_schedule = int(timeout_val)
                except (TypeError, ValueError):
                    timeout_schedule = None
            else:
                timeout_schedule = None
            retry_val = item.get("retry_attempts")
            if retry_val is not None:
                try:
                    retry_attempts_schedule = int(retry_val)
                except (TypeError, ValueError):
                    retry_attempts_schedule = None
            else:
                retry_attempts_schedule = None
            retry_strategy_raw = item.get("retry_strategy")
            retry_strategy_schedule = retry_strategy_raw if isinstance(retry_strategy_raw, dict) else None
            # Optionaler Webhook-Schlüssel pro Schedule (leer/None = nicht setzen)
            wk = item.get("webhook_key")
            if wk is not None and isinstance(wk, str) and str(wk).strip():
                webhook_key_schedule = str(wk).strip()
            else:
                webhook_key_schedule = None
            entry: Dict[str, Any] = {
                "id": str(sid).strip(),
                "schedule_cron": cron,
                "schedule_interval_seconds": interval,
                "schedule_start": start_s,
                "schedule_end": end_s,
                "default_env": default_env,
                "encrypted_env": enc_env,
                "enabled": enabled,
                "cpu_hard_limit": cpu_hard_limit,
                "mem_hard_limit": mem_hard_limit,
                "cpu_soft_limit": cpu_soft_limit,
                "mem_soft_limit": mem_soft_limit,
                "tmpfs_size": tmpfs_size_schedule,
                "timeout": timeout_schedule,
                "retry_attempts": retry_attempts_schedule,
                "retry_strategy": retry_strategy_schedule,
            }
            if webhook_key_schedule is not None:
                entry["webhook_key"] = webhook_key_schedule
            result.append(entry)
        return result

    def _validate_webhook_keys_no_duplicates(self) -> None:
        """
        Strikte Prüfung: webhook_key darf weder auf Pipeline-Ebene noch in Schedules
        doppelt vorkommen. Bei Duplikat wird ValueError erhoben.
        """
        seen: set = set()
        if self.webhook_key:
            seen.add(self.webhook_key)
        for s in self.schedules:
            wk = s.get("webhook_key") if isinstance(s, dict) else None
            if wk and isinstance(wk, str) and wk.strip():
                if wk in seen:
                    raise ValueError(
                        f"Duplicate webhook_key: webhook_key darf pro Pipeline nur einmal "
                        f"vorkommen (Pipeline-Level und in schedules). Duplikat: {wk!r}"
                    )
                seen.add(wk)

    @staticmethod
    def _normalize_downstream_triggers(raw: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Validiert und normalisiert downstream_triggers aus JSON."""
        result: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            pipeline = item.get("pipeline")
            if not pipeline or not str(pipeline).strip():
                continue
            on_success = item.get("on_success", True)
            on_failure = item.get("on_failure", False)
            rcid = item.get("run_config_id")
            run_config_id = str(rcid).strip() if rcid and str(rcid).strip() else None
            result.append({
                "pipeline": str(pipeline).strip(),
                "on_success": bool(on_success),
                "on_failure": bool(on_failure),
                "run_config_id": run_config_id,
            })
        return result

    @staticmethod
    def _normalize_encrypted_env(raw: Optional[Dict[str, Any]]) -> Dict[str, str]:
        """Normalisiert encrypted_env aus JSON: nur Dict mit String-Keys und String-Values (Ciphertext)."""
        if not raw or not isinstance(raw, dict):
            return {}
        result: Dict[str, str] = {}
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, str) and k.strip():
                result[k.strip()] = v
        return result

    @staticmethod
    def _normalize_secrets(raw: Optional[List[Any]]) -> List[str]:
        """Normalisiert secrets-Array aus JSON: Liste von Secret-Keys (Strings), die diese Pipeline nutzen darf."""
        if not raw or not isinstance(raw, list):
            return []
        result: List[str] = []
        for key in raw:
            if isinstance(key, str) and key.strip() and key.strip() not in result:
                result.append(key.strip())
        return result

    def to_dict(self) -> Dict[str, Any]:
        """
        Konvertiert Metadaten zu Dictionary.
        
        Returns:
            Dictionary mit allen gesetzten Metadaten-Feldern
        """
        result: Dict[str, Any] = {}
        if self.cpu_hard_limit is not None:
            result["cpu_hard_limit"] = self.cpu_hard_limit
        if self.mem_hard_limit is not None:
            result["mem_hard_limit"] = self.mem_hard_limit
        if self.cpu_soft_limit is not None:
            result["cpu_soft_limit"] = self.cpu_soft_limit
        if self.mem_soft_limit is not None:
            result["mem_soft_limit"] = self.mem_soft_limit
        if self.tmpfs_size is not None:
            result["tmpfs_size"] = self.tmpfs_size
        if self.timeout is not None:
            result["timeout"] = self.timeout
        if self.retry_attempts is not None:
            result["retry_attempts"] = self.retry_attempts
        if self.retry_strategy is not None:
            result["retry_strategy"] = self.retry_strategy
        if self.description is not None:
            result["description"] = self.description
        if self.tags:
            result["tags"] = self.tags
        if not self.enabled:
            result["enabled"] = self.enabled
        if self.default_env:
            result["default_env"] = self.default_env
        # Only include webhook_key if it's set and non-empty
        if self.webhook_key:
            result["webhook_key"] = self.webhook_key
        if self.python_version:
            result["python_version"] = self.python_version
        if self.type != "script":
            result["type"] = self.type
        if self.schedule_cron:
            result["schedule_cron"] = self.schedule_cron
        if self.schedule_interval_seconds is not None:
            result["schedule_interval_seconds"] = self.schedule_interval_seconds
        if self.schedule_start:
            result["schedule_start"] = self.schedule_start
        if self.schedule_end:
            result["schedule_end"] = self.schedule_end
        if self.run_once_at:
            result["run_once_at"] = self.run_once_at
        if self.restart_on_crash:
            result["restart_on_crash"] = self.restart_on_crash
        if self.restart_cooldown != 60:
            result["restart_cooldown"] = self.restart_cooldown
        if self.restart_interval:
            result["restart_interval"] = self.restart_interval
        if self.max_instances is not None:
            result["max_instances"] = self.max_instances
        if self.downstream_triggers:
            result["downstream_triggers"] = self.downstream_triggers
        if self.encrypted_env:
            result["encrypted_env"] = self.encrypted_env
        if self.schedules:
            result["schedules"] = self.schedules
        if self.secrets:
            result["secrets"] = self.secrets
        return result


class DiscoveredPipeline:
    """
    Entdeckte Pipeline mit Metadaten.
    
    Repräsentiert eine Pipeline, die im Pipelines-Verzeichnis gefunden wurde,
    inklusive Validierung und Metadaten.
    """
    
    def __init__(
        self,
        name: str,
        path: Path,
        has_requirements: bool,
        metadata: Optional[PipelineMetadata] = None
    ):
        """
        Initialisiert eine entdeckte Pipeline.
        
        Args:
            name: Pipeline-Name (Verzeichnisname)
            path: Pfad zum Pipeline-Verzeichnis
            has_requirements: Ob requirements.txt vorhanden ist
            metadata: Optionale Metadaten aus JSON-Datei
        """
        self.name = name
        self.path = path
        self.has_requirements = has_requirements
        self.metadata = metadata or PipelineMetadata()
    
    def is_enabled(self) -> bool:
        """
        Prüft ob Pipeline aktiviert ist.
        
        Returns:
            True wenn Pipeline aktiviert ist, sonst False
        """
        return self.metadata.enabled
    
    def get_timeout(self) -> Optional[int]:
        """
        Gibt pipeline-spezifisches Timeout zurück.
        
        Returns:
            Timeout in Sekunden (None = unbegrenzt) oder None wenn nicht gesetzt.
            timeout: 0 bedeutet explizit unbegrenzt (für Dauerläufer).
        """
        t = self.metadata.timeout
        if t == 0:
            return None
        return t
    
    def get_retry_attempts(self) -> Optional[int]:
        """
        Gibt pipeline-spezifische Retry-Attempts zurück.
        
        Returns:
            Anzahl Retry-Versuche oder None wenn nicht gesetzt
        """
        return self.metadata.retry_attempts
    
    def get_python_version(self) -> str:
        """
        Gibt die Python-Version für diese Pipeline zurück.
        
        Returns:
            Python-Version (z.B. "3.11", "3.12"). Nutzt DEFAULT_PYTHON_VERSION, wenn
            python_version in pipeline.json fehlt.
        """
        return self.metadata.python_version or config.DEFAULT_PYTHON_VERSION
    
    def get_entry_type(self) -> str:
        """
        Gibt den Einstiegstyp der Pipeline zurück (script | notebook).
        
        Returns:
            "script" wenn main.py, "notebook" wenn main.ipynb (type in pipeline.json).
        """
        return self.metadata.type


# Cache für Pipeline-Liste
_pipeline_cache: Optional[List[DiscoveredPipeline]] = None
_cache_timestamp: Optional[datetime] = None
_cache_lock = threading.Lock()  # Schützt _pipeline_cache und _cache_timestamp vor parallelen Zugriffen


def discover_pipelines(force_refresh: bool = False) -> List[DiscoveredPipeline]:
    """
    Scannt das Pipelines-Verzeichnis und erkennt verfügbare Pipelines.
    
    Pipelines werden automatisch erkannt basierend auf:
    - Verzeichnisstruktur: Jede Pipeline in eigenem Unterverzeichnis
    - Pipeline-Name: Entspricht dem Verzeichnisnamen
    - Validierung: Pipeline muss main.py enthalten, sonst wird sie ignoriert
    - Metadaten: Optionale pipeline.json oder {pipeline_name}.json werden erkannt
    
    Args:
        force_refresh: Wenn True, Cache wird ignoriert und neu gescannt
    
    Returns:
        Liste aller entdeckten und validierten Pipelines
    
    Raises:
        FileNotFoundError: Wenn PIPELINES_DIR nicht existiert
        PermissionError: Wenn kein Zugriff auf PIPELINES_DIR
    """
    global _pipeline_cache, _cache_timestamp

    # Cache verwenden wenn vorhanden, nicht erzwungen und TTL nicht abgelaufen
    with _cache_lock:
        if not force_refresh and _pipeline_cache is not None and _cache_timestamp is not None:
            ttl = config.PIPELINE_CACHE_TTL_SECONDS
            if ttl > 0:
                elapsed = (datetime.now(timezone.utc) - _cache_timestamp).total_seconds()
                if elapsed < ttl:
                    return _pipeline_cache
    
    pipelines_dir = config.PIPELINES_DIR
    subdir = (config.PIPELINES_SUBDIR or "").strip().strip("/")
    scan_dir = (pipelines_dir / subdir) if subdir else pipelines_dir

    # Verzeichnis prüfen
    if not pipelines_dir.exists():
        raise FileNotFoundError(
            f"Pipelines-Verzeichnis existiert nicht: {pipelines_dir}"
        )

    if not pipelines_dir.is_dir():
        raise ValueError(
            f"Pipelines-Pfad ist kein Verzeichnis: {pipelines_dir}"
        )

    # Defense in depth: PIPELINES_SUBDIR kann ".."-Segmente enthalten (z. B. wenn die
    # API-Validierung umgangen wurde oder direkt per Env gesetzt ist). scan_dir muss
    # innerhalb von pipelines_dir bleiben, sonst könnten beliebige Verzeichnisse
    # außerhalb der Sandbox gescannt werden (Path Traversal).
    if subdir:
        resolved_pipelines_dir = pipelines_dir.resolve()
        resolved_scan_dir = scan_dir.resolve()
        if resolved_scan_dir != resolved_pipelines_dir and resolved_pipelines_dir not in resolved_scan_dir.parents:
            import logging
            logging.getLogger(__name__).error(
                f"PIPELINES_SUBDIR '{subdir}' resolviert außerhalb von PIPELINES_DIR "
                f"({resolved_scan_dir} ist kein Nachfahre von {resolved_pipelines_dir}). "
                "Scan wird verweigert."
            )
            return []
        scan_dir = resolved_scan_dir

    if not scan_dir.exists() or not scan_dir.is_dir():
        return []
    
    discovered: List[DiscoveredPipeline] = []
    
    # Alle Unterverzeichnisse im Scan-Verzeichnis (Repo-Root oder PIPELINES_SUBDIR) scannen
    for item in scan_dir.iterdir():
        # Nur Verzeichnisse berücksichtigen (ignoriere Dateien)
        if not item.is_dir():
            continue
        
        # Versteckte Verzeichnisse ignorieren (z.B. .git)
        if item.name.startswith("."):
            continue
        
        pipeline_name = item.name
        # Metadaten zuerst laden (für type script | notebook)
        metadata = _load_pipeline_metadata(item, pipeline_name)
        meta = metadata or PipelineMetadata()
        is_notebook = meta.type == "notebook"
        
        if is_notebook:
            # Notebook: nur main.ipynb erlaubt
            main_ipynb_path = item / "main.ipynb"
            if not main_ipynb_path.exists() or not main_ipynb_path.is_file():
                continue
        else:
            # Script (Default): main.py erforderlich
            main_py_path = item / "main.py"
            if not main_py_path.exists() or not main_py_path.is_file():
                continue
        
        # Prüfe ob requirements.txt vorhanden ist
        requirements_path = item / "requirements.txt"
        has_requirements = requirements_path.exists() and requirements_path.is_file()
        
        # Pipeline zur Liste hinzufügen
        pipeline = DiscoveredPipeline(
            name=pipeline_name,
            path=item,
            has_requirements=has_requirements,
            metadata=meta
        )
        discovered.append(pipeline)
    
    # Cache aktualisieren
    with _cache_lock:
        _pipeline_cache = discovered
        _cache_timestamp = datetime.now(timezone.utc)

    return discovered


def _load_pipeline_metadata(
    pipeline_dir: Path,
    pipeline_name: str
) -> Optional[PipelineMetadata]:
    """
    Lädt Pipeline-Metadaten aus JSON-Datei.
    
    Sucht nach pipeline.json oder {pipeline_name}.json im Pipeline-Verzeichnis.
    pipeline.json hat Vorrang vor {pipeline_name}.json.
    
    Args:
        pipeline_dir: Pfad zum Pipeline-Verzeichnis
        pipeline_name: Name der Pipeline (für {pipeline_name}.json)
    
    Returns:
        PipelineMetadata-Objekt oder None wenn keine Metadaten gefunden wurden
    
    Raises:
        json.JSONDecodeError: Wenn JSON-Datei ungültig ist (wird geloggt und None zurückgegeben)
    """
    # Zuerst nach pipeline.json suchen
    metadata_path = pipeline_dir / "pipeline.json"
    
    # Falls nicht vorhanden, nach {pipeline_name}.json suchen
    if not metadata_path.exists():
        metadata_path = pipeline_dir / f"{pipeline_name}.json"
    
    # Wenn keine Metadaten-Datei gefunden, None zurückgeben
    if not metadata_path.exists() or not metadata_path.is_file():
        return None
    
    # Für Notebook-Typ brauchen wir die Metadaten (type) vor der Validierung
    try:
        # JSON-Datei laden
        with open(metadata_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        # Metadaten-Objekt erstellen
        # Normalize webhook_key: empty string or null becomes None
        webhook_key = data.get("webhook_key")
        if webhook_key == "" or webhook_key is None:
            webhook_key = None
        else:
            webhook_key = str(webhook_key).strip()
            if not webhook_key:
                webhook_key = None
        
        # Normalize python_version: leer, null oder unzulässig -> None (dann
        # DEFAULT_PYTHON_VERSION). Unzulässig heisst alles ausserhalb des Musters
        # aus app.core.python_version – insbesondere Pfade, die uv als Interpreter
        # ausführen würde, und führende "-" (Argument-Injection).
        python_version = sanitize_python_version(
            data.get("python_version"), source=f"pipeline '{pipeline_name}'"
        )
        
        # Normalize type: "script" | "notebook", default "script"
        pipeline_type = data.get("type")
        if pipeline_type == "" or pipeline_type is None:
            pipeline_type = "script"
        else:
            pipeline_type = str(pipeline_type).strip().lower()
            if pipeline_type not in ("script", "notebook"):
                pipeline_type = "script"
        
        # Schedule: prefer schedule_cron over schedule_interval_seconds if both set
        schedule_cron = data.get("schedule_cron")
        if schedule_cron == "" or schedule_cron is None:
            schedule_cron = None
        else:
            schedule_cron = str(schedule_cron).strip() or None
        schedule_interval_seconds = data.get("schedule_interval_seconds")
        if schedule_interval_seconds is not None:
            try:
                schedule_interval_seconds = int(schedule_interval_seconds)
            except (TypeError, ValueError):
                schedule_interval_seconds = None
        if schedule_cron and schedule_interval_seconds is not None:
            schedule_interval_seconds = None  # prefer cron per docs
        schedule_start = data.get("schedule_start")
        if schedule_start == "" or schedule_start is None:
            schedule_start = None
        else:
            schedule_start = str(schedule_start).strip() or None
        schedule_end = data.get("schedule_end")
        if schedule_end == "" or schedule_end is None:
            schedule_end = None
        else:
            schedule_end = str(schedule_end).strip() or None
        run_once_at = data.get("run_once_at")
        if run_once_at == "" or run_once_at is None:
            run_once_at = None
        else:
            run_once_at = str(run_once_at).strip() or None
        restart_on_crash = data.get("restart_on_crash", False)
        restart_cooldown = data.get("restart_cooldown", 60)
        try:
            restart_cooldown = int(restart_cooldown) if restart_cooldown is not None else 60
        except (TypeError, ValueError):
            restart_cooldown = 60
        restart_interval = data.get("restart_interval")
        if restart_interval == "" or restart_interval is None:
            restart_interval = None
        else:
            restart_interval = str(restart_interval).strip() or None
        max_instances = data.get("max_instances")
        if max_instances is not None:
            try:
                max_instances = int(max_instances) if int(max_instances) > 0 else None
            except (TypeError, ValueError):
                max_instances = None
        else:
            max_instances = None

        downstream_triggers_raw = data.get("downstream_triggers")
        if downstream_triggers_raw is not None and isinstance(downstream_triggers_raw, list):
            downstream_triggers = PipelineMetadata._normalize_downstream_triggers(downstream_triggers_raw)
        else:
            downstream_triggers = []

        encrypted_env_raw = data.get("encrypted_env")
        encrypted_env = PipelineMetadata._normalize_encrypted_env(
            encrypted_env_raw if isinstance(encrypted_env_raw, dict) else None
        )
        schedules_raw = data.get("schedules")
        schedules = PipelineMetadata._normalize_schedules(
            schedules_raw if isinstance(schedules_raw, list) else None
        )
        secrets_raw = data.get("secrets")
        secrets = PipelineMetadata._normalize_secrets(
            secrets_raw if isinstance(secrets_raw, list) else None
        )

        metadata = PipelineMetadata(
            cpu_hard_limit=data.get("cpu_hard_limit"),
            mem_hard_limit=data.get("mem_hard_limit"),
            cpu_soft_limit=data.get("cpu_soft_limit"),
            mem_soft_limit=data.get("mem_soft_limit"),
            timeout=data.get("timeout"),
            retry_attempts=data.get("retry_attempts"),
            retry_strategy=data.get("retry_strategy"),
            description=data.get("description"),
            tags=data.get("tags"),
            enabled=data.get("enabled", True),  # Standard: true
            default_env=data.get("default_env", {}),
            webhook_key=webhook_key,
            python_version=python_version,
            type=pipeline_type,
            schedule_cron=schedule_cron,
            schedule_interval_seconds=schedule_interval_seconds,
            schedule_start=schedule_start,
            schedule_end=schedule_end,
            run_once_at=run_once_at,
            restart_on_crash=restart_on_crash,
            restart_cooldown=restart_cooldown,
            restart_interval=restart_interval,
            max_instances=max_instances,
            downstream_triggers=downstream_triggers,
            encrypted_env=encrypted_env if encrypted_env else None,
            schedules=schedules if schedules else None,
            secrets=secrets if secrets else None,
            tmpfs_size=data.get("tmpfs_size"),
        )

        return metadata
    
    except json.JSONDecodeError as e:
        # Ungültige JSON-Datei: Fehler loggen, aber Pipeline nicht ignorieren
        # (Pipeline kann auch ohne Metadaten funktionieren)
        import logging
        logger = logging.getLogger(__name__)
        logger.warning(
            f"Ungültige JSON-Datei für Pipeline {pipeline_name}: {metadata_path}. "
            f"Fehler: {e}. Pipeline wird ohne Metadaten geladen."
        )
        return None
    
    except Exception as e:
        # Andere Fehler (z.B. PermissionError): Loggen und None zurückgeben
        import logging
        logger = logging.getLogger(__name__)
        logger.error(
            f"Fehler beim Laden der Metadaten für Pipeline {pipeline_name}: {metadata_path}. "
            f"Fehler: {e}. Pipeline wird ohne Metadaten geladen."
        )
        return None


def get_pipeline(name: str) -> Optional[DiscoveredPipeline]:
    """
    Gibt eine spezifische Pipeline nach Name zurück.
    
    Args:
        name: Pipeline-Name (Verzeichnisname)
    
    Returns:
        DiscoveredPipeline-Objekt oder None wenn Pipeline nicht gefunden wurde
    """
    pipelines = discover_pipelines()
    for pipeline in pipelines:
        if pipeline.name == name:
            return pipeline
    return None


def invalidate_cache() -> None:
    """
    Invalidiert den Pipeline-Cache.
    
    Wird nach Git-Sync aufgerufen, um sicherzustellen, dass neue oder
    geänderte Pipelines erkannt werden.
    """
    with _cache_lock:
        global _pipeline_cache, _cache_timestamp
        _pipeline_cache = None
        _cache_timestamp = None


def set_pipeline_webhook_key(name: str, webhook_key: Optional[str]) -> None:
    """
    Setzt oder entfernt den Webhook-Schlüssel einer Pipeline durch Aktualisierung der pipeline.json.
    
    Aktualisiert das `webhook_key` Feld in pipeline.json oder {pipeline_name}.json.
    Die Datei wird atomar geschrieben (mit temporärer Datei) um Race-Conditions zu vermeiden.
    
    Args:
        name: Pipeline-Name
        webhook_key: Webhook-Schlüssel (None oder leer = Webhooks deaktivieren)
    
    Raises:
        ValueError: Wenn Pipeline nicht gefunden wurde
        IOError: Wenn Datei nicht geschrieben werden kann
    """
    # Pipeline finden
    pipeline = get_pipeline(name)
    if pipeline is None:
        raise ValueError(f"Pipeline nicht gefunden: {name}")
    
    pipeline_dir = pipeline.path
    
    # Metadaten-Datei finden (pipeline.json oder {pipeline_name}.json)
    metadata_path = pipeline_dir / "pipeline.json"
    if not metadata_path.exists():
        metadata_path = pipeline_dir / f"{name}.json"
    
    # Wenn keine Metadaten-Datei existiert, erstelle eine
    if not metadata_path.exists():
        # Neue pipeline.json erstellen
        metadata_path = pipeline_dir / "pipeline.json"
        data = {}
    else:
        # Bestehende Datei laden
        try:
            with open(metadata_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError as e:
            raise IOError(f"Ungültige JSON-Datei: {metadata_path}. Fehler: {e}")
        except Exception as e:
            raise IOError(f"Fehler beim Lesen der Metadaten-Datei: {e}")
    
    # webhook_key normalisieren: None oder leerer String = entfernen
    if webhook_key is None or (isinstance(webhook_key, str) and webhook_key.strip() == ""):
        # Webhook-Schlüssel entfernen (Webhooks deaktivieren)
        data.pop("webhook_key", None)
    else:
        # Webhook-Schlüssel setzen (Webhooks aktivieren)
        data["webhook_key"] = str(webhook_key).strip()
    
    # Atomar schreiben (mit temporärer Datei)
    temp_path = metadata_path.with_suffix(metadata_path.suffix + ".tmp")
    
    try:
        # In temporäre Datei schreiben
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        
        # Atomar umbenennen (ersetzt Original-Datei)
        temp_path.replace(metadata_path)
        
        # Cache invalidieren, damit Änderung sofort sichtbar ist
        invalidate_cache()
        
    except Exception as e:
        # Temporäre Datei aufräumen bei Fehler
        if temp_path.exists():
            try:
                temp_path.unlink()
            except Exception:
                pass
        raise IOError(f"Fehler beim Schreiben der Metadaten-Datei: {e}") from e


def get_cache_info() -> Dict[str, Any]:
    """
    Gibt Informationen über den Pipeline-Cache zurück.
    
    Returns:
        Dictionary mit Cache-Status (timestamp, pipeline_count)
    """
    return {
        "timestamp": _cache_timestamp.isoformat() if _cache_timestamp else None,
        "pipeline_count": len(_pipeline_cache) if _pipeline_cache else 0,
        "cached": _pipeline_cache is not None
    }


def set_pipeline_enabled(name: str, enabled: bool) -> None:
    """
    Aktiviert oder deaktiviert eine Pipeline durch Aktualisierung der pipeline.json.
    
    Aktualisiert das `enabled` Feld in pipeline.json oder {pipeline_name}.json.
    Die Datei wird atomar geschrieben (mit temporärer Datei) um Race-Conditions zu vermeiden.
    
    Args:
        name: Pipeline-Name
        enabled: True um Pipeline zu aktivieren, False um zu deaktivieren
    
    Raises:
        ValueError: Wenn Pipeline nicht gefunden wurde
        IOError: Wenn Datei nicht geschrieben werden kann
    """
    # Pipeline finden
    pipeline = get_pipeline(name)
    if pipeline is None:
        raise ValueError(f"Pipeline nicht gefunden: {name}")
    
    pipeline_dir = pipeline.path
    
    # Metadaten-Datei finden (pipeline.json oder {pipeline_name}.json)
    metadata_path = pipeline_dir / "pipeline.json"
    if not metadata_path.exists():
        metadata_path = pipeline_dir / f"{name}.json"
    
    # Wenn keine Metadaten-Datei existiert, erstelle eine
    if not metadata_path.exists():
        # Neue pipeline.json erstellen
        metadata_path = pipeline_dir / "pipeline.json"
        data = {"enabled": enabled}
    else:
        # Bestehende Datei laden
        try:
            with open(metadata_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError as e:
            raise IOError(f"Ungültige JSON-Datei: {metadata_path}. Fehler: {e}")
        except Exception as e:
            raise IOError(f"Fehler beim Lesen der Metadaten-Datei: {e}")
    
    # enabled-Feld aktualisieren
    data["enabled"] = enabled
    
    # Atomar schreiben (mit temporärer Datei)
    temp_path = metadata_path.with_suffix(metadata_path.suffix + ".tmp")
    
    try:
        # In temporäre Datei schreiben
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        
        # Atomar umbenennen (ersetzt Original-Datei)
        temp_path.replace(metadata_path)
        
        # Cache invalidieren, damit Änderung sofort sichtbar ist
        invalidate_cache()
        
    except Exception as e:
        # Temporäre Datei aufräumen bei Fehler
        if temp_path.exists():
            try:
                temp_path.unlink()
            except Exception:
                pass
        raise IOError(f"Fehler beim Schreiben der Metadaten-Datei: {e}") from e
