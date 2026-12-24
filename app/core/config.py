"""
Configuration Module.

Dieses Modul lädt und verwaltet alle Konfigurationsparameter aus
Environment-Variablen und .env-Dateien.

Die Konfiguration unterstützt:
- Environment-Variablen aus dem System
- .env-Dateien im Projekt-Root (via python-dotenv)
- Sinnvolle Standardwerte für alle Parameter

Alle Parameter werden beim Modul-Import geladen und sind dann über
die globale `config`-Instanz verfügbar.
"""

import os
from typing import Optional, List, Literal
from pathlib import Path
from dotenv import load_dotenv


# Lade .env-Datei falls vorhanden
load_dotenv()


class Config:
    """
    Konfigurationsklasse für den Fast-Flow Orchestrator.
    
    Alle konfigurierbaren Parameter werden aus Environment-Variablen geladen,
    mit sinnvollen Standardwerten als Fallback. Die Konfiguration wird beim
    Modul-Import initialisiert.
    
    Attributes:
        VERSION: Aktuelle Version der Anwendung aus VERSION-Datei
        DATABASE_URL: Datenbank-URL (None = SQLite, PostgreSQL-Format: postgresql://...)
        PIPELINES_DIR: Verzeichnis für Pipeline-Repository
        LOGS_DIR: Verzeichnis für Log-Dateien
        DATA_DIR: Verzeichnis für Datenbank und Daten
        WORKER_BASE_IMAGE: Docker-Image für Pipeline-Container
        UV_CACHE_DIR: Verzeichnis für UV-Package-Cache
        UV_PRE_HEAT: Automatisches Pre-Heating von Dependencies beim Git-Sync
        UV_ALLOW_SOURCE_BUILDS: sdist-Builds im Orchestrator zulassen (unsicher, Standard false)
        FORWARD_UV_INDEX_ENV: UV-Index-Variablen inkl. Zugangsdaten an Worker weiterreichen (Standard false)
        UV_STORAGE_STATS: UV-Cache-/Python-Größen in /settings/storage ermitteln (teuer bei großem Cache)
        UV_CACHE_PRUNE: `uv cache prune` beim Start (bei knappem Platz) und periodisch
        UV_CACHE_PRUNE_MIN_FREE_GB: Schwelle, unter der beim Start geprunt wird
        UV_CACHE_PRUNE_TIMEOUT: Obergrenze für einen Prune-Aufruf in Sekunden
        UV_CACHE_WIPE_ON_START: Notbremse, löscht den UV-Cache beim Start vollständig
        MAX_CONCURRENT_RUNS: Maximale Anzahl gleichzeitiger Pipeline-Runs
        CONTAINER_TIMEOUT: Globaler Timeout für Container in Sekunden (None = unbegrenzt)
        RETRY_ATTEMPTS: Anzahl Retry-Versuche bei fehlgeschlagenen Runs
        GIT_BRANCH: Git-Branch für Sync-Operationen
        AUTO_SYNC_INTERVAL: Automatisches Sync-Intervall in Sekunden (None = deaktiviert)
        LOG_RETENTION_RUNS: Maximale Anzahl Runs pro Pipeline (None = unbegrenzt)
        LOG_RETENTION_DAYS: Maximale Alter von Logs in Tagen (None = unbegrenzt)
        LOG_MAX_SIZE_MB: Maximale Größe einer Log-Datei in MB (None = unbegrenzt)
        LOG_STREAM_RATE_LIMIT: Maximale Zeilen pro Sekunde für SSE-Log-Streaming
        ENCRYPTION_KEY: Fernet Key für Secrets-Verschlüsselung (MUSS gesetzt werden)
    """
    
    # Version aus Datei lesen
    VERSION: str = Path("VERSION").read_text().strip().lstrip("v") if Path("VERSION").exists() else "0.0.0"

    # Datenbank-Konfiguration
    DATABASE_URL: Optional[str] = (os.getenv("DATABASE_URL") or "").strip() or None
    """
    Datenbank-URL für SQLModel.

    Ein leerer oder nur aus Leerzeichen bestehender Wert wird wie "nicht gesetzt"
    behandelt. Das ist kein Schönheitsfix: Schreibt ein Secret-Injector die
    Variable an, bevor der Wert da ist, ergäbe "" sonst einen unverständlichen
    SQLAlchemy-Parse-Fehler statt der klaren Meldung aus app.core.database.

    - None: SQLite wird verwendet (./data/fastflow.db)
    - PostgreSQL: postgresql://user:password@host:5432/dbname

    Achtung: In Produktion ist None ein Startup-Fehler (siehe app.core.database),
    damit die App nicht still auf einer leeren lokalen SQLite-DB hochkommt.
    """

    API_THREADPOOL_WORKERS: int = max(1, int(os.getenv("API_THREADPOOL_WORKERS", "40")))
    """
    Obergrenze für gleichzeitig laufende synchrone Endpoints.

    FastAPI führt Endpoints, die mit ``def`` statt ``async def`` definiert sind, in
    AnyIOs Worker-Threadpool aus. Dieser Wert setzt dessen Kapazität und ist damit
    die eigentliche Parallelität der API — der Event-Loop bleibt derweil frei für
    Streams und Executor-Tasks.

    Der Wert ist bewusst mit DB_POOL_SIZE gekoppelt: Jeder dieser Threads kann eine
    Datenbankverbindung halten. Siehe app.core.database.resolved_pool_size().

    Standard 40 entspricht AnyIOs eigenem Default; er wird hier nur explizit gesetzt,
    damit er zusammen mit der Pool-Größe an einer Stelle sichtbar ist.
    """

    DB_POOL_SIZE: int = max(0, int(os.getenv("DB_POOL_SIZE", "0")))
    """
    Feste Größe des Datenbank-Verbindungspools. 0 = automatisch herleiten.

    Automatisch bedeutet: API_THREADPOOL_WORKERS plus Reserve für Hintergrund-Threads
    (Scheduler, Cleanup, Executor). Kleiner zu dimensionieren heißt, dass Requests
    unter Last auf eine freie Verbindung warten statt zu arbeiten — deshalb ist die
    Herleitung der Standard und ein fester Wert die Ausnahme (z. B. wenn ein
    PgBouncer oder ein Postgres-Verbindungslimit die Obergrenze vorgibt).
    """

    DB_MAX_OVERFLOW: int = max(0, int(os.getenv("DB_MAX_OVERFLOW", "10")))
    """
    Zusätzliche Verbindungen über DB_POOL_SIZE hinaus, die der Pool bei Lastspitzen
    kurzfristig öffnen darf. Sie werden nach Gebrauch wieder geschlossen.
    """

    DB_POOL_TIMEOUT_SECONDS: int = max(1, int(os.getenv("DB_POOL_TIMEOUT_SECONDS", "10")))
    """
    Wartezeit auf eine freie Verbindung, bevor SQLAlchemy ``TimeoutError`` wirft.

    Bewusst deutlich unter SQLAlchemys Default von 30 s: Ist der Pool erschöpft,
    ist ein schneller 500er mit klarer Meldung im Log brauchbarer als ein Request,
    der eine halbe Minute hängt und dabei einen Worker-Thread belegt.
    """

    SQLITE_BUSY_TIMEOUT_MS: int = max(0, int(os.getenv("SQLITE_BUSY_TIMEOUT_MS", "15000")))
    """
    Wartezeit von SQLite auf eine belegte Schreibsperre, bevor "database is locked"
    zurückkommt (``PRAGMA busy_timeout``).

    Unter WAL blockieren sich Leser nicht, Schreiber aber serialisieren. Mit
    parallelen Endpoint-Threads können mehrere Schreiber gleichzeitig anstehen,
    weshalb der Wert höher liegt als die früheren 5000 ms. Transiente Fälle fängt
    zusätzlich app.core.database.retry_on_sqlite_io ab.
    """

    LOG_VIEWER_URL: Optional[str] = os.getenv("LOG_VIEWER_URL", None) or None
    """
    Optionale URL zum Log-Viewer (z. B. eine vorbereitete Grafana/Loki-Query).

    Ist sie gesetzt, verlinkt das Degraded-Banner in der UI direkt dorthin;
    andernfalls wird nur der Hinweis-Text ohne Link angezeigt.
    """

    # Verzeichnis-Konfiguration
    PIPELINES_DIR: Path = Path(os.getenv("PIPELINES_DIR", "./pipelines")).resolve()
    """Verzeichnis für das Pipeline-Repository (wird als Volume gemountet)."""
    
    PIPELINES_HOST_DIR: Optional[str] = os.getenv("PIPELINES_HOST_DIR")
    """
    Host-Pfad für das Pipeline-Repository (für Docker Volume-Mounts).
    
    Wenn nicht gesetzt, wird PIPELINES_DIR verwendet. Muss gesetzt werden,
    wenn der Code in einem Docker-Container läuft, um den Host-Pfad zu verwenden.
    """
    
    PIPELINES_SUBDIR: Optional[str] = os.getenv("PIPELINES_SUBDIR")
    """
    Optionaler Unterordner im Repo, in dem die Pipeline-Ordner liegen.
    Z. B. 'pipelines': dann wird in PIPELINES_DIR/pipelines/ nach main.py/main.ipynb gesucht.
    Leer/None: Suche direkt in PIPELINES_DIR (Repo-Root).
    """
    
    RUNNERS_DIR: Path = (Path(__file__).resolve().parent.parent / "runners").resolve()
    """Pfad zum Runner-Verzeichnis (app/runners, z. B. nb_runner.py für Notebook-Pipelines)."""
    
    RUNNERS_HOST_DIR: Optional[str] = os.getenv("RUNNERS_HOST_DIR")
    """Host-Pfad für RUNNERS_DIR (für Docker Volume-Mount in Worker bei Notebook-Pipelines)."""
    
    LOGS_DIR: Path = Path(os.getenv("LOGS_DIR", "./logs")).resolve()
    """Verzeichnis für persistente Log-Dateien aller Pipeline-Runs."""

    LOGS_HOST_DIR: Optional[str] = os.getenv("LOGS_HOST_DIR")
    """
    Host-Pfad für das Logs-Verzeichnis (für Docker Volume-Mounts).

    Wenn nicht gesetzt, wird LOGS_DIR verwendet. Muss gesetzt werden,
    wenn der Code in einem Docker-Container läuft, um den Host-Pfad zu verwenden.
    """
    
    DATA_DIR: Path = Path(os.getenv("DATA_DIR", "./data")).resolve()
    """Verzeichnis für Datenbank und persistente Daten."""
    
    UV_CACHE_HOST_DIR: Optional[str] = os.getenv("UV_CACHE_HOST_DIR")
    """
    Host-Pfad für UV-Cache (für Docker Volume-Mounts).
    
    Wenn nicht gesetzt, wird UV_CACHE_DIR verwendet. Muss gesetzt werden,
    wenn der Code in einem Docker-Container läuft, um den Host-Pfad zu verwenden.
    """
    
    UV_PYTHON_INSTALL_HOST_DIR: Optional[str] = os.getenv("UV_PYTHON_INSTALL_HOST_DIR")
    """
    Host-Pfad für UV-Python-Installationen (für Docker Volume-Mounts in Worker-Container).
    
    Optional. Wenn nicht gesetzt, wird aus den Orchestrator-Mounts abgeleitet.
    """
    
    # Pipeline-Executor-Backend (docker | kubernetes)
    PIPELINE_EXECUTOR: Literal["docker", "kubernetes"] = (
        "kubernetes" if os.getenv("PIPELINE_EXECUTOR", "docker").lower() == "kubernetes" else "docker"
    )
    """
    Ausführungs-Backend für Pipeline-Runs.
    - docker: Container über Docker-Socket-Proxy (Nodes brauchen Docker).
    - kubernetes: Container als Kubernetes Jobs (für containerd-only/Talos).
    """

    # Docker & UV-Konfiguration
    DOCKER_PROXY_URL: str = os.getenv("DOCKER_PROXY_URL", "http://docker-proxy:2375")
    """
    Docker Socket Proxy URL.
    
    URL des docker-socket-proxy Services für sichere Docker-API-Kommunikation.
    Standard: http://docker-proxy:2375 (für Docker Compose Setup)
    Kann über Environment-Variable DOCKER_PROXY_URL überschrieben werden.
    """
    
    WORKER_BASE_IMAGE: str = os.getenv(
        "WORKER_BASE_IMAGE",
        "fastflow-worker:latest"
    )
    """
    Docker-Image für Pipeline-Container.
    
    Muss UV enthalten und als Non-Root-User (UID 1001) mit readOnlyRootFS lauffähig sein.
    Standard: fastflow-worker:latest (bauen: docker build -f Dockerfile.worker -t fastflow-worker:latest .)
    """
    
    UV_CACHE_DIR: Path = Path(os.getenv("UV_CACHE_DIR", "./data/uv_cache")).resolve()
    """
    Verzeichnis für UV-Package-Cache.
    
    Wird als Volume zwischen allen Container-Runs geteilt, um
    Dependencies nicht bei jedem Run neu herunterladen zu müssen.
    """
    
    PIPELINE_CACHE_TTL_SECONDS: int = (
        int(ttl_env)
        if (ttl_env := os.getenv("PIPELINE_CACHE_TTL_SECONDS")) and ttl_env.strip() != ""
        else (300 if os.getenv("ENVIRONMENT", "development").lower() == "production" else 120)
    )
    """
    TTL für Pipeline-Discovery-Cache in Sekunden.
    Nach Ablauf wird beim nächsten Aufruf neu gescannt. Git-Sync invalidiert sofort.
    Standard: 120 (Development), 300 in Produktion (weniger häufig Filesystem-Scans bei vielen Pipelines).
    Explizit setzbar via PIPELINE_CACHE_TTL_SECONDS.
    """

    UV_PRE_HEAT: bool = os.getenv("UV_PRE_HEAT", "true").lower() == "true"
    """
    Automatisches Pre-Heating von Dependencies beim Git-Sync.
    
    Wenn True: `uv pip compile` + `uv pip install` wird für alle requirements.txt ausgeführt,
    um Lock-Files zu erstellen und Dependencies im Cache zu speichern. Beim Pipeline-Run
    wird dann `uv run --frozen` verwendet, um die Resolution zu überspringen und nur den Cache zu nutzen.
    Verhindert Wartezeiten beim ersten Pipeline-Start nach einem Sync.
    """

    UV_ALLOW_SOURCE_BUILDS: bool = os.getenv("UV_ALLOW_SOURCE_BUILDS", "false").lower() == "true"
    """
    Erlaubt dem Pre-Heating, Source-Distributions (sdists) im Orchestrator zu bauen.

    ⚠️ SICHERHEIT: Standard false, und das sollte so bleiben. Ein sdist-Build führt
    das setup.py bzw. den PEP-517-Build-Backend des Pakets aus — im
    Orchestrator-Prozess, nicht im isolierten Worker-Container. Der Paketname
    stammt aus der requirements.txt des Pipeline-Repositories, ist also nicht
    vertrauenswürdig. Mit true genügt ein Commit ins Pipeline-Repo für
    Codeausführung mit Zugriff auf ENCRYPTION_KEY, JWT_SECRET_KEY, alle Secrets
    und den Docker-Socket-Proxy.

    Mit false (Standard) nutzt das Pre-Heating ausschliesslich vorgebaute Wheels
    (`uv --no-build`); das Entpacken eines Wheels führt keinen Paket-Code aus.
    Pipelines, deren Dependencies nur als sdist verfügbar sind, werden dann nicht
    vorgewärmt — sie funktionieren weiterhin, der Build passiert nur später im
    Worker-Container (sandboxed) und der erste Start dauert entsprechend länger.

    Nur aktivieren, wenn das Pipeline-Repository dasselbe Vertrauensniveau hat wie
    der Orchestrator selbst (z. B. Single-Tenant mit geschütztem Branch und
    Review-Pflicht).
    """

    FORWARD_UV_INDEX_ENV: bool = os.getenv("FORWARD_UV_INDEX_ENV", "false").lower() == "true"
    """
    Reicht die uv-Index-Konfiguration des Orchestrators an alle Worker-Container weiter.

    Das Pre-Heating sieht UV_INDEX & Co. aus der .env ohnehin. Der Worker löst das
    Lock-File aber selbst noch einmal gegen den Index auf und braucht dafür dieselben
    URLs und Zugangsdaten. Mit true genügt die Angabe an einer Stelle, statt sie in
    jeder pipeline.json zu wiederholen.

    Weitergereicht werden nur die in worker_runtime.py aufgezählten Variablen, nie
    das übrige Environment. Standard false, weil danach der Code *jeder* Pipeline die
    Index-Zugangsdaten lesen kann — ein reines Lese-Token verwenden.
    """

    UV_CACHE_PRUNE: bool = os.getenv("UV_CACHE_PRUNE", "true").lower() == "true"
    """
    Wenn True: `uv cache prune` läuft beim Start (nur bei knappem Platz) und periodisch.

    Der Cache wächst sonst unbegrenzt — uv räumt nichts von selbst auf, und jede je
    aufgelöste Paketversion bleibt als entpacktes Archiv liegen. In Prod standen so
    14,3 GB in uv_cache/archive-v0 (431.528 Dateien, 98,9 % des Volumes), bis kein
    Byte mehr frei war und jeder Pipeline-Run beim Kopieren mit ENOSPC scheiterte.
    """

    UV_CACHE_PRUNE_BEFORE_PREHEAT: bool = os.getenv(
        "UV_CACHE_PRUNE_BEFORE_PREHEAT", "true"
    ).lower() == "true"
    """
    Wenn True: vor jedem Pre-Heating wird der UV-Cache geräumt.

    Das Pre-Heating lädt anschliessend genau das nach, was die Pipelines brauchen —
    der Cache enthält danach den aktuellen Satz und sonst nichts. Damit kann sich
    gar nicht erst ansammeln, was sonst über Monate zu 14 GB Altlast wird, und die
    Notfallschwelle unten wird praktisch nie erreicht.

    Bezahlbar, weil das Räumen eines sauberen Caches nichts kostet (gemessen: 0,5 s
    für 5.486 Dateien) und das Nachladen ohnehin passiert. Teuer ist nur der kalte
    Cache direkt danach: rund 10 s je Pipeline, bis ihre Pakete wieder da sind.
    Bei einem Sync-Intervall von Stunden ist das irrelevant; wer im Minutentakt
    synchronisiert, sollte das hier abschalten und sich auf die Schwelle verlassen.
    """

    UV_CACHE_PRUNE_MIN_FREE_GB: float = float(os.getenv("UV_CACHE_PRUNE_MIN_FREE_GB", "2.0"))
    """
    Schwelle für den Prune beim Start: darunter wird geräumt, darüber nicht.

    Beim Start zu prunen kostet Zeit, die der Boot nicht braucht, solange Platz da
    ist. Bei knappem Platz ist es umgekehrt die einzige Gelegenheit, ohne laufende
    Runs zu räumen — der Shutdown des Vorgängers hat dessen Jobs gelöscht.
    """

    UV_CACHE_PRUNE_TIMEOUT: int = max(30, int(os.getenv("UV_CACHE_PRUNE_TIMEOUT", "5400")))
    """
    Obergrenze für einen `uv cache prune`-Aufruf in Sekunden.

    Grosszügig bemessen, weil der Aufruf hunderttausende Dateien löscht. In Prod
    gemessen: rund 0,17 GB pro Minute auf dem Netzwerk-Volume, für die aufgelaufenen
    ~13 GB also gut 75 Minuten. Mit den ursprünglich gesetzten 900 s wäre der erste
    Durchlauf bei knapp 2,5 GB abgeschnitten worden — genug, damit Runs wieder
    laufen, aber der Rest wäre liegengeblieben.

    Eine Grenze bleibt nötig: ohne sie könnte ein hängender Storage-Mount den Job
    dauerhaft blockieren.
    """

    UV_CACHE_WIPE_ON_START: bool = os.getenv("UV_CACHE_WIPE_ON_START", "false").lower() == "true"
    """
    Notbremse: löscht UV_CACHE_DIR beim Start vollständig, statt zu prunen.

    Für den Fall "ist wieder voll, muss jetzt laufen". Alles im Cache ist abgeleitet
    und wird von PyPI nachgeladen, es geht also nichts verloren — der erste Run jeder
    Pipeline dauert danach aber deutlich länger. Standard aus; bewusst ein eigener
    Schalter und keine Automatik, weil der Prune das Gleiche ohne kalten Cache
    erreicht.
    """

    UV_STORAGE_STATS: bool = os.getenv("UV_STORAGE_STATS", "false").lower() == "true"
    """
    Wenn True: GET /settings/storage ermittelt Größen für UV_CACHE_DIR und UV_PYTHON_INSTALL_DIR
    (voller Verzeichnis-Walk). Bei großen Caches teuer; Standard aus — bei Bedarf
    UV_STORAGE_STATS=true setzen.
    """
    
    DEFAULT_PYTHON_VERSION: str = os.getenv("DEFAULT_PYTHON_VERSION", "3.11")
    """
    Standard-Python-Version, wenn python_version in pipeline.json fehlt.
    Wird für uv run --python und Pre-Heating genutzt.
    """
    
    UV_PYTHON_INSTALL_DIR: Path = Path(
        os.getenv("UV_PYTHON_INSTALL_DIR", str(Path(os.getenv("DATA_DIR", "./data")).resolve() / "uv_python"))
    ).resolve()
    """
    Verzeichnis für von uv verwaltete Python-Installationen (uv python install).
    Muss auf ein persistentes Volume zeigen, damit Worker-Container darauf zugreifen.
    """
    
    # Concurrency & Timeouts
    MAX_CONCURRENT_RUNS: int = int(os.getenv("MAX_CONCURRENT_RUNS", "10"))
    """
    Maximale Anzahl gleichzeitiger Pipeline-Runs.
    
    Wenn das Limit erreicht ist, werden neue Pipeline-Starts abgelehnt
    (HTTP 429). Verhindert Ressourcen-Überlastung des Host-Systems.
    """
    
    CONTAINER_TIMEOUT: Optional[int] = (
        int(os.getenv("CONTAINER_TIMEOUT")) 
        if os.getenv("CONTAINER_TIMEOUT") 
        else None
    )
    """
    Globaler Timeout für Container in Sekunden.
    
    None = unbegrenzt. Pipeline-spezifische Timeouts aus Metadaten-JSON
    überschreiben diesen Wert. Container wird nach Timeout beendet (killed).
    """
    
    GRACEFUL_SHUTDOWN_TIMEOUT: int = max(
        1, int(os.getenv("GRACEFUL_SHUTDOWN_TIMEOUT", "8"))
    )
    """
    Gesamtbudget in Sekunden, um beim Herunterfahren alle laufenden Container zu
    stoppen.

    Muss unter der Stop-Grace-Period der Orchestrator-Umgebung liegen, sonst
    greift deren SIGKILL mitten im Shutdown: Docker Compose nutzt ohne
    `stop_grace_period` 10 Sekunden, Kubernetes ohne
    `terminationGracePeriodSeconds` 30. Der Default 8 passt unter beide.

    Container werden innerhalb dieses Budgets parallel gestoppt. Runs, die es
    nicht mehr schaffen, bleiben bewusst auf RUNNING – die Zombie-Reconciliation
    beim nächsten Start hängt sich dann wieder an noch laufende Container bzw.
    schreibt den Exit-Code beendeter Container fort. Ein Status ungleich RUNNING
    würde diese Nacharbeit verhindern.
    """

    RETRY_ATTEMPTS: int = int(os.getenv("RETRY_ATTEMPTS", "0"))
    """
    Globale Anzahl Retry-Versuche bei fehlgeschlagenen Runs.

    Pipeline-spezifische Retry-Attempts aus Metadaten-JSON überschreiben
    diesen Wert. Retry erfolgt nur bei Exit-Code != 0.
    """
    
    # Kubernetes-Executor (nur bei PIPELINE_EXECUTOR=kubernetes)
    KUBERNETES_NAMESPACE: str = os.getenv("KUBERNETES_NAMESPACE", "default")
    """Namespace für Pipeline-Jobs (Standard: default)."""
    KUBERNETES_CACHE_PVC_NAME: str = os.getenv("KUBERNETES_CACHE_PVC_NAME", "fastflow-cache-pvc")
    """Name des ReadWriteMany-PVC für UV-Cache und Pipeline-Kopien."""
    KUBERNETES_SHARED_CACHE_MOUNT_PATH: str = os.getenv(
        "KUBERNETES_SHARED_CACHE_MOUNT_PATH", "/shared"
    )
    """Mount-Pfad des Cache-PVC im Orchestrator (für Pipeline-Kopien)."""
    KUBERNETES_JOB_TTL_SECONDS_AFTER_FINISHED: int = int(
        os.getenv("KUBERNETES_JOB_TTL_SECONDS_AFTER_FINISHED", "300")
    )
    """Sekunden, nach denen abgeschlossene Jobs (und Pods) automatisch gelöscht werden. 0 = nicht löschen."""

    # Git-Konfiguration
    GIT_BRANCH: str = os.getenv("GIT_BRANCH", "main")
    """Git-Branch für Sync-Operationen (Standard: main)."""

    GIT_REPO_URL: Optional[str] = os.getenv("GIT_REPO_URL")
    """
    HTTPS-URL des Pipeline-Repositories (z. B. https://github.com/org/repo.git).
    Kann auch über die Sync-UI (Repository-URL + Token) gesetzt werden.
    Env/Var hat Vorrang vor DB-Wert.
    """

    GIT_SYNC_TOKEN: Optional[str] = os.getenv("GIT_SYNC_TOKEN")
    """
    Personal Access Token (PAT) für private Repos. Nur nötig bei privaten Repositories.
    Sensibel – in K8s über Secret setzen. Kann auch in der Sync-UI gesetzt werden.
    """

    GIT_SYNC_DEPLOY_KEY: Optional[str] = os.getenv("GIT_SYNC_DEPLOY_KEY")
    """
    Inhalt des privaten SSH-Deploy-Keys (für SSH-URL, z. B. git@github.com:org/repo.git).
    Alternative zu GIT_SYNC_TOKEN. Env hat Vorrang vor DB. Sensibel – als Secret setzen.
    """

    GIT_SSH_KNOWN_HOSTS: Optional[str] = os.getenv("GIT_SSH_KNOWN_HOSTS")
    """
    Inhalt einer known_hosts-Datei für SSH-Git-Operationen.
    Wenn gesetzt, wird StrictHostKeyChecking=yes verwendet und der Host-Key verifiziert.
    Wenn nicht gesetzt, wird StrictHostKeyChecking=accept-new verwendet (MITM-Risiko beim ersten Connect).
    Beispiel: 'github.com ssh-ed25519 AAAAC3Nza...'
    Kann mit 'ssh-keyscan github.com' generiert werden.
    """

    AUTO_SYNC_ENABLED: bool = os.getenv("AUTO_SYNC_ENABLED", "false").lower() == "true"
    """
    Aktiviert automatisches Git-Sync.
    
    Wenn True: Periodisches Git-Pull basierend auf AUTO_SYNC_INTERVAL.
    Standard: false (deaktiviert).
    """
    
    AUTO_SYNC_INTERVAL: Optional[int] = (
        int(os.getenv("AUTO_SYNC_INTERVAL"))
        if os.getenv("AUTO_SYNC_INTERVAL")
        else None
    )
    """
    Automatisches Git-Sync-Intervall in Sekunden.
    
    None = Auto-Sync deaktiviert. Wenn gesetzt: Periodisches Git-Pull
    aus dem konfigurierten Branch. Wird nur verwendet wenn AUTO_SYNC_ENABLED=True.
    """
    
    # Log-Management
    LOG_RETENTION_RUNS: Optional[int] = (
        int(os.getenv("LOG_RETENTION_RUNS"))
        if os.getenv("LOG_RETENTION_RUNS")
        else None
    )
    """
    Maximale Anzahl Runs pro Pipeline, die aufbewahrt werden.
    
    None = unbegrenzt. Älteste Runs werden gelöscht, wenn das Limit
    überschritten wird. Gilt pro Pipeline separat.
    """
    
    LOG_RETENTION_DAYS: Optional[int] = (
        int(os.getenv("LOG_RETENTION_DAYS"))
        if os.getenv("LOG_RETENTION_DAYS")
        else None
    )
    """
    Maximale Alter von Log-Dateien in Tagen.
    
    None = unbegrenzt. Logs älter als dieser Wert werden automatisch
    gelöscht (Cleanup-Job).
    """
    
    LOG_MAX_SIZE_MB: Optional[int] = (
        int(os.getenv("LOG_MAX_SIZE_MB"))
        if os.getenv("LOG_MAX_SIZE_MB")
        else None
    )
    """
    Maximale Größe einer Log-Datei in MB.
    
    None = unbegrenzt. Zusätzlich zu Docker Log-Limits. Überschreitung
    wird geloggt oder Stream wird gekappt (Schutz vor Log-Spam).
    """
    
    LOG_STREAM_RATE_LIMIT: int = int(os.getenv("LOG_STREAM_RATE_LIMIT", "100"))
    """
    Maximale Zeilen pro Sekunde für SSE-Log-Streaming.
    
    Schutz vor Memory-Problemen bei High-Frequency-Log-Output.
    Alle Logs werden in Datei geschrieben (vollständig), SSE-Streaming
    ist rate-limited.
    """

    LOG_STREAM_PENDING_MAX_LINES: int = int(os.getenv("LOG_STREAM_PENDING_MAX_LINES", "10000"))
    """
    Maximale Anzahl Log-Zeilen, die beim SSE-Connect aus der Queue gelesen werden.
    
    Verhindert OOM, wenn der Client spät verbindet und die Queue bereits
    viele Zeilen enthält. Ältere Zeilen werden übersprungen.
    """

    LOG_READ_MAX_MB: int = (
        int(os.getenv("LOG_READ_MAX_MB"))
        if os.getenv("LOG_READ_MAX_MB")
        else 50
    )
    """
    Maximale Log-Dateigröße in MB, die beim Lesen geladen werden darf.
    
    Verhindert OOM bei sehr großen Logs. Bei Überschreitung: Fehlermeldung mit Hinweis,
    tail=N zu nutzen (liest nur die letzten N Zeilen). Standard: 50 MB.
    """

    # Log-Backup (S3/MinIO)
    S3_BACKUP_ENABLED: bool = os.getenv("S3_BACKUP_ENABLED", "false").lower() == "true"
    """
    Aktiviert S3-Backup von Pipeline-Logs vor der lokalen Löschung.
    
    Wenn True: Log- und Metrics-Dateien werden vor dem Cleanup nach S3/MinIO
    hochgeladen. Lokale Löschung erfolgt nur bei erfolgreichem Upload.
    """
    
    S3_ENDPOINT_URL: Optional[str] = os.getenv("S3_ENDPOINT_URL")
    """S3-kompatibler Endpoint (z.B. http://minio:9000 für MinIO)."""
    
    S3_BUCKET: Optional[str] = os.getenv("S3_BUCKET")
    """S3-Bucket für Log-Backups."""
    
    S3_ACCESS_KEY: Optional[str] = os.getenv("S3_ACCESS_KEY")
    """Access Key für S3/MinIO."""
    
    S3_SECRET_ACCESS_KEY: Optional[str] = os.getenv("S3_SECRET_ACCESS_KEY")
    """Secret Access Key für S3/MinIO."""
    
    S3_REGION: str = os.getenv("S3_REGION", "us-east-1")
    """S3-Region (MinIO oft egal, z.B. us-east-1)."""
    
    S3_PREFIX: str = os.getenv("S3_PREFIX", "pipeline-logs")
    """Prefix für S3-Objektkeys (z.B. pipeline-logs/pipeline_name/run_id/run.log)."""
    
    S3_USE_PATH_STYLE: bool = os.getenv("S3_USE_PATH_STYLE", "true").lower() == "true"
    """Path-Style-URLs für S3 (für MinIO typischerweise true)."""

    S3_EXPECTED_BUCKET_OWNER: Optional[str] = os.getenv("S3_EXPECTED_BUCKET_OWNER") or None
    """
    AWS-Account-ID des erwarteten Bucket-Eigentümers (12 Ziffern).

    Wenn gesetzt, wird jede S3-Operation mit `ExpectedBucketOwner` ausgeführt:
    Gehört der Bucket einer anderen Account-ID, antwortet S3 mit 403 statt die
    Operation auszuführen. Das schützt gegen Bucket-Sniping — wird der Bucket
    gelöscht und der Name von einem Fremd-Account neu registriert, laufen Logs
    sonst unbemerkt an den Angreifer.

    Leer lassen für MinIO und andere S3-kompatible Speicher: dort gibt es keine
    AWS-Account-IDs, und der Parameter würde je nach Implementierung abgelehnt.
    """

    # Secrets-Verschlüsselung
    ENCRYPTION_KEY: Optional[str] = os.getenv("ENCRYPTION_KEY")
    """
    Fernet Key für Secrets-Verschlüsselung (Base64-kodiert).
    
    MUSS gesetzt werden! Wird verwendet, um Secrets verschlüsselt
    in der Datenbank zu speichern.
    
    Generierung: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    """
    
    # GitHub OAuth (User-Login)
    GITHUB_CLIENT_ID: Optional[str] = os.getenv("GITHUB_CLIENT_ID")
    """
    GitHub OAuth App Client ID für User-Login.
    
    Erstelle eine OAuth App unter GitHub: Settings → Developer settings → OAuth Apps.
    Authorization callback URL: {BASE_URL}/api/auth/github/callback
    """
    
    GITHUB_CLIENT_SECRET: Optional[str] = os.getenv("GITHUB_CLIENT_SECRET")
    """GitHub OAuth App Client Secret für User-Login."""
    
    INITIAL_ADMIN_EMAIL: Optional[str] = os.getenv("INITIAL_ADMIN_EMAIL")
    """
    E-Mail des ersten Admins (Zutritt ohne Einladung).
    
    Wenn gesetzt: User mit dieser E-Mail (GitHub oder Google) erhalten beim ersten
    Login automatisch Admin-Rechte. Danach: normale Einladung für weitere User.
    """

    # Google OAuth (User-Login)
    GOOGLE_CLIENT_ID: Optional[str] = os.getenv("GOOGLE_CLIENT_ID")
    """
    Google OAuth 2.0 Client ID für User-Login.
    OAuth-Client in Google Cloud Console anlegen (Web-Anwendung).
    Authorization redirect URI: {BASE_URL}/api/auth/google/callback
    """
    GOOGLE_CLIENT_SECRET: Optional[str] = os.getenv("GOOGLE_CLIENT_SECRET")
    """Google OAuth 2.0 Client Secret für User-Login."""

    # Microsoft OAuth (Entra ID / Azure AD)
    MICROSOFT_CLIENT_ID: Optional[str] = os.getenv("MICROSOFT_CLIENT_ID")
    """Microsoft Entra ID (Azure AD) Application (client) ID für User-Login."""
    MICROSOFT_CLIENT_SECRET: Optional[str] = os.getenv("MICROSOFT_CLIENT_SECRET")
    """Microsoft Entra ID Client Secret für User-Login."""
    MICROSOFT_TENANT_ID: str = os.getenv("MICROSOFT_TENANT_ID", "common")
    """Tenant ID (common = Multi-Tenant, oder eine spezifische Tenant-ID)."""

    # Custom OAuth (Keycloak, Auth0, eigener IdP)
    CUSTOM_OAUTH_CLIENT_ID: Optional[str] = os.getenv("CUSTOM_OAUTH_CLIENT_ID")
    CUSTOM_OAUTH_CLIENT_SECRET: Optional[str] = os.getenv("CUSTOM_OAUTH_CLIENT_SECRET")
    CUSTOM_OAUTH_AUTHORIZE_URL: Optional[str] = os.getenv("CUSTOM_OAUTH_AUTHORIZE_URL")
    CUSTOM_OAUTH_TOKEN_URL: Optional[str] = os.getenv("CUSTOM_OAUTH_TOKEN_URL")
    CUSTOM_OAUTH_USERINFO_URL: Optional[str] = os.getenv("CUSTOM_OAUTH_USERINFO_URL")
    CUSTOM_OAUTH_SCOPES: str = os.getenv("CUSTOM_OAUTH_SCOPES", "openid email profile")
    CUSTOM_OAUTH_CLAIM_ID: str = os.getenv("CUSTOM_OAUTH_CLAIM_ID", "sub")
    CUSTOM_OAUTH_CLAIM_EMAIL: str = os.getenv("CUSTOM_OAUTH_CLAIM_EMAIL", "email")
    CUSTOM_OAUTH_CLAIM_NAME: str = os.getenv("CUSTOM_OAUTH_CLAIM_NAME", "name")
    CUSTOM_OAUTH_CLAIM_EMAIL_VERIFIED: str = os.getenv("CUSTOM_OAUTH_CLAIM_EMAIL_VERIFIED", "email_verified")
    """Claim, der die Verifizierung der E-Mail-Adresse anzeigt (Security: Auto-Match/Admin-Link
    vertraut der E-Mail nur wenn dieser Claim true ist, siehe oauth_processing.py)."""
    CUSTOM_OAUTH_NAME: str = os.getenv("CUSTOM_OAUTH_NAME", "Custom")
    """Anzeigename für den Custom-OAuth-Button (Login / Settings)."""
    CUSTOM_OAUTH_ICON_URL: Optional[str] = os.getenv("CUSTOM_OAUTH_ICON_URL")
    """Optional: Absolute http(s)-URL zu einem Icon für den Custom-OAuth-Login-Button (PNG/SVG)."""
    LOGIN_BRANDING_LOGO_URL: Optional[str] = os.getenv("LOGIN_BRANDING_LOGO_URL")
    """Optional: Absolute http(s)-URL zu einem Mandanten-Logo über dem Fastflow-Branding auf der Login-Seite."""

    # Authentication-Konfiguration (Login via GitHub OAuth, Google OAuth)
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", "change-me-in-production")
    """
    Secret Key für JWT-Token-Signierung.
    
    Standard: change-me-in-production. MUSS in Produktion geändert werden!
    Sollte ein zufälliger, sicherer String sein (mindestens 32 Zeichen).
    """
    
    JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")
    """Algorithmus für JWT-Token-Signierung (Standard: HS256)."""
    
    JWT_EXPIRATION_HOURS: int = int(os.getenv("JWT_EXPIRATION_HOURS", "24"))
    """
    Gültigkeitsdauer von JWT-Tokens in Stunden.
    
    Standard: 24 Stunden. Nach Ablauf muss sich der Benutzer erneut
    anmelden.
    
    Hinweis: Für bessere Sicherheit wird empfohlen, kürzere Laufzeiten
    (z.B. 15 Minuten für Access Tokens) mit Refresh Token Flow zu verwenden.
    """
    
    JWT_ACCESS_TOKEN_MINUTES: int = int(os.getenv("JWT_ACCESS_TOKEN_MINUTES", "15"))
    """
    Gültigkeitsdauer von Access Tokens in Minuten (für Refresh Token Flow).
    
    Standard: 15 Minuten. Kürzere Laufzeit reduziert das Risiko bei
    kompromittierten Tokens.
    """
    
    # E-Mail-Benachrichtigungen
    EMAIL_ENABLED: bool = os.getenv("EMAIL_ENABLED", "false").lower() == "true"
    """
    Aktiviert E-Mail-Benachrichtigungen für Pipeline-Fehler.
    
    Wenn True: E-Mails werden bei FAILED oder INTERRUPTED Status gesendet.
    Standard: false (deaktiviert).
    """
    
    SMTP_HOST: Optional[str] = os.getenv("SMTP_HOST")
    """SMTP-Server-Hostname für E-Mail-Versand."""
    
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    """
    SMTP-Server-Port.
    
    Standard: 587 (TLS). Alternative: 465 (SSL) oder 25 (unverschlüsselt).
    """
    
    SMTP_USER: Optional[str] = os.getenv("SMTP_USER")
    """SMTP-Benutzername für Authentifizierung."""
    
    SMTP_PASSWORD: Optional[str] = os.getenv("SMTP_PASSWORD")
    """SMTP-Passwort für Authentifizierung."""
    
    SMTP_FROM: Optional[str] = os.getenv("SMTP_FROM")
    """Absender-E-Mail-Adresse für Benachrichtigungen."""
    
    EMAIL_RECIPIENTS: List[str] = (
        [email.strip() for email in os.getenv("EMAIL_RECIPIENTS", "").split(",") if email.strip()]
        if os.getenv("EMAIL_RECIPIENTS")
        else []
    )
    """
    Liste der E-Mail-Empfänger für Benachrichtigungen.
    
    Komma-separierte Liste von E-Mail-Adressen.
    Beispiel: "admin@example.com,team@example.com"
    """
    
    # Microsoft Teams-Benachrichtigungen
    TEAMS_ENABLED: bool = os.getenv("TEAMS_ENABLED", "false").lower() == "true"
    """
    Aktiviert Microsoft Teams-Benachrichtigungen für Pipeline-Fehler.
    
    Wenn True: Teams-Nachrichten werden bei FAILED oder INTERRUPTED Status gesendet.
    Standard: false (deaktiviert).
    """
    
    TEAMS_WEBHOOK_URL: Optional[str] = os.getenv("TEAMS_WEBHOOK_URL")
    """
    Microsoft Teams-Webhook-URL für Benachrichtigungen.
    Webhook-URL kann in Teams-Kanal über "Connectors" erstellt werden.
    Format: https://outlook.office.com/webhook/...
    """

    # Notification API (Skripte: POST /api/notifications/send mit Key)
    NOTIFICATION_API_ENABLED: bool = False
    """Benachrichtigungs-API für Skripte aktiv (E-Mail/Teams per Key). Wird aus DB (OrchestratorSettings) überschrieben."""
    NOTIFICATION_API_RATE_LIMIT_PER_MINUTE: int = 30
    """Rate-Limit für /api/notifications/send (Anfragen pro Minute). Wird aus DB überschrieben."""

    FRONTEND_URL: Optional[str] = os.getenv("FRONTEND_URL")
    """
    Frontend-URL für Links in Benachrichtigungen.
    
    Wird verwendet, um Links zu Run-Details in E-Mails und Teams-Nachrichten einzufügen.
    Beispiel: "http://localhost:3000" oder "https://fastflow.example.com"
    """
    
    BASE_URL: Optional[str] = os.getenv("BASE_URL", os.getenv("FRONTEND_URL", "http://localhost:8000"))
    """
    Base URL für API-Callbacks (z.B. GitHub OAuth Callbacks).
    
    Wird verwendet für Callback-URLs in OAuth-Flows.
    Standard: FRONTEND_URL oder http://localhost:8000
    Beispiel: "http://localhost:8000" oder "https://fastflow.example.com"
    """
    
    SKIP_OAUTH_VERIFICATION: bool = (
        os.getenv("SKIP_OAUTH_VERIFICATION", "").lower() in ("1", "true", "yes")
    )
    """
    Überspringt die HTTP-Verifizierung der OAuth-Credentials beim Start.
    Nützlich für Tests/CI. Die Prüfung „mind. ein OAuth-Provider vollständig“
    wird weiterhin ausgeführt.
    """

    TESTING: bool = (
        os.getenv("TESTING", "").lower() in ("1", "true", "yes")
    )
    """
    Test-Modus: Docker- und Scheduler-Initialisierung werden übersprungen,
    damit Tests ohne laufenden Docker-Daemon laufen können.
    """

    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development").lower()
    """
    Umgebungsmodus der App (development oder production).
    
    Standard: development
    In Produktion sollte dies auf "production" gesetzt werden.
    Beeinflusst Sicherheitsvalidierungen beim Start:
    - In Produktion werden Standardwerte für JWT_SECRET_KEY blockiert
    - In Development werden nur Warnungen ausgegeben
    """

    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()
    """
    Log-Level für Root-Logger (DEBUG, INFO, WARNING, ERROR, CRITICAL).
    Standard: INFO.
    """

    LOG_JSON: bool = os.getenv("LOG_JSON", "false").lower() == "true"
    """
    Strukturiertes Logging als JSON (für zentrale Log-Aggregation in Produktion).
    Standard: false. In Produktion oft true für ELK/Datadog etc.
    """

    SLOW_REQUEST_THRESHOLD_SECONDS: float = float(
        os.getenv("SLOW_REQUEST_THRESHOLD_SECONDS", "5.0")
    )
    """
    Schwellwert in Sekunden ab dem ein Request als langsam geloggt wird (WARNING).
    Standard: 5.0. Requests über diesem Wert werden mit WARNING-Level geloggt.
    """

    MAX_REQUEST_BODY_MB: Optional[int] = (
        int(os.getenv("MAX_REQUEST_BODY_MB"))
        if os.getenv("MAX_REQUEST_BODY_MB")
        else (10 if os.getenv("ENVIRONMENT", "development").lower() == "production" else None)
    )
    """
    Maximale Request-Body-Größe in MB. Überschreitende Requests erhalten 413.
    In Produktion Standard: 10 MB (Schutz vor großen Bodies). Development: unbegrenzt.
    """

    PROXY_HEADERS_TRUSTED: bool = (
        os.getenv("PROXY_HEADERS_TRUSTED", "false").lower() in ("1", "true", "yes")
    )
    """
    Wenn True: X-Forwarded-For und andere Proxy-Header werden für Rate Limiting
    und Client-IP verwendet. Nur aktivieren, wenn die App hinter einem vertrauenswürdigen
    Reverse-Proxy (z.B. Nginx, Traefik) läuft. Bei False wird request.client.host genutzt.
    Standard: false (Schutz vor X-Forwarded-For-Spoofing).
    """

    CORS_ORIGINS: List[str] = (
        [origin.strip() for origin in os.getenv("CORS_ORIGINS", "").split(",") if origin.strip()]
        if os.getenv("CORS_ORIGINS")
        else [
            "http://localhost:3000",
            "http://localhost:8000",
            "http://0.0.0.0:8000",
            "http://127.0.0.1:8000",
            "http://127.0.0.1:3000",
        ]
    )
    """
    Liste der erlaubten CORS-Origins.
    
    Standard: Localhost-Origins für Entwicklung.
    In Produktion sollte dies über die CORS_ORIGINS Environment-Variable gesetzt werden.
    Format: Komma-separierte Liste, z.B. "https://example.com,https://app.example.com"
    """
    
    @classmethod
    def ensure_directories(cls) -> None:
        """
        Erstellt alle benötigten Verzeichnisse falls sie nicht existieren.
        
        Wird beim App-Start aufgerufen, um sicherzustellen, dass alle
        Verzeichnisse für Logs, Daten und Cache vorhanden sind.
        
        Erstellt folgende Verzeichnisse:
        - PIPELINES_DIR: Pipeline-Repository
        - LOGS_DIR: Log-Dateien
        - DATA_DIR: Datenbank und persistente Daten
        - UV_CACHE_DIR: UV-Package-Cache
        - UV_PYTHON_INSTALL_DIR: uv python install (Python-Versionen für Worker)
        """
        cls.PIPELINES_DIR.mkdir(parents=True, exist_ok=True)
        cls.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        cls.DATA_DIR.mkdir(parents=True, exist_ok=True)
        cls.UV_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cls.UV_PYTHON_INSTALL_DIR.mkdir(parents=True, exist_ok=True)


# Globale Config-Instanz
config = Config()
