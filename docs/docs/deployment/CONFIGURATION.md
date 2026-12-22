---
sidebar_position: 1
---

# ⚙️ Configuration

Fast-Flow is configured primarily via environment variables in a `.env` file. This file should live in the project root directory (based on `.env.example`).

## Global Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `ENVIRONMENT` | `development` | Sets the mode (`development` or `production`). In `production`, insecure default values (e.g. `JWT_SECRET_KEY`) are blocked. |
| `LOG_LEVEL` | `INFO` | Log level for the orchestrator (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). |
| `LOG_JSON` | `false` | Structured JSON logging (for central log aggregation, e.g. ELK/Datadog). |
| `CORS_ORIGINS` | Localhost origins | Comma-separated list of allowed CORS origins. **Set explicitly in production** (no `*`). |

## Database

| Variable | Default | Description |
|----------|---------|-------------|
| `DATABASE_URL` | *Empty* (SQLite) | Database connection string. If empty, SQLite (`./data/fastflow.db`) is used. For PostgreSQL: `postgresql://user:password@host:5432/dbname`. |
| `API_THREADPOOL_WORKERS` | `40` | Maximum number of API requests handled in parallel. Synchronous endpoints run in AnyIO's worker threadpool; this sets its capacity. Each of these threads can hold one database connection, so raising it means raising `DB_POOL_SIZE` too. |
| `DB_POOL_SIZE` | `0` (derived) | Number of pooled database connections. `0` derives it from `API_THREADPOOL_WORKERS` plus a reserve for background work (scheduler, cleanup, executor). Set a fixed value only when an external limit applies, e.g. PgBouncer or a Postgres connection cap. |
| `DB_MAX_OVERFLOW` | `10` | Extra connections opened above `DB_POOL_SIZE` during load spikes; closed again afterwards. |
| `DB_POOL_TIMEOUT_SECONDS` | `10` | How long a request waits for a free connection before failing. Deliberately below SQLAlchemy's default of 30 s: a fast error is more useful than a request that hangs while occupying a worker thread. |
| `SQLITE_BUSY_TIMEOUT_MS` | `15000` | How long SQLite waits for a held write lock before returning "database is locked" (`PRAGMA busy_timeout`). Only relevant for SQLite: readers do not block under WAL, but writers serialise. |

## Directories

| Variable | Default | Description |
|----------|---------|-------------|
| `PIPELINES_DIR` | `./pipelines` | Path to the Git repository containing pipeline scripts. |
| `LOGS_DIR` | `./logs` | Path for persistent log files. |
| `DATA_DIR` | `./data` | Path for SQLite DB and other data. |
| `UV_CACHE_DIR` | `./data/uv_cache` | Path for the global `uv` cache (shared between containers). |
| `UV_PYTHON_INSTALL_DIR` | `{DATA_DIR}/uv_python` | Directory for `uv python install` (Python versions for workers). Must be persistent. |
| `UV_PYTHON_INSTALL_HOST_DIR` | *Empty* | Host path for worker volume mounts (optional; otherwise derived from orchestrator volumes). |
| `DEFAULT_PYTHON_VERSION` | `3.11` | Default Python version when `python_version` is missing in pipeline.json. The Python version can be configured freely per pipeline (e.g. 3.10, 3.11, 3.12). |

## Docker & Executor

| Variable | Default | Description |
|----------|---------|-------------|
| `PIPELINE_EXECUTOR` | `docker` | Execution backend for pipeline runs: `docker` (containers via Docker socket proxy) or `kubernetes` (Kubernetes Jobs, see [Kubernetes](K8S.md)). |
| `DOCKER_PROXY_URL` | `http://docker-proxy:2375` | URL of the Docker socket proxy (only relevant for `PIPELINE_EXECUTOR=docker`). |
| `WORKER_BASE_IMAGE` | `fastflow-worker:latest` | Base image for pipeline containers (build with `Dockerfile.worker`; must run as UID 1001 with read-only root). In production use your registry image, e.g. `ghcr.io/<owner>/fastflow-worker:v1.0.0`. |
| `MAX_CONCURRENT_RUNS` | `10` | Maximum number of pipelines running concurrently. Also sizes the orchestrator's executor thread pools: each running pipeline permanently occupies three threads (log stream, stats stream, container wait), so the pools grow to roughly `4 × MAX_CONCURRENT_RUNS` threads. Current utilization is exposed under `thread_pools` in `GET /api/settings/concurrency`. |
| `CONTAINER_TIMEOUT` | *Empty* (no timeout) | Global timeout for pipeline runs in seconds. |
| `GRACEFUL_SHUTDOWN_TIMEOUT` | `8` | Total budget in seconds for stopping all running pipeline runs when the orchestrator shuts down: Docker containers are stopped, Kubernetes jobs are deleted — in both cases in parallel and within this budget. On Kubernetes every API call additionally gets half of the budget as a client-side timeout, because the Kubernetes client has no default timeout and an unreachable API server would otherwise block forever. Must stay below the orchestrator's own stop grace period (`stop_grace_period` in docker-compose, `terminationGracePeriodSeconds` in Kubernetes) — otherwise the process is killed mid-shutdown. Runs that are not finished in time stay `RUNNING` on purpose and are resolved by the zombie reconciliation on the next start (on Kubernetes, a run whose job no longer exists becomes `INTERRUPTED`). |
| `RETRY_ATTEMPTS` | `0` | Default number of retry attempts on failure. |

## Git Sync

Repository URL and authentication (PAT or deploy key) can be set **either** via environment variables **or** in the UI under **Settings → Git Sync → Repository**. Environment variables take precedence. **Either** **HTTPS + Personal Access Token (PAT)** **or** **SSH + Deploy Key** is used—the method is determined by the URL.

| Variable | Default | Description |
|----------|---------|-------------|
| `GIT_REPO_URL` | *Empty* | URL of the pipeline repository: HTTPS (e.g. `https://github.com/org/repo.git`) or SSH (e.g. `git@github.com:org/repo.git`). |
| `GIT_SYNC_TOKEN` | *Empty* | Optional: Personal Access Token (PAT) for private repos with an **HTTPS** URL. |
| `GIT_SYNC_DEPLOY_KEY` | *Empty* | Optional: Content of the private SSH deploy key for an **SSH** URL. Sensitive—set as a secret. |
| `GIT_BRANCH` | `main` | The Git branch to synchronize. |
| `PIPELINES_SUBDIR` | *Empty* | Optional subfolder in the repo containing the pipeline directories (e.g. `pipelines`). Empty: search in the repo root. |
| `GIT_SSH_KNOWN_HOSTS` | *Empty* | Content of a `known_hosts` file for SSH Git operations (enables `StrictHostKeyChecking=yes`). Generate e.g. with `ssh-keyscan github.com`. |
| `AUTO_SYNC_ENABLED` | `false` | Whether pipelines should be synchronized automatically. |
| `AUTO_SYNC_INTERVAL` | *Empty* | Interval in seconds for automatic sync. |
| `UV_PRE_HEAT` | `true` | Whether dependencies should be preinstalled ("preheated") automatically during sync. |
| `UV_ALLOW_SOURCE_BUILDS` | `false` | Whether preheating may build source distributions (sdists) inside the orchestrator. **Keep this off.** See the warning below. |
| `FORWARD_UV_INDEX_ENV` | `false` | Whether worker containers receive the orchestrator's `uv` index settings, including credentials. See [Private package index](#private-package-index). |

:::danger[UV_ALLOW_SOURCE_BUILDS]
Preheating runs in the **orchestrator process**, not in the isolated worker container, and it processes the `requirements.txt` of your pipeline repository. Building an sdist executes that package's `setup.py` / PEP 517 build backend — so with `UV_ALLOW_SOURCE_BUILDS=true`, a single commit to the pipeline repository is enough to run arbitrary code with access to `ENCRYPTION_KEY`, `JWT_SECRET_KEY`, every stored secret and the Docker socket proxy.

With the default (`false`), preheating only uses prebuilt wheels; unpacking a wheel never executes package code. Pipelines whose dependencies are only published as sdists still **run** — they are simply not preheated, so the build happens later inside the sandboxed worker container and the first start takes longer. Such a pipeline is reported as a preheat failure in the sync log with an explicit hint.

Only enable this if commits to the pipeline repository are as trusted as commits to the orchestrator itself (protected branch, mandatory review).
:::

Independently of this setting, preheating only reads files belonging to the pipeline itself. A pipeline is skipped if its `requirements.txt` or `requirements.txt.lock` is a symlink, or if an include directive (`-r`, `-c`, followed transitively) points outside its own directory. Both would otherwise let a repository make `uv` read orchestrator files — `uv` quotes the first unparsable line of whatever it reads into its error message, and that message ends up in the sync log and the UI. Splitting requirements across several files **inside** the pipeline directory keeps working.

**Deploy Key (SSH):** For an SSH URL (e.g. `git@github.com:org/repo.git`), a private SSH key must be configured. Create the deploy key in the repository under *Settings → Deploy keys*; enter the **private** key here or in the Sync UI. **Semi-automatic:** In the Sync UI, a deploy key can be generated on the server for SSH—only add the displayed public key on GitHub (Deploy keys). Only one method (PAT or deploy key) is ever used—depending on the chosen URL. When switching methods (e.g. from HTTPS to SSH), clear the pipelines directory in the UI and run sync again.

### Private package index

Configure a private index (Gemfury, Artifactory, GitLab, CodeArtifact, ...) once, in the orchestrator's environment:

```bash
FORWARD_UV_INDEX_ENV=true
UV_INDEX=internal=https://pypi.example.com/simple
UV_INDEX_INTERNAL_USERNAME=reader
UV_INDEX_INTERNAL_PASSWORD=...
```

Preheating always uses these variables. Worker containers resolve the lock file against the index again, so they need them too; `FORWARD_UV_INDEX_ENV=true` passes them on to every Docker and Kubernetes worker. Without it, each pipeline that needs the index has to repeat the settings in its `pipeline.json` (`default_env` / `encrypted_env`).

Forwarded variables: `UV_INDEX`, `UV_DEFAULT_INDEX`, `UV_INDEX_URL`, `UV_EXTRA_INDEX_URL`, `UV_INDEX_STRATEGY`, `UV_INDEX_<NAME>_USERNAME` and `UV_INDEX_<NAME>_PASSWORD`. Nothing else from the orchestrator's environment is passed on. A variable that a pipeline or secret sets itself takes precedence over the forwarded value.

:::warning
With this setting, the code of **every** pipeline can read the index credentials. Use a read-only token. If only some pipelines may have access, leave the setting off and use `encrypted_env` in those pipelines instead.
:::

## Logs & Retention

| Variable | Default | Description |
|----------|---------|-------------|
| `LOG_RETENTION_RUNS` | *Empty* (unlimited) | Maximum number of runs kept per pipeline. Older runs are deleted. |
| `LOG_RETENTION_DAYS` | *Empty* (unlimited) | Logs older than X days are deleted. |
| `LOG_MAX_SIZE_MB` | *Empty* (unlimited) | Maximum size of a log file in MB. |
| `LOG_STREAM_RATE_LIMIT`| `100` | Maximum number of log lines per second for live streaming (SSE). |

## Log Backup (S3/MinIO, optional)

Pipeline logs are backed up to S3/MinIO before local deletion (cleanup). Details: [S3 Log Backup](S3_LOG_BACKUP.md).

| Variable | Default | Description |
|----------|---------|-------------|
| `S3_BACKUP_ENABLED` | `false` | Enables S3 backup before local deletion. |
| `S3_ENDPOINT_URL` | *Empty* | S3 endpoint (e.g. `http://minio:9000`). |
| `S3_BUCKET` | *Empty* | Bucket name. |
| `S3_ACCESS_KEY` | *Empty* | Access key. |
| `S3_SECRET_ACCESS_KEY` | *Empty* | Secret access key. |
| `S3_REGION` | `us-east-1` | Region (often irrelevant for MinIO). |
| `S3_PREFIX` | `pipeline-logs` | Prefix for object keys. |
| `S3_USE_PATH_STYLE` | `true` | Path-style URLs (typical for MinIO). |
| `S3_EXPECTED_BUCKET_OWNER` | *Empty* | AWS account ID (12 digits) that must own the bucket. When set, every S3 operation is sent with `ExpectedBucketOwner`, so S3 answers `403` instead of acting on a bucket that now belongs to someone else. Leave empty for MinIO. |

Alternatively (or additionally), S3 backup parameters can be managed in the **Settings UI** under **Pipeline & Runs**: values are stored in `orchestrator_settings` (access/secret encrypted). Environment variables still apply; on startup, saved DB values are applied to the running configuration. A **connection test** is available via button or optionally **after saving** (`POST /api/settings/s3/test`, admin only).

## Security & Authentication

> [!IMPORTANT]
> These values are CRITICAL for security, especially with Docker socket access.

| Variable | Default | Description | Production |
|----------|---------|-------------|------------|
| `ENCRYPTION_KEY` | *Must be set* | Fernet key for encrypting secrets in the DB. Generate with: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` | **Required** |
| `JWT_SECRET_KEY` | `change-me-in-production` | Secret key for signing and verifying JWT tokens. Must be long and random (min. 32 characters). In production: use your own value; `change-me-in-production` is blocked. | **Required** |
| `JWT_ALGORITHM` | `HS256` | Algorithm for JWT signature (typically HS256). | HS256 |
| `JWT_ACCESS_TOKEN_MINUTES` | `15` | Access token validity in minutes (JWT lifetime, `exp` claim). Shorter lifetime reduces risk from compromised tokens. | 15 |
| `JWT_EXPIRATION_HOURS` | `24` | Session validity in the DB in hours. After expiry, "Session expired" appears; re-login required. | 24 |
| `GITHUB_CLIENT_ID` | *Empty* | OAuth App Client ID (GitHub). | **Required** (at least one provider) |
| `GITHUB_CLIENT_SECRET` | *Empty* | OAuth App Client Secret (GitHub). | **Required** (at least one provider) |
| `GOOGLE_CLIENT_ID` | *Empty* | OAuth 2.0 Client ID (Google). Callback: `{BASE_URL}/api/auth/google/callback`. | Optional |
| `GOOGLE_CLIENT_SECRET` | *Empty* | OAuth 2.0 Client Secret (Google). | Optional |
| `MICROSOFT_CLIENT_ID` | *Empty* | OAuth Client ID (Microsoft Entra ID). Callback: `{BASE_URL}/api/auth/microsoft/callback`. | Optional |
| `MICROSOFT_CLIENT_SECRET` | *Empty* | OAuth Client Secret (Microsoft Entra ID). | Optional |
| `MICROSOFT_TENANT_ID` | `common` | Tenant scoping for Microsoft OAuth (`common`, tenant ID, `organizations`, `consumers`). | Optional |
| `CUSTOM_OAUTH_CLIENT_ID` | *Empty* | OAuth Client ID for custom provider (e.g. Keycloak/Auth0). | Optional |
| `CUSTOM_OAUTH_CLIENT_SECRET` | *Empty* | OAuth Client Secret for custom provider. | Optional |
| `CUSTOM_OAUTH_AUTHORIZE_URL` | *Empty* | Authorize endpoint of the custom provider. | Optional |
| `CUSTOM_OAUTH_TOKEN_URL` | *Empty* | Token endpoint of the custom provider. | Optional |
| `CUSTOM_OAUTH_USERINFO_URL` | *Empty* | UserInfo endpoint of the custom provider. | Optional |
| `CUSTOM_OAUTH_SCOPES` | `openid email profile` | Scopes for custom OAuth. | Optional |
| `CUSTOM_OAUTH_CLAIM_ID` | `sub` | Claim for unique user ID with custom provider. | Optional |
| `CUSTOM_OAUTH_CLAIM_EMAIL` | `email` | Claim for email with custom provider. | Optional |
| `CUSTOM_OAUTH_CLAIM_NAME` | `name` | Claim for display name with custom provider. | Optional |
| `CUSTOM_OAUTH_NAME` | `Custom` | Display name of the custom provider on the login page. | Optional |
| `CUSTOM_OAUTH_ICON_URL` | *Empty* | Optional icon URL for the custom login button. | Optional |
| `SKIP_OAUTH_VERIFICATION` | *Empty* | `1`/`true`: skip HTTP verification of OAuth credentials on startup (e.g. CI/tests). The check for "at least one provider fully configured" remains active. | Optional |
| `INITIAL_ADMIN_EMAIL` | *Empty* | Email of the first admin (access without invitation, via supported OAuth provider). | **Recommended** |
| `FRONTEND_URL` / `BASE_URL` | see [OAuth (GitHub, Google, Microsoft, Custom)](/docs/oauth/readme) | For OAuth callback and invitation links. | Adjust |
| `PROXY_HEADERS_TRUSTED` | `false` | When `true`: `X-Forwarded-For` is used for rate limiting. **Only** enable when the app runs behind a trusted reverse proxy (Nginx, Traefik). When `false`, `request.client.host` is used (protection against spoofing). | With proxy: `true` |

**OAuth on startup:** At least one OAuth provider (GitHub, Google, Microsoft, or Custom) must be fully configured (each with `CLIENT_ID` and `CLIENT_SECRET`; for Custom additionally Authorize/Token/UserInfo URLs). Without this, the app will not start. On startup, configured credentials are verified via a request to the respective provider; with invalid values or redirect URI mismatch, the app will also not start.

## Notifications (Optional)

| Variable | Description |
|----------|-------------|
| `EMAIL_ENABLED` | `true` or `false` |
| `SMTP_HOST` | SMTP server hostname |
| `SMTP_PORT` | SMTP port (e.g. 587) |
| `EMAIL_RECIPIENTS` | Comma-separated list of recipients |
| `TEAMS_ENABLED` | `true` or `false` |
| `TEAMS_WEBHOOK_URL`| Webhook URL for Microsoft Teams channel |

These settings are also used for **notifications from the automatic security scan (dependency audit)**: when pip-audit runs daily and finds vulnerabilities (CVEs), email and/or Teams notifications are sent as configured above. Activation and schedule (cron) are set in the **UI under Settings → Dependencies – automatic security scan** (admins only). Details: [Dependencies and Security Scan](/docs/pipelines/abhaengigkeiten-sicherheit).
