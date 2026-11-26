#!/usr/bin/env bash
# Exposes 127.0.0.1:8788 (Vesper Sovereign Colab MCP Bridge) over HTTPS in pure user-space
# with ZERO sudo, ZERO Tailscale operator rights, and ZERO disruption to Notejoy MCP (:8940 on :443)!
set -euo pipefail

BIN_DIR="${HOME}/.local/bin"
mkdir -p "${BIN_DIR}" "${HOME}/.local/share"
CLOUDFLARED="${BIN_DIR}/cloudflared"

if ! command -v cloudflared >/dev/null 2>&1 && [ ! -x "${CLOUDFLARED}" ]; then
  ARCH="$(uname -m)"
  case "${ARCH}" in
    x86_64|amd64) CF_ARCH="amd64" ;;
    aarch64|arm64) CF_ARCH="arm64" ;;
    *) echo "Unsupported arch: ${ARCH}"; exit 1 ;;
  esac
  echo "[1/2] Downloading user-space cloudflared (${CF_ARCH}) to ${CLOUDFLARED} ..."
  curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_ARCH}" -o "${CLOUDFLARED}"
  chmod +x "${CLOUDFLARED}"
elif command -v cloudflared >/dev/null 2>&1; then
  CLOUDFLARED="$(command -v cloudflared)"
fi

LOG_FILE="${HOME}/.local/share/vesper-colab-cloudflared.log"
rm -f "${LOG_FILE}"

if [ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]; then
  echo "[2/2] Starting Named Cloudflare Tunnel -> http://127.0.0.1:8788 ..."
  nohup "${CLOUDFLARED}" tunnel --no-autoupdate run --token "${CLOUDFLARE_TUNNEL_TOKEN}" > "${LOG_FILE}" 2>&1 &
  sleep 3
  echo "Named tunnel running (PID $!). Check ${LOG_FILE}."
else
  echo "[2/2] Starting zero-sudo Quick Cloudflare HTTPS Tunnel -> http://127.0.0.1:8788 ..."
  nohup "${CLOUDFLARED}" tunnel --no-autoupdate --url http://127.0.0.1:8788 > "${LOG_FILE}" 2>&1 &
  CF_PID=$!
  for _ in $(seq 1 20); do
    if grep -Eo 'https://[-a-z0-9]+\.trycloudflare\.com' "${LOG_FILE}" >/dev/null 2>&1; then
      TUNNEL_URL="$(grep -Eo 'https://[-a-z0-9]+\.trycloudflare\.com' "${LOG_FILE}" | head -n 1)"
      echo "${TUNNEL_URL}/mcp" > "${HOME}/.config/vesper-colab-mcp.url"
      echo "================================================================"
      echo "LIVE HTTPS MCP ENDPOINT (PID ${CF_PID}, Notejoy :8940 UNTOUCHED):"
      echo "  ${TUNNEL_URL}/mcp"
      echo "Saved URL to ~/.config/vesper-colab-mcp.url"
      echo "================================================================"
      exit 0
    fi
    sleep 1
  done
  echo "Tunnel starting — inspect ${LOG_FILE}"
fi
