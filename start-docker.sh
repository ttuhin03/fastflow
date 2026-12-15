#!/bin/bash

# Fast-Flow Orchestrator - Docker Start-Skript
# Dieses Skript startet die Anwendung in Docker

set -e

echo "🐳 Fast-Flow Orchestrator - Docker Start"
echo "=========================================="
echo ""

# Prüfe ob wir im richtigen Verzeichnis sind
if [ ! -f "docker-compose.yaml" ]; then
    echo "❌ Fehler: Bitte führe dieses Skript im Projekt-Root aus"
    exit 1
fi

# Prüfe Docker & Docker Compose >= v5
if ! docker ps > /dev/null 2>&1; then
    echo "❌ Fehler: Docker läuft nicht. Bitte starte Docker Desktop."
    exit 1
fi
COMPOSE_VERSION="$(docker compose version --short 2>/dev/null | sed 's/^v//')"
COMPOSE_MAJOR="${COMPOSE_VERSION%%.*}"
if [[ -z "$COMPOSE_MAJOR" ]] || ! [[ "$COMPOSE_MAJOR" =~ ^[0-9]+$ ]] || (( COMPOSE_MAJOR < 5 )); then
    echo "❌ Fehler: Docker Compose v5+ erforderlich (gefunden: ${COMPOSE_VERSION:-nicht installiert})."
    exit 1
fi
echo "✅ Docker & Docker Compose v${COMPOSE_VERSION} laufen"

# Prüfe .env-Datei
if [ ! -f ".env" ]; then
    echo "⚠️  .env-Datei nicht gefunden. Erstelle sie aus .env.example..."
    cp .env.example .env
    
    # Generiere ENCRYPTION_KEY falls nicht vorhanden
    if ! grep -q "ENCRYPTION_KEY=" .env || grep -q "ENCRYPTION_KEY=your-fernet-key-here" .env; then
        echo "🔑 Generiere ENCRYPTION_KEY..."
        # Versuche Key zu generieren (mit Docker, falls Python nicht verfügbar)
        if command -v python3 &> /dev/null; then
            if python3 -c "from cryptography.fernet import Fernet" 2>/dev/null; then
                KEY=$(python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
                if [[ "$OSTYPE" == "darwin"* ]]; then
                    sed -i '' "s|ENCRYPTION_KEY=.*|ENCRYPTION_KEY=$KEY|" .env
                else
                    sed -i "s|ENCRYPTION_KEY=.*|ENCRYPTION_KEY=$KEY|" .env
                fi
                echo "✅ ENCRYPTION_KEY generiert und in .env gespeichert"
            else
                echo "⚠️  cryptography nicht installiert. Verwende Docker zum Generieren..."
                KEY=$(docker run --rm python:3.11-slim python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" 2>/dev/null || echo "")
                if [ ! -z "$KEY" ]; then
                    if [[ "$OSTYPE" == "darwin"* ]]; then
                        sed -i '' "s|ENCRYPTION_KEY=.*|ENCRYPTION_KEY=$KEY|" .env
                    else
                        sed -i "s|ENCRYPTION_KEY=.*|ENCRYPTION_KEY=$KEY|" .env
                    fi
                    echo "✅ ENCRYPTION_KEY generiert (via Docker) und in .env gespeichert"
                else
                    echo "⚠️  Konnte ENCRYPTION_KEY nicht generieren. Bitte setze ihn manuell in .env"
                fi
            fi
        else
            echo "⚠️  Python3 nicht gefunden. Verwende Docker zum Generieren..."
            KEY=$(docker run --rm python:3.11-slim python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" 2>/dev/null || echo "")
            if [ ! -z "$KEY" ]; then
                if [[ "$OSTYPE" == "darwin"* ]]; then
                    sed -i '' "s|ENCRYPTION_KEY=.*|ENCRYPTION_KEY=$KEY|" .env
                else
                    sed -i "s|ENCRYPTION_KEY=.*|ENCRYPTION_KEY=$KEY|" .env
                fi
                echo "✅ ENCRYPTION_KEY generiert (via Docker) und in .env gespeichert"
            else
                echo "⚠️  Konnte ENCRYPTION_KEY nicht generieren. Bitte setze ihn manuell in .env"
            fi
        fi
    fi
fi
echo "✅ .env-Datei vorhanden"

append_env_value() {
    printf '\n%s=%s\n' "$1" "$2" >> .env
}

FASTFLOW_UID="${FASTFLOW_UID:-$(sed -n 's/^FASTFLOW_UID=//p' .env | tail -n 1)}"
FASTFLOW_GID="${FASTFLOW_GID:-$(sed -n 's/^FASTFLOW_GID=//p' .env | tail -n 1)}"
FASTFLOW_UID="${FASTFLOW_UID:-${SUDO_UID:-$(id -u)}}"
FASTFLOW_GID="${FASTFLOW_GID:-${SUDO_GID:-$(id -g)}}"
if [[ ! "$FASTFLOW_UID" =~ ^[1-9][0-9]*$ ]] || [[ ! "$FASTFLOW_GID" =~ ^[1-9][0-9]*$ ]]; then
    echo "❌ FASTFLOW_UID und FASTFLOW_GID müssen positive numerische IDs sein."
    exit 1
fi
export FASTFLOW_UID FASTFLOW_GID
grep -q '^FASTFLOW_UID=.' .env || append_env_value FASTFLOW_UID "$FASTFLOW_UID"
grep -q '^FASTFLOW_GID=.' .env || append_env_value FASTFLOW_GID "$FASTFLOW_GID"

# Erstelle Verzeichnisse (für Volume-Mounts)
echo "📁 Erstelle Verzeichnisse..."
for directory_var in PIPELINES_DIR LOGS_DIR DATA_DIR UV_CACHE_DIR; do
    if ! grep -q "^$directory_var=." .env; then
        default_value=$(sed -n "s/^$directory_var=//p" .env.example | tail -n 1)
        if [[ -z "$default_value" ]]; then
            echo "❌ Kein Default für $directory_var in .env.example gefunden."
            exit 1
        fi
        append_env_value "$directory_var" "$default_value"
    fi
done
PIPELINES_DIR="${PIPELINES_DIR:-$(sed -n 's/^PIPELINES_DIR=//p' .env | tail -n 1)}"
LOGS_DIR="${LOGS_DIR:-$(sed -n 's/^LOGS_DIR=//p' .env | tail -n 1)}"
DATA_DIR="${DATA_DIR:-$(sed -n 's/^DATA_DIR=//p' .env | tail -n 1)}"
UV_CACHE_DIR="${UV_CACHE_DIR:-$(sed -n 's/^UV_CACHE_DIR=//p' .env | tail -n 1)}"
export PIPELINES_DIR LOGS_DIR DATA_DIR UV_CACHE_DIR
mkdir -p \
    "$PIPELINES_DIR" \
    "$LOGS_DIR" \
    "$DATA_DIR" \
    "$UV_CACHE_DIR" \
    "$DATA_DIR/uv_python"
for volume_dir in \
    "$PIPELINES_DIR" \
    "$LOGS_DIR" \
    "$DATA_DIR" \
    "$UV_CACHE_DIR" \
    "$DATA_DIR/uv_python"; do
    volume_uid=$(stat -c %u "$volume_dir" 2>/dev/null || stat -f %u "$volume_dir")
    volume_gid=$(stat -c %g "$volume_dir" 2>/dev/null || stat -f %g "$volume_dir")
    if [[ "$volume_uid" != "$FASTFLOW_UID" ]] || [[ "$volume_gid" != "$FASTFLOW_GID" ]]; then
        echo "❌ $volume_dir gehört nicht zu FASTFLOW_UID:FASTFLOW_GID ($FASTFLOW_UID:$FASTFLOW_GID)."
        echo "   Besitzer einmalig korrigieren: chown -R $FASTFLOW_UID:$FASTFLOW_GID \"$volume_dir\""
        exit 1
    fi
done
echo "✅ Verzeichnisse erstellt"

# Baue Docker-Images (falls nötig)
echo "🔨 Baue Docker-Images (falls nötig)..."
docker compose build

# Starte Container
echo "🚀 Starte Container..."
docker compose up -d

echo ""
echo "========================================"
echo "✅ Container gestartet!"
echo ""
echo "📝 Nächste Schritte:"
echo "   1. Warte 10-20 Sekunden bis die Anwendung startet"
echo "   2. Öffne im Browser (default is 8000): http://localhost:8000"
echo "   3. Doku: http://localhost:3001"
echo "   4. Login: Mit GitHub (siehe .env: GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, INITIAL_ADMIN_EMAIL)"
echo ""
echo "💡 Development-Modus (Frontend + Backend getrennt):"
echo "   docker-compose -f docker-compose.dev.yaml up"
echo ""
echo "💡 Nützliche Befehle:"
echo "   - Logs ansehen: docker-compose logs -f orchestrator"
echo "   - Container stoppen: docker-compose down"
echo "   - Container neu starten: docker-compose restart"
echo "   - Status prüfen: docker-compose ps"
echo ""

# Zeige Logs (optional)
read -p "Logs jetzt anzeigen? (j/n) " -n 1 -r
echo
if [[ $REPLY =~ ^[JjYy]$ ]]; then
    docker compose logs -f orchestrator
fi
