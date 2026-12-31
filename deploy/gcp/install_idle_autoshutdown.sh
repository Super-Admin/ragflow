#!/usr/bin/env bash
# Idempotent installer for Zhishi RAGFlow GCP VM Idle Auto-Shutdown Watchdog (Layer 1)
#
# Installs:
#   - /usr/local/bin/zhishi-idle-watchdog.sh
#   - /etc/default/zhishi-idle-watchdog           (default: IDLE_MINUTES=120)
#   - /etc/systemd/system/zhishi-idle-watchdog.service
#   - /etc/systemd/system/zhishi-idle-watchdog.timer  (runs every 5 minutes)
#   - /etc/docker/daemon.json ("shutdown-timeout": 45) for clean DB/ES flush on poweroff
#
# Usage:
#   sudo bash deploy/gcp/install_idle_autoshutdown.sh [--idle-minutes 120] [--grace-minutes 30] [--cpu-busy-pct 15]
#   sudo bash deploy/gcp/install_idle_autoshutdown.sh --uninstall

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_WATCHDOG="${SCRIPT_DIR}/zhishi_idle_watchdog.sh"

INSTALL_BIN="/usr/local/bin/zhishi-idle-watchdog.sh"
CONFIG_FILE="/etc/default/zhishi-idle-watchdog"
SERVICE_FILE="/etc/systemd/system/zhishi-idle-watchdog.service"
TIMER_FILE="/etc/systemd/system/zhishi-idle-watchdog.timer"
STATE_DIR="/var/lib/zhishi-idle-watchdog"
LOG_FILE="/var/log/zhishi-idle-watchdog.log"

IDLE_MINUTES="120"
GRACE_MINUTES="30"
CPU_BUSY_PCT="15"
LOAD5_BUSY="0.80"
UNINSTALL="0"

usage() {
  cat <<'EOF'
Usage: sudo bash deploy/gcp/install_idle_autoshutdown.sh [OPTIONS]

Options:
  --idle-minutes N    Minutes of continuous inactivity before graceful poweroff (default: 120; e.g. 45, 90, 120)
  --grace-minutes N   Minutes after VM boot before idle checks can shut down (default: 30)
  --cpu-busy-pct N    CPU % threshold treated as active background work (default: 15)
  --uninstall         Stop, disable, and remove the watchdog systemd units and binary
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --idle-minutes)
      IDLE_MINUTES="${2:-}"
      shift 2
      ;;
    --grace-minutes)
      GRACE_MINUTES="${2:-}"
      shift 2
      ;;
    --cpu-busy-pct)
      CPU_BUSY_PCT="${2:-}"
      shift 2
      ;;
    --uninstall)
      UNINSTALL="1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown argument: $1" >&2
      usage
      exit 1
      ;;
  esac
done

SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
  else
    echo "[ERROR] Root privileges or sudo required." >&2
    exit 1
  fi
fi

log() {
  printf '[idle-install] %s\n' "$*"
}

if [[ "${UNINSTALL}" == "1" ]]; then
  log "Removing zhishi-idle-watchdog timer and service..."
  ${SUDO} systemctl disable --now zhishi-idle-watchdog.timer 2>/dev/null || true
  ${SUDO} systemctl stop zhishi-idle-watchdog.service 2>/dev/null || true
  ${SUDO} rm -f "${TIMER_FILE}" "${SERVICE_FILE}" "${INSTALL_BIN}" "${CONFIG_FILE}"
  ${SUDO} rm -rf "${STATE_DIR}"
  ${SUDO} systemctl daemon-reload
  log "Uninstalled cleanly."
  exit 0
fi

for num_var in IDLE_MINUTES GRACE_MINUTES CPU_BUSY_PCT; do
  val="${!num_var}"
  if ! [[ "${val}" =~ ^[0-9]+$ ]] || [[ "${val}" -lt 1 ]]; then
    echo "[ERROR] ${num_var} must be a positive integer, got: ${val}" >&2
    exit 1
  fi
done

if [[ ! -f "${SOURCE_WATCHDOG}" ]]; then
  echo "[ERROR] Missing ${SOURCE_WATCHDOG}" >&2
  exit 1
fi

log "Installing ${INSTALL_BIN}..."
${SUDO} install -m 0755 "${SOURCE_WATCHDOG}" "${INSTALL_BIN}"

log "Writing ${CONFIG_FILE} (IDLE_MINUTES=${IDLE_MINUTES}, GRACE_MINUTES=${GRACE_MINUTES}, CPU_BUSY_PCT=${CPU_BUSY_PCT})..."
${SUDO} tee "${CONFIG_FILE}" >/dev/null <<EOF
# Managed by deploy/gcp/install_idle_autoshutdown.sh
IDLE_MINUTES=${IDLE_MINUTES}
GRACE_MINUTES=${GRACE_MINUTES}
CPU_BUSY_PCT=${CPU_BUSY_PCT}
LOAD5_BUSY=${LOAD5_BUSY}
KEEP_ALIVE_FILE=/tmp/keep-alive
STATE_DIR=${STATE_DIR}
LOG_FILE=${LOG_FILE}
RAGFLOW_CONTAINER=docker-ragflow-cpu-1
MCP_CONTAINER=ragflow-compliance-mcp
MCP_LOOKBACK=6m
EOF
${SUDO} chmod 0644 "${CONFIG_FILE}"

${SUDO} mkdir -p "${STATE_DIR}"
${SUDO} touch "${LOG_FILE}"

# Ensure dockerd gives containers 45s to flush cleanly on systemd poweroff
# (avoids `docker stop`, preserving `restart: unless-stopped` on next VM Start)
if command -v python3 >/dev/null 2>&1; then
  log "Ensuring /etc/docker/daemon.json has shutdown-timeout >= 45..."
  ${SUDO} mkdir -p /etc/docker
  ${SUDO} python3 - <<'PY'
import json
from pathlib import Path

p = Path("/etc/docker/daemon.json")
data = {}
if p.exists():
    raw = p.read_text(encoding="utf-8").strip()
    if raw:
        data = json.loads(raw)
if int(data.get("shutdown-timeout", 0)) < 45:
    data["shutdown-timeout"] = 45
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print("[idle-install] Updated /etc/docker/daemon.json (shutdown-timeout=45; effective on next dockerd reload/boot).")
else:
    print("[idle-install] /etc/docker/daemon.json already has shutdown-timeout >= 45.")
PY
fi

log "Installing systemd unit ${SERVICE_FILE} and timer ${TIMER_FILE}..."
${SUDO} tee "${SERVICE_FILE}" >/dev/null <<EOF
[Unit]
Description=Zhishi RAGFlow Idle Auto-Shutdown Watchdog
After=network-online.target docker.service

[Service]
Type=oneshot
ExecStart=${INSTALL_BIN}
EOF

${SUDO} tee "${TIMER_FILE}" >/dev/null <<EOF
[Unit]
Description=Run Zhishi RAGFlow Idle Auto-Shutdown Watchdog every 5 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
AccuracySec=30s
Unit=zhishi-idle-watchdog.service

[Install]
WantedBy=timers.target
EOF

${SUDO} systemctl daemon-reload
${SUDO} systemctl enable --now zhishi-idle-watchdog.timer

# Seed initial timer state so install starts at 0m idle cleanly
${SUDO} "${INSTALL_BIN}" --reset

log "Installed and enabled zhishi-idle-watchdog.timer (IDLE_MINUTES=${IDLE_MINUTES})."
log "Running immediate --dry-run check:"
${SUDO} "${INSTALL_BIN}" --dry-run

cat <<EOF

===========================================================================
[Zhishi Idle Auto-Shutdown Ready]
  - Threshold     : ${IDLE_MINUTES} minutes of continuous inactivity (boot grace: ${GRACE_MINUTES}m)
  - Check cadence : every 5 minutes via systemd timer
  - Pause anytime : touch /tmp/keep-alive   (resume: rm -f /tmp/keep-alive)
  - Dry-run check : sudo ${INSTALL_BIN} --dry-run
  - Watchdog logs : tail -n 30 ${LOG_FILE}
  - Change timeout: sudo bash deploy/gcp/install_idle_autoshutdown.sh --idle-minutes 90
  - Uninstall     : sudo bash deploy/gcp/install_idle_autoshutdown.sh --uninstall
===========================================================================
EOF
