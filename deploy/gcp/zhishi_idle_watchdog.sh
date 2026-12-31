#!/usr/bin/env bash
# Zhishi RAGFlow GCP VM Idle Auto-Shutdown Watchdog (Layer 1 Defense)
#
# Checks whether the VM has had zero real user/business activity for IDLE_MINUTES
# (default: 120 minutes). Designed for GCP Compute Engine Ubuntu 22.04/24.04 VMs.
#
# Key safeguards:
#   1. Boot grace period (default 30m): never shuts down right after VM Start.
#   2. Manual override lock: `touch /tmp/keep-alive` pauses auto-shutdown.
#   3. Active SSH sessions (`who`) always keep the VM awake.
#   4. Background heavy work (DeepDoc PDF parsing / RAGAS eval: CPU >= 15% or load5 >= 0.80) keeps VM awake.
#   5. Smart traffic filter: counts authenticated RAGFlow (/v1/, /api/v1/) and signed MCP (/mcp, /sse)
#      2xx/3xx requests while ignoring 127.0.0.1 Docker healthchecks, /healthz, login-page probes,
#      and public port-80 401/404 scanner bots.
#   6. Preserves Docker `restart: unless-stopped`: triggers `sync && systemctl poweroff` (NOT `docker stop`)
#      so `dockerd` gracefully flushes containers via SIGTERM AND all 6 containers auto-start on next VM Start.
#
# Usage:
#   sudo /usr/local/bin/zhishi-idle-watchdog.sh [--dry-run] [--reset] [--idle-minutes N]

set -euo pipefail

CONFIG_FILE="/etc/default/zhishi-idle-watchdog"
if [[ -r "${CONFIG_FILE}" ]]; then
  # shellcheck disable=SC1090
  source "${CONFIG_FILE}"
fi

IDLE_MINUTES="${IDLE_MINUTES:-120}"
GRACE_MINUTES="${GRACE_MINUTES:-30}"
CPU_BUSY_PCT="${CPU_BUSY_PCT:-15}"
LOAD5_BUSY="${LOAD5_BUSY:-0.80}"
KEEP_ALIVE_FILE="${KEEP_ALIVE_FILE:-/tmp/keep-alive}"
STATE_DIR="${STATE_DIR:-/var/lib/zhishi-idle-watchdog}"
LOG_FILE="${LOG_FILE:-/var/log/zhishi-idle-watchdog.log}"
RAGFLOW_CONTAINER="${RAGFLOW_CONTAINER:-docker-ragflow-cpu-1}"
MCP_CONTAINER="${MCP_CONTAINER:-ragflow-compliance-mcp}"
MCP_LOOKBACK="${MCP_LOOKBACK:-6m}"

DRY_RUN="0"
RESET_ONLY="0"

usage() {
  cat <<'EOF'
Usage: zhishi-idle-watchdog.sh [OPTIONS]

Options:
  --dry-run            Evaluate all activity probes and print status without mutating state or shutting down
  --reset              Reset idle timer to 0 now (equivalent to recording activity)
  --idle-minutes N     Override idle threshold in minutes (default: 120)
  --grace-minutes N    Override boot grace period in minutes (default: 30)
  --cpu-busy-pct N     Override CPU busy threshold percent (default: 15)
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN="1"
      shift
      ;;
    --reset)
      RESET_ONLY="1"
      shift
      ;;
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

for num_var in IDLE_MINUTES GRACE_MINUTES CPU_BUSY_PCT; do
  val="${!num_var}"
  if ! [[ "${val}" =~ ^[0-9]+$ ]] || [[ "${val}" -lt 1 ]]; then
    echo "[ERROR] ${num_var} must be a positive integer, got: ${val}" >&2
    exit 1
  fi
done

log_line() {
  local ts msg
  ts="$(date '+%Y-%m-%d %H:%M:%S %Z')"
  msg="[${ts}] $*"
  if [[ "${DRY_RUN}" == "1" ]]; then
    printf '%s\n' "${msg}"
  else
    mkdir -p "$(dirname "${LOG_FILE}")" 2>/dev/null || true
    printf '%s\n' "${msg}" | tee -a "${LOG_FILE}" >/dev/null 2>&1 || printf '%s\n' "${msg}"
  fi
}

STATE_FILE="${STATE_DIR}/last_active_epoch"
NGINX_CURSOR_FILE="${STATE_DIR}/nginx.cursor"
NOW_EPOCH="$(date +%s)"

if [[ "${RESET_ONLY}" == "1" ]]; then
  mkdir -p "${STATE_DIR}"
  printf '%s\n' "${NOW_EPOCH}" > "${STATE_FILE}"
  log_line "RESET idle timer to now (epoch=${NOW_EPOCH})."
  exit 0
fi

get_uptime_seconds() {
  if [[ -r /proc/uptime ]]; then
    awk '{print int($1)}' /proc/uptime
  else
    echo "0"
  fi
}

get_ssh_session_count() {
  who 2>/dev/null | awk 'NF > 0 {c++} END {print c + 0}'
}

get_load5() {
  if [[ -r /proc/loadavg ]]; then
    awk '{print $2}' /proc/loadavg
  else
    echo "0.00"
  fi
}

get_host_cpu_pct() {
  if [[ ! -r /proc/stat ]]; then
    echo "0"
    return
  fi
  local line1 line2
  line1="$(awk '/^cpu / {print $2,$3,$4,$5,$6,$7,$8}' /proc/stat)"
  sleep 1
  line2="$(awk '/^cpu / {print $2,$3,$4,$5,$6,$7,$8}' /proc/stat)"
  awk -v a="${line1}" -v b="${line2}" 'BEGIN {
    split(a, x, " "); split(b, y, " ");
    idle1 = x[4] + x[5]; idle2 = y[4] + y[5];
    tot1 = 0; tot2 = 0;
    for (i = 1; i <= 7; i++) { tot1 += x[i]; tot2 += y[i]; }
    dt = tot2 - tot1; di = idle2 - idle1;
    if (dt <= 0) { print 0; exit; }
    printf "%d\n", int(((dt - di) * 100) / dt + 0.5);
  }'
}

get_ragflow_cpu_pct() {
  if ! command -v docker >/dev/null 2>&1; then
    echo "0"
    return
  fi
  if [[ "$(docker inspect -f '{{.State.Running}}' "${RAGFLOW_CONTAINER}" 2>/dev/null || echo false)" != "true" ]]; then
    echo "0"
    return
  fi
  local raw
  raw="$(docker stats --no-stream --format '{{.CPUPerc}}' "${RAGFLOW_CONTAINER}" 2>/dev/null | tr -d '%' || echo "0")"
  awk -v v="${raw:-0}" 'BEGIN { printf "%d\n", int(v + 0.5) }'
}

count_nginx_business_hits() {
  if ! command -v docker >/dev/null 2>&1; then
    echo "0"
    return
  fi
  if [[ "$(docker inspect -f '{{.State.Running}}' "${RAGFLOW_CONTAINER}" 2>/dev/null || echo false)" != "true" ]]; then
    echo "0"
    return
  fi

  local stat_out cur_inode cur_size prev_inode prev_size
  stat_out="$(docker exec "${RAGFLOW_CONTAINER}" stat -c '%i %s' /var/log/nginx/access.log 2>/dev/null || true)"
  if [[ -z "${stat_out}" ]]; then
    echo "0"
    return
  fi
  cur_inode="$(awk '{print $1}' <<<"${stat_out}")"
  cur_size="$(awk '{print $2}' <<<"${stat_out}")"

  prev_inode=""
  prev_size=0
  if [[ -r "${NGINX_CURSOR_FILE}" ]]; then
    prev_inode="$(awk '{print $1}' "${NGINX_CURSOR_FILE}" 2>/dev/null || true)"
    prev_size="$(awk '{print $2}' "${NGINX_CURSOR_FILE}" 2>/dev/null || echo 0)"
  fi

  local new_bytes=""
  if [[ "${prev_inode}" == "${cur_inode}" && "${cur_size}" -gt "${prev_size}" ]]; then
    local delta=$((cur_size - prev_size))
    # Cap per-tick scan to last 2 MiB to stay lightweight under heavy load
    local start_pos=$((prev_size + 1))
    if [[ "${delta}" -gt 2097152 ]]; then
      start_pos=$((cur_size - 2097152 + 1))
      delta=2097152
    fi
    new_bytes="$(docker exec "${RAGFLOW_CONTAINER}" tail -c +"${start_pos}" /var/log/nginx/access.log 2>/dev/null | head -c "${delta}" || true)"
  elif [[ -n "${prev_inode}" && "${prev_inode}" != "${cur_inode}" && "${cur_size}" -gt 0 ]]; then
    # Log rotated or container recreated: scan tail of new log
    new_bytes="$(docker exec "${RAGFLOW_CONTAINER}" tail -n 200 /var/log/nginx/access.log 2>/dev/null || true)"
  fi

  if [[ "${DRY_RUN}" != "1" ]]; then
    mkdir -p "${STATE_DIR}"
    printf '%s %s\n' "${cur_inode}" "${cur_size}" > "${NGINX_CURSOR_FILE}"
  fi

  if [[ -z "${new_bytes}" ]]; then
    echo "0"
    return
  fi

  # Count only real business requests:
  # - Exclude loopback 127.0.0.1 / ::1
  # - Require HTTP 2xx or 3xx status (ignores 400/401/403/404/444 bot probes)
  # - Require /v1/ or /api/v1/ path (ignores GET /, /login, /.env, /wp-login.php)
  # - Exclude unauthenticated health/login-channel probes
  printf '%s\n' "${new_bytes}" | awk '
    BEGIN { hits = 0 }
    {
      ip = $1
      if (ip == "127.0.0.1" || ip == "::1") next
      q1 = index($0, "\"")
      if (q1 == 0) next
      rest = substr($0, q1 + 1)
      q2 = index(rest, "\"")
      if (q2 == 0) next
      req = substr(rest, 1, q2 - 1)
      after = substr(rest, q2 + 1)
      sub(/^[ \t]+/, "", after)
      split(after, f, /[ \t]+/)
      status = f[1] + 0
      if (status < 200 || status >= 400) next
      split(req, r, /[ \t]+/)
      path = r[2]
      sub(/\?.*$/, "", path)
      if (path !~ /^\/(v1|api\/v1)\//) next
      if (path == "/v1/system/healthz" || path == "/v1/system/ping" || path == "/v1/system/config") next
      if (path == "/api/v1/system/config" || path == "/api/v1/auth/login/channels") next
      hits++
    }
    END { print hits + 0 }
  '
}

count_mcp_business_hits() {
  if ! command -v docker >/dev/null 2>&1; then
    echo "0"
    return
  fi
  if [[ "$(docker inspect -f '{{.State.Running}}' "${MCP_CONTAINER}" 2>/dev/null || echo false)" != "true" ]]; then
    echo "0"
    return
  fi
  docker logs --since "${MCP_LOOKBACK}" "${MCP_CONTAINER}" 2>&1 | awk '
    BEGIN { hits = 0 }
    /\/health/ { next }
    / 401 / || / 403 / || / 404 / { next }
    (/\/mcp/ || /\/sse/ || /\/messages/) && (/ 200 / || / 202 /) { hits++ }
    END { print hits + 0 }
  '
}

UPTIME_SEC="$(get_uptime_seconds)"
SSH_COUNT="$(get_ssh_session_count)"
LOAD5="$(get_load5)"
HOST_CPU_PCT="$(get_host_cpu_pct)"
RAGFLOW_CPU_PCT="$(get_ragflow_cpu_pct)"
NGINX_HITS="$(count_nginx_business_hits)"
MCP_HITS="$(count_mcp_business_hits)"

ACTIVE_REASONS=()

if [[ "${UPTIME_SEC}" -lt $((GRACE_MINUTES * 60)) ]]; then
  ACTIVE_REASONS+=("boot_grace(${UPTIME_SEC}s<${GRACE_MINUTES}m)")
fi
if [[ -f "${KEEP_ALIVE_FILE}" ]]; then
  ACTIVE_REASONS+=("keep_alive(${KEEP_ALIVE_FILE})")
fi
if [[ "${SSH_COUNT}" -gt 0 ]]; then
  ACTIVE_REASONS+=("ssh_sessions(${SSH_COUNT})")
fi
if [[ "${HOST_CPU_PCT}" -ge "${CPU_BUSY_PCT}" ]]; then
  ACTIVE_REASONS+=("host_cpu(${HOST_CPU_PCT}%>=${CPU_BUSY_PCT}%)")
fi
if [[ "${RAGFLOW_CPU_PCT}" -ge "${CPU_BUSY_PCT}" ]]; then
  ACTIVE_REASONS+=("ragflow_cpu(${RAGFLOW_CPU_PCT}%>=${CPU_BUSY_PCT}%)")
fi
if awk -v l="${LOAD5}" -v t="${LOAD5_BUSY}" 'BEGIN { exit !(l >= t) }'; then
  ACTIVE_REASONS+=("load5(${LOAD5}>=${LOAD5_BUSY})")
fi
if [[ "${NGINX_HITS}" -gt 0 ]]; then
  ACTIVE_REASONS+=("nginx_api_hits(${NGINX_HITS})")
fi
if [[ "${MCP_HITS}" -gt 0 ]]; then
  ACTIVE_REASONS+=("mcp_hits(${MCP_HITS})")
fi

LAST_ACTIVE_EPOCH=""
if [[ -r "${STATE_FILE}" ]]; then
  LAST_ACTIVE_EPOCH="$(cat "${STATE_FILE}" 2>/dev/null || true)"
fi
if ! [[ "${LAST_ACTIVE_EPOCH}" =~ ^[0-9]+$ ]]; then
  LAST_ACTIVE_EPOCH="${NOW_EPOCH}"
  if [[ "${DRY_RUN}" != "1" ]]; then
    mkdir -p "${STATE_DIR}"
    printf '%s\n' "${NOW_EPOCH}" > "${STATE_FILE}"
  fi
fi

if [[ "${#ACTIVE_REASONS[@]}" -gt 0 ]]; then
  REASONS_STR="$(IFS=','; echo "${ACTIVE_REASONS[*]}")"
  if [[ "${DRY_RUN}" != "1" ]]; then
    mkdir -p "${STATE_DIR}"
    printf '%s\n' "${NOW_EPOCH}" > "${STATE_FILE}"
  fi
  log_line "ACTIVE reasons=[${REASONS_STR}] uptime=${UPTIME_SEC}s ssh=${SSH_COUNT} host_cpu=${HOST_CPU_PCT}% ragflow_cpu=${RAGFLOW_CPU_PCT}% load5=${LOAD5} nginx_hits=${NGINX_HITS} mcp_hits=${MCP_HITS} idle=0m/${IDLE_MINUTES}m"
  exit 0
fi

IDLE_SEC=$((NOW_EPOCH - LAST_ACTIVE_EPOCH))
if [[ "${IDLE_SEC}" -lt 0 ]]; then
  IDLE_SEC=0
fi
IDLE_MIN=$((IDLE_SEC / 60))
THRESHOLD_SEC=$((IDLE_MINUTES * 60))

if [[ "${IDLE_SEC}" -lt "${THRESHOLD_SEC}" ]]; then
  log_line "IDLE_WAITING idle=${IDLE_MIN}m/${IDLE_MINUTES}m uptime=${UPTIME_SEC}s ssh=${SSH_COUNT} host_cpu=${HOST_CPU_PCT}% ragflow_cpu=${RAGFLOW_CPU_PCT}% load5=${LOAD5} nginx_hits=${NGINX_HITS} mcp_hits=${MCP_HITS}"
  exit 0
fi

if [[ "${DRY_RUN}" == "1" ]]; then
  log_line "WOULD_SHUTDOWN (dry-run) idle=${IDLE_MIN}m>=${IDLE_MINUTES}m uptime=${UPTIME_SEC}s ssh=${SSH_COUNT} host_cpu=${HOST_CPU_PCT}% ragflow_cpu=${RAGFLOW_CPU_PCT}% load5=${LOAD5}"
  exit 0
fi

log_line "SHUTDOWN idle=${IDLE_MIN}m>=${IDLE_MINUTES}m; resetting state and issuing graceful systemctl poweroff (preserving Docker restart:unless-stopped for next VM Start)."
rm -f "${STATE_FILE}" "${NGINX_CURSOR_FILE}"
sync
systemctl poweroff
