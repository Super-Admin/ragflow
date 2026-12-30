#!/usr/bin/env bash
# Idempotent Ubuntu 22.04 / 24.04 GCP Compute Engine VM bootstrap script
# for RAGFlow + Financial Compliance FastMCP Server (:9386).
#
# Recommended GCE Machine Type: e2-standard-4 (4 vCPU, 16 GB RAM) or higher,
# Ubuntu 22.04/24.04 LTS, 100 GB PD-SSD boot disk.
#
# Usage:
#   bash deploy/gcp/gcp_vm_bootstrap.sh [--profile cpu|gpu] [--no-start] [--force-env]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
DOCKER_DIR="${REPO_ROOT}/docker"
FINANCE_ENV_FILE="${SCRIPT_DIR}/.env.finance"
BASE_ENV_FILE="${DOCKER_DIR}/.env"

PROFILE="cpu"
NO_START="0"
FORCE_ENV="0"

usage() {
  cat <<'EOF'
Usage: bash deploy/gcp/gcp_vm_bootstrap.sh [OPTIONS]

Options:
  --profile cpu|gpu   Docker Compose profile to launch (default: cpu)
  --no-start          Prepare OS/Docker/env files without starting containers
  --force-env         Regenerate deploy/gcp/.env.finance even if it exists
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile)
      PROFILE="${2:-}"
      shift 2
      ;;
    --no-start)
      NO_START="1"
      shift
      ;;
    --force-env)
      FORCE_ENV="1"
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

if [[ "${PROFILE}" != "cpu" && "${PROFILE}" != "gpu" ]]; then
  echo "[ERROR] --profile must be 'cpu' or 'gpu', got: ${PROFILE}" >&2
  exit 1
fi

SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
  else
    echo "[ERROR] Root privileges or sudo required for sysctl / Docker setup." >&2
    exit 1
  fi
fi

log() {
  printf '[bootstrap] %s\n' "$*"
}

generate_random_hex() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  else
    tr -dc 'a-f0-9' </dev/urandom | head -c 64
  fi
}

check_host_resources() {
  if [[ -r /proc/meminfo ]]; then
    local mem_kb mem_gb
    mem_kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"
    mem_gb=$((mem_kb / 1024 / 1024))
    log "Detected host RAM: ${mem_gb} GiB"
    if [[ "${mem_gb}" -lt 14 ]]; then
      log "[WARN] Recommended RAM is >= 16 GiB (e2-standard-4). Elasticsearch/DeepDoc may OOM on smaller VMs."
    fi
  fi
}

configure_vm_max_map_count() {
  local required=262144
  local current=0
  if [[ -r /proc/sys/vm/max_map_count ]]; then
    current="$(cat /proc/sys/vm/max_map_count)"
  fi

  if [[ "${current}" -lt "${required}" ]]; then
    log "Setting vm.max_map_count=${required} (was ${current})..."
    ${SUDO} sysctl -w "vm.max_map_count=${required}" >/dev/null
  else
    log "vm.max_map_count already >= ${required} (${current}); skipping runtime update."
  fi

  local sysctl_conf="/etc/sysctl.d/99-ragflow.conf"
  if [[ ! -f "${sysctl_conf}" ]] || ! grep -q '^vm.max_map_count=262144$' "${sysctl_conf}"; then
    log "Persisting vm.max_map_count=${required} to ${sysctl_conf}..."
    printf 'vm.max_map_count=%s\n' "${required}" | ${SUDO} tee "${sysctl_conf}" >/dev/null
    ${SUDO} sysctl --system >/dev/null
  fi
}

ensure_docker_installed() {
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    log "Docker and Docker Compose plugin already installed: $(docker --version) | $(docker compose version)"
  else
    log "Installing Docker Engine and Docker Compose v2 plugin for Ubuntu..."
    ${SUDO} apt-get update -qq
    ${SUDO} apt-get install -y -qq ca-certificates curl gnupg lsb-release
    ${SUDO} install -m 0755 -d /etc/apt/keyrings
    if [[ ! -f /etc/apt/keyrings/docker.asc ]]; then
      ${SUDO} curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
      ${SUDO} chmod a+r /etc/apt/keyrings/docker.asc
    fi
    local codename arch
    # shellcheck disable=SC1091
    codename="$(. /etc/os-release && echo "${VERSION_CODENAME}")"
    arch="$(dpkg --print-architecture)"
    echo "deb [arch=${arch} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${codename} stable" \
      | ${SUDO} tee /etc/apt/sources.list.d/docker.list >/dev/null
    ${SUDO} apt-get update -qq
    ${SUDO} apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    ${SUDO} systemctl enable --now docker
  fi

  if [[ -n "${USER:-}" ]] && id -nG "${USER}" 2>/dev/null | grep -vq '\bdocker\b'; then
    log "Adding user '${USER}' to 'docker' group (re-login required if running without sudo)..."
    ${SUDO} usermod -aG docker "${USER}" || true
  fi
}

prepare_env_files() {
  if [[ ! -f "${BASE_ENV_FILE}" ]]; then
    echo "[ERROR] Expected ${BASE_ENV_FILE} to exist in repository." >&2
    exit 1
  fi

  # Ensure MACOS=1 is disabled on Linux GCE VMs (idempotent)
  if [[ "$(uname -s)" == "Linux" ]] && grep -q '^MACOS=1$' "${BASE_ENV_FILE}"; then
    log "Detected Linux host; disabling MACOS=1 in ${BASE_ENV_FILE}..."
    sed -i 's/^MACOS=1$/# MACOS=1/' "${BASE_ENV_FILE}"
  fi

  # Ensure MEM_LIMIT is at least 8 GiB (8073741824) on >= 14 GiB Linux VMs so Elasticsearch does not OOM
  if [[ "$(uname -s)" == "Linux" && -r /proc/meminfo ]]; then
    local mem_kb mem_gb current_mem_limit min_es_mem_limit
    mem_kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"
    mem_gb=$((mem_kb / 1024 / 1024))
    min_es_mem_limit=8073741824
    current_mem_limit="$(grep -E '^MEM_LIMIT=[0-9]+' "${BASE_ENV_FILE}" | tail -n 1 | cut -d= -f2 || true)"
    if [[ "${mem_gb}" -ge 14 && -n "${current_mem_limit}" && "${current_mem_limit}" -lt "${min_es_mem_limit}" ]]; then
      log "Detected ${mem_gb} GiB Linux VM with low MEM_LIMIT=${current_mem_limit}; raising to ${min_es_mem_limit} (8 GiB) in ${BASE_ENV_FILE}..."
      sed -i "s/^MEM_LIMIT=${current_mem_limit}$/MEM_LIMIT=${min_es_mem_limit}/" "${BASE_ENV_FILE}"
    fi
  fi

  if grep -q 'ELASTIC_PASSWORD=infini_rag_flow' "${BASE_ENV_FILE}"; then
    log "[SECURITY REMINDER] ${BASE_ENV_FILE} still uses default passwords (infini_rag_flow). Rotate before exposing publicly!"
  fi

  if [[ -f "${FINANCE_ENV_FILE}" && "${FORCE_ENV}" != "1" ]]; then
    log "${FINANCE_ENV_FILE} already exists; preserving existing secrets (use --force-env to regenerate)."
  else
    log "Generating ${FINANCE_ENV_FILE} with fresh random HMAC secret (no hardcoded credentials)..."
    local generated_hmac_secret internal_ragflow_url
    generated_hmac_secret="$(generate_random_hex)"
    internal_ragflow_url="http://ragflow-${PROFILE}:9380"

    umask 077
    cat >"${FINANCE_ENV_FILE}" <<EOF
# Auto-generated by deploy/gcp/gcp_vm_bootstrap.sh (DO NOT COMMIT TO GIT)
FINANCE_COMPLIANCE_ENABLED=1
FINANCE_INTERNAL_HMAC_SECRET=${generated_hmac_secret}
COMPLIANCE_MCP_PORT=9386
RAGFLOW_INTERNAL_BASE_URL=${internal_ragflow_url}
# Fill these two values after creating your RAGFlow API Key & Compliance Dataset in Web UI:
RAGFLOW_API_KEY=
RAGFLOW_DATASET_IDS=
MCP_LOG_LEVEL=INFO
EOF
    chmod 600 "${FINANCE_ENV_FILE}"
    log "Created ${FINANCE_ENV_FILE} (mode 600). Populate RAGFLOW_API_KEY and RAGFLOW_DATASET_IDS after first UI login."
  fi
}

print_firewall_reminders() {
  cat <<'EOF'

===========================================================================
[GCP Firewall & Port Exposure Reminders]
  - Port 80   : RAGFlow Web UI (allow from your trusted office/home IP only)
  - Port 9380 : RAGFlow REST API (/api/v1/retrieval, /api/v1/documents/ingest)
  - Port 9386 : Compliance FastMCP Server (/mcp, /sse, /health)
                * KEEP INTERNAL TO VPC / IAP TUNNEL OR ALLOWLISTED CIDR ONLY!

Recommended SSH Port-Forward (Zero Public Exposure):
  gcloud compute ssh <VM_NAME> --zone=<ZONE> -- \
    -L 8080:127.0.0.1:80 -L 9380:127.0.0.1:9380 -L 9386:127.0.0.1:9386

Optional GCP Firewall Rule (replace <YOUR_IP>/32):
  gcloud compute firewall-rules create allow-ragflow-finance \
    --allow=tcp:80,tcp:9380,tcp:9386 \
    --source-ranges="<YOUR_IP>/32" \
    --target-tags="ragflow-server"
===========================================================================

EOF
}

start_stack_and_healthcheck() {
  local compose_cmd=(docker compose)
  if ! docker info >/dev/null 2>&1; then
    compose_cmd=(${SUDO} docker compose)
  fi

  local doc_engine
  doc_engine="$(grep -E '^DOC_ENGINE=' "${BASE_ENV_FILE}" | tail -n 1 | cut -d= -f2 | tr -d '"' | tr -d "'" || true)"
  if [[ -z "${doc_engine}" || "${doc_engine}" == *'${'* ]]; then
    doc_engine="elasticsearch"
  fi

  log "Starting RAGFlow (${doc_engine} + ${PROFILE}) + compliance-mcp (:9386)..."
  "${compose_cmd[@]}" \
    --env-file "${BASE_ENV_FILE}" \
    --env-file "${FINANCE_ENV_FILE}" \
    -f "${DOCKER_DIR}/docker-compose.yml" \
    -f "${SCRIPT_DIR}/docker-compose.finance.yml" \
    --profile "${doc_engine}" \
    --profile "${PROFILE}" \
    up -d

  log "Waiting for compliance-mcp healthcheck (http://127.0.0.1:9386/health)..."
  local attempt max_attempts=20
  for attempt in $(seq 1 "${max_attempts}"); do
    if curl -fsS http://127.0.0.1:9386/health >/dev/null 2>&1; then
      log "compliance-mcp is healthy: $(curl -fsS http://127.0.0.1:9386/health)"
      break
    fi
    if [[ "${attempt}" -eq "${max_attempts}" ]]; then
      log "[WARN] compliance-mcp did not become healthy within $((max_attempts * 3))s; check 'docker logs ragflow-compliance-mcp'."
    else
      sleep 3
    fi
  done

  log "Checking RAGFlow HTTP API port (http://127.0.0.1:9380)..."
  if curl -fsS --max-time 5 http://127.0.0.1:9380/v1/system/healthz >/dev/null 2>&1 \
    || curl -sS --max-time 5 http://127.0.0.1:9380/ >/dev/null 2>&1; then
    log "RAGFlow backend :9380 is responding."
  else
    log "[INFO] RAGFlow backend :9380 is still initializing (first boot can take 1-2 minutes). Monitor via: docker compose -f docker/docker-compose.yml logs -f ragflow-${PROFILE}"
  fi
}

main() {
  check_host_resources
  configure_vm_max_map_count
  ensure_docker_installed
  prepare_env_files
  print_firewall_reminders

  if [[ "${NO_START}" == "1" ]]; then
    log "--no-start specified; bootstrap preparation completed cleanly."
  else
    start_stack_and_healthcheck
  fi
}

main "$@"
