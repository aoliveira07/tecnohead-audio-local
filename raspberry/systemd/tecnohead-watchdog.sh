#!/bin/bash
set -u

CONFIG_FILE=/etc/tecnohead-audio-player/config.json
STATE_DIR=/var/lib/tecnohead-audio-player/watchdog
STATE_FILE="$STATE_DIR/state"
FAILURE_LIMIT=6
REBOOT_COOLDOWN_SECONDS=21600
CHECK_TIMEOUT_SECONDS=15

log() {
  logger -t tecnohead-watchdog -- "$*"
}

write_state() {
  local fail_count="$1"
  local last_reboot="$2"
  local temporary_file="$STATE_FILE.tmp"
  printf '%s %s\n' "$fail_count" "$last_reboot" > "$temporary_file"
  chmod 600 "$temporary_file"
  mv -f "$temporary_file" "$STATE_FILE"
}

mkdir -p "$STATE_DIR"

fail_count=0
last_reboot=0
if [[ -r "$STATE_FILE" ]]; then
  read -r fail_count last_reboot < "$STATE_FILE" || true
fi
[[ "$fail_count" =~ ^[0-9]+$ ]] || fail_count=0
[[ "$last_reboot" =~ ^[0-9]+$ ]] || last_reboot=0

if [[ ! -r "$CONFIG_FILE" ]] || ! command -v jq >/dev/null 2>&1; then
  log "configuração ainda não está disponível; verificação adiada"
  exit 0
fi

source_url="$(jq -r '.source_playlist_url // empty' "$CONFIG_FILE" 2>/dev/null || true)"
if [[ -z "$source_url" ]]; then
  log "servidor ainda não configurado; watchdog de conectividade aguardando configuração"
  exit 0
fi

if [[ "$source_url" != http://* && "$source_url" != https://* ]]; then
  log "URL do servidor não é HTTP(S); watchdog não reiniciará por esta configuração"
  exit 0
fi

now="$(date +%s)"
if curl --fail --silent --show-error --connect-timeout 5 --max-time "$CHECK_TIMEOUT_SECONDS" \
  --output /dev/null "$source_url"; then
  if (( fail_count > 0 )); then
    log "conexão com o servidor recuperada após $fail_count falha(s)"
  fi
  write_state 0 "$last_reboot"
  exit 0
fi

fail_count=$((fail_count + 1))
write_state "$fail_count" "$last_reboot"
log "servidor indisponível; falha consecutiva $fail_count/$FAILURE_LIMIT"

if (( fail_count < FAILURE_LIMIT )); then
  exit 0
fi

if (( now - last_reboot < REBOOT_COOLDOWN_SECONDS )); then
  remaining=$((REBOOT_COOLDOWN_SECONDS - now + last_reboot))
  log "limite atingido, mas reboot em cooldown; próxima tentativa em aproximadamente $((remaining / 60)) minuto(s)"
  exit 0
fi

write_state 0 "$now"
log "servidor indisponível por tempo prolongado; solicitando reboot automático"
sync
systemctl reboot
