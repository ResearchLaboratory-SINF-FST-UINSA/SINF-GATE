#!/usr/bin/env bash
# =============================================================================
# deploy-gate.sh — jalankan SINF Gate di VM baru tanpa Portainer
# -----------------------------------------------------------------------------
# Paket ini menjalankan dua container (proxy + worker RDP) persis seperti
# stack Portainer, hanya pakai `docker run`:
#
#   sinf-gate       → proxy utama (HTTP + WebSocket), network_mode: host
#   sinf-gate-rdp   → worker klien RDP, jaringan bridge, publish ke loopback
#
# Kenapa dua container: koneksi RDP dari namespace *host* menggantung di
# negosiasi X.224 (TCP connect berhasil, server tidak pernah menjawab),
# sedangkan dari namespace *bridge* lancar. Jadi xfreerdp harus hidup di
# bridge. Proxy tetap di host network supaya terjangkau tunnel Cloudflare.
#
# Env yang dibutuhkan (isi di file .env sebelah script ini):
#   BACKEND_URL         → base URL backend sinf-auth
#   API_PREFIX          → prefix route API backend (harus sama dgn backend)
#   GATEWAY_SERVICE_TOKEN → WAJIB, sama dengan nilai di backend
#   RDP_WORKER_TOKEN    → WAJIB, shared secret proxy ↔ worker
#   LISTEN_PORT         → port proxy utama di host
#   RDP_WORKER_PORT     → port worker RDP di host
#   IMAGE_TAG           → tag image (opsional, default latest)
#
# Cara pakai:
#   1. cp .env.example .env   lalu isi nilainya
#   2. chmod +x deploy-gate.sh && ./deploy-gate.sh
# =============================================================================
set -euo pipefail

cd "$(dirname "$0")"

# --- muat env ---------------------------------------------------------------
if [ ! -f .env ]; then
  echo "ERROR: file .env belum ada. Jalankan: cp .env.example .env" >&2
  exit 1
fi
set -a
# shellcheck disable=SC1091
. ./.env
set +a

# --- validasi ---------------------------------------------------------------
: "${BACKEND_URL:?BACKEND_URL wajib diisi}"
: "${GATEWAY_SERVICE_TOKEN:?GATEWAY_SERVICE_TOKEN wajib diisi}"
: "${RDP_WORKER_TOKEN:?RDP_WORKER_TOKEN wajib diisi}"
: "${LISTEN_PORT:?LISTEN_PORT wajib diisi}"
: "${RDP_WORKER_PORT:?RDP_WORKER_PORT wajib diisi}"
API_PREFIX="${API_PREFIX:-/api}"
IMAGE_NAMESPACE="${IMAGE_NAMESPACE:-researchlaboratory-sinf-fst-uinsa}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
IMAGE="ghcr.io/${IMAGE_NAMESPACE}/sinf-gate:${IMAGE_TAG}"
LOG_LEVEL="${LOG_LEVEL:-INFO}"

echo "==> Image   : ${IMAGE}"
echo "==> Backend : ${BACKEND_URL}${API_PREFIX}/gateways/internal/session-exchange"
echo "==> Proxy   : 0.0.0.0:${LISTEN_PORT}"
echo "==> Worker  : 127.0.0.1:${RDP_WORKER_PORT}"

# --- preflight: port sudah dipakai? -----------------------------------------
for p in "$LISTEN_PORT" "$RDP_WORKER_PORT"; do
  if ss -ltn "sport = :$p" 2>/dev/null | grep -q LISTEN; then
    echo "ERROR: port $p sudah dipakai proses lain di host ini." >&2
    echo "       Ubah LISTEN_PORT / RDP_WORKER_PORT di .env, atau stop proses lama." >&2
    exit 1
  fi
done

# --- tarik image ------------------------------------------------------------
echo "==> Pull image"
docker pull "$IMAGE"

# --- stop container lama (kalau ada) -----------------------------------------
echo "==> Stop container lama (kalau ada)"
docker rm -f sinf-gate sinf-gate-rdp >/dev/null 2>&1 || true

# --- worker RDP (bridge, publish loopback) ----------------------------------
# Worker menolak request tanpa header X-Worker-Token, jadi portnya hanya
# dibuka ke loopback host — dari luar tidak bisa diakses.
echo "==> Jalankan worker RDP"
docker run -d \
  --name sinf-gate-rdp \
  --restart unless-stopped \
  -p "127.0.0.1:${RDP_WORKER_PORT}:${RDP_WORKER_PORT}" \
  -e LISTEN_PORT="${RDP_WORKER_PORT}" \
  -e RDP_WORKER_TOKEN="${RDP_WORKER_TOKEN}" \
  -e LOG_LEVEL="${LOG_LEVEL}" \
  "$IMAGE" \
  uvicorn app.rdp_worker:app --host 0.0.0.0 --port "${RDP_WORKER_PORT}" --proxy-headers \
  >/dev/null

# --- proxy utama (host network) ---------------------------------------------
# Worker RDP hidup di bridge; dari host network dijangkau via loopback.
# URL-nya diturunkan dari RDP_WORKER_PORT supaya tidak ada port yang ditulis
# dua kali di tempat berbeda.
RDP_WORKER_URL="http://127.0.0.1:${RDP_WORKER_PORT}"

echo "==> Jalankan proxy utama"
docker run -d \
  --name sinf-gate \
  --restart unless-stopped \
  --network host \
  -e BACKEND_URL="${BACKEND_URL}" \
  -e API_PREFIX="${API_PREFIX}" \
  -e GATEWAY_SERVICE_TOKEN="${GATEWAY_SERVICE_TOKEN}" \
  -e RDP_WORKER_TOKEN="${RDP_WORKER_TOKEN}" \
  -e RDP_WORKER_URL="${RDP_WORKER_URL}" \
  -e LISTEN_PORT="${LISTEN_PORT}" \
  -e LOG_LEVEL="${LOG_LEVEL}" \
  "$IMAGE" \
  >/dev/null

# --- tunggu health ----------------------------------------------------------
echo "==> Menunggu health check"
for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${LISTEN_PORT}/healthz" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

echo
echo "==> Status"
docker ps --filter "name=sinf-gate" --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
echo
echo "==> Health proxy  : $(curl -fsS "http://127.0.0.1:${LISTEN_PORT}/healthz" || echo GAGAL)"
echo "==> Health worker : $(curl -fsS "http://127.0.0.1:${RDP_WORKER_PORT}/healthz" || echo GAGAL)"
echo
echo "Selesai. Log: docker logs -f sinf-gate"
