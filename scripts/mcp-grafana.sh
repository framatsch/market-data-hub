#!/usr/bin/env bash
# Startet den Grafana MCP-Server (mcp-grafana via uvx).
# Gemeinsamer Einstiegspunkt für Claude Code, OpenCode, Gemini CLI und VS Code Copilot.
#
# Lädt Variablen aus <repo-root>/.env (nicht eingecheckt), z.B.:
#   GRAFANA_URL=https://grafana.framas.cloud
#   GRAFANA_SERVICE_ACCOUNT_TOKEN=glsa_...
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# .env laden – bereits gesetzte (nicht-leere) Umgebungsvariablen haben Vorrang.
if [[ -f "$REPO_ROOT/.env" ]]; then
  while IFS='=' read -r key value || [[ -n "$key" ]]; do
    key="${key#export }"
    [[ -z "$key" || "$key" == \#* ]] && continue
    [[ -n "${!key:-}" ]] && continue
    value="${value%\"}"; value="${value#\"}"
    value="${value%\'}"; value="${value#\'}"
    export "$key=$value"
  done < "$REPO_ROOT/.env"
fi

export GRAFANA_URL="${GRAFANA_URL:-https://grafana.framas.cloud}"

if [[ -z "${GRAFANA_SERVICE_ACCOUNT_TOKEN:-}" ]]; then
  echo "mcp-grafana: GRAFANA_SERVICE_ACCOUNT_TOKEN fehlt (in $REPO_ROOT/.env setzen)" >&2
  exit 1
fi

exec uvx mcp-grafana "$@"
