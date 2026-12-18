#!/usr/bin/env bash
set -euo pipefail

# Installs a local hourly crontab job on Linux/macOS to run monitor.py every hour at :00.
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${REPO_DIR}/.venv/bin/python"
TARGET_URL="${1:-https://docfloyd.art}"
CRON_TAG="# docfloyd-hourly-monitor"
CRON_LINE="0 * * * * cd ${REPO_DIR} && ${PYTHON_BIN} ${REPO_DIR}/monitor.py --url '${TARGET_URL}' --output-dir '${REPO_DIR}' >> '${REPO_DIR}/cron.log' 2>&1 ${CRON_TAG}"

if ! command -v crontab >/dev/null 2>&1; then
  echo "Error: crontab is not available on this host." >&2
  exit 1
fi

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "Error: Virtual environment not found at ${PYTHON_BIN}. Run: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/playwright install chromium" >&2
  exit 1
fi

(crontab -l 2>/dev/null | grep -v "${CRON_TAG}" || true; echo "${CRON_LINE}") | crontab -
echo "Installed hourly cron job:"
crontab -l | grep "${CRON_TAG}"
