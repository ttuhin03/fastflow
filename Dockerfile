# Dockerfile für Fast-Flow Orchestrator
#
# Dieses Dockerfile erstellt ein Container-Image für den Orchestrator,
# der Pipeline-Container verwaltet und ausführt.
#
# Multi-Stage Build:
# 1. Stage: React-Frontend bauen
# 2. Stage: Python-Backend mit statischem Frontend

# Stage 1: React-Frontend Build
# Nutzt npm workspaces (Root package-lock.json) für konsistente Dependencies
# Node 24 (LTS): die Frontend-devDependencies verlangen inzwischen mehr als 20 —
# jsdom 30 etwa ^22.22.2 || ^24.15.0 || >=26. Der Build lief auf 20 nur noch,
# weil er jsdom nicht lädt; npm ci hat dafür EBADENGINE-Warnungen ausgegeben.
FROM node:24-slim AS frontend-builder

WORKDIR /app
COPY package.json package-lock.json ./
COPY frontend/package.json ./frontend/
COPY VERSION ./VERSION

# VITE_DOCS_URL: /doku = Docusaurus (kein Konflikt mit FastAPI /docs)
ARG VITE_DOCS_URL=/doku
ENV VITE_DOCS_URL=$VITE_DOCS_URL

# Frontend-Workspace installieren (inkl. Test-Deps für Build-Toolchain)
RUN npm ci --workspace=fastflow-frontend

# Frontend-Code kopieren und bauen
COPY frontend/ ./frontend/
RUN npm run build --workspace=fastflow-frontend

# Stage 1b: Docusaurus-Docs Build (für /docs unter FastAPI)
FROM node:24-slim AS docs-builder
WORKDIR /app
COPY package.json package-lock.json ./
COPY docs/package.json ./docs/
RUN npm ci --workspace=docs
COPY docs/ ./docs/
# baseUrl /doku/ (nicht /docs – kollidiert mit FastAPI Swagger)
ENV BASE_URL=/doku/
RUN npm run build --workspace=docs

# Stage 2: Python-Backend (Bookworm = stable Debian, zuverlässigere Mirrors als trixie)
FROM python:3.11-slim-bookworm

# Metadaten
LABEL maintainer="Fast-Flow Orchestrator"
LABEL description="Workflow-Orchestrierungstool für schnelle, isolierte Pipeline-Ausführungen"

# Arbeitsverzeichnis setzen
WORKDIR /app

# System-Dependencies installieren (mit Retry bei transienten Netzwerkfehlern)
# openssh-client: für Git-Sync per SSH/Deploy-Key (GIT_SSH_COMMAND)
# apt-get upgrade zieht Security-Patches der Basis-Layer (u. a. libgnutls30
# CVE-2026-42010 / CVE-2026-33845) nach.
RUN for i in 1 2 3; do \
    (apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        git curl ca-certificates openssh-client \
    && rm -rf /var/lib/apt/lists/*) && break; \
    sleep 10; \
    done

# Build-Tools patchen: wheel (CVE-2026-24049) und setuptools (Path Traversal in
# PackageIndex CVE-2025-47273, fixed 78.1.1; vendored jaraco.context
# CVE-2026-23949, fixed 80.9.0) auf sichere Versionen anheben. Das Base-Image
# python:3.11-slim liefert ein älteres setuptools mit.
# Der Floor ist zusätzlich in requirements.txt gepinnt.
RUN pip install --no-cache-dir --upgrade "pip>=25.2" "setuptools>=80.9.0" "wheel>=0.46.2"

# Python-Dependencies installieren (inkl. uv für Pre-Heating: uv pip compile)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir uv


# App-Code kopieren
COPY app/ ./app/
COPY scripts/ ./scripts/
COPY alembic.ini .
COPY alembic/ ./alembic/
COPY VERSION .

# Static-Files vom Frontend-Build kopieren
COPY --from=frontend-builder /app/frontend/dist ./static

# Docusaurus-Docs unter /docs ausliefern
COPY --from=docs-builder /app/docs/build ./static/docs

# Pipelines (werden bei ENVIRONMENT=development in leeres /app/pipelines kopiert)
COPY pipelines/ ./pipelines-seed/

# Entrypoint: Migrationen, dann uvicorn
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh

# Non-root User anlegen (Standard 1001:1001 für K8s; per Build-Arg an Host-UID/GID anpassbar)
ARG FASTFLOW_UID=1001
ARG FASTFLOW_GID=1001
RUN groupadd -o -g "${FASTFLOW_GID}" fastflow \
    && useradd -o -u "${FASTFLOW_UID}" -g "${FASTFLOW_GID}" -d /tmp -s /sbin/nologin fastflow \
    && chown -R "${FASTFLOW_UID}:${FASTFLOW_GID}" /app

ENV HOME=/tmp \
    USER=fastflow \
    LOGNAME=fastflow
USER fastflow

# Exponiere Port für FastAPI
EXPOSE 8000

# Health-Check (optional, für Docker Compose)
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Zuerst alembic upgrade head, dann uvicorn
CMD ["./entrypoint.sh"]
