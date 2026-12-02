#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
config=/etc/jremote-login
state=/var/lib/jremote-login
archive=/var/backups/jremote-login
unit_dropins=/etc/systemd/system/jremote-login.service.d
mail="$config/smtp.env"
auto_dropin="$unit_dropins/21-jremote-mail-auto.conf"
cf_credential="$config/cloudflare-email.token"

usage() {
    cat <<'USAGE'
sudo bash update-relay.sh
sudo bash update-relay.sh --correo
sudo bash update-relay.sh --estado
sudo bash update-relay.sh --revertir RUTA_DEL_RESPALDO [--con-datos]

Rutas oficiales del relay:
  Configuración y código: /etc/jremote-login
  Estado y manifiestos:   /var/lib/jremote-login
  Respaldos:              /var/backups/jremote-login

La instalación detecta una salida de correo existente en el VPS.
--correo vuelve a detectar la salida, sin solicitar datos ni enviar mensajes.
--revertir restaura código verificado (conservando state.json compatible con schemaVersion 2).
--revertir RUTA --con-datos guarda copia de seguridad del estado actual y restaura también state.json.
USAGE
}

if [[ ${1:-} == --help || ${1:-} == -h ]]; then
    usage
    exit 0
fi
if (( EUID != 0 )); then
    printf 'Ejecutá con sudo.\n' >&2
    exit 2
fi
command -v systemctl >/dev/null
command -v curl >/dev/null
[[ -f "$config/config.json" && -d "$state" ]]

probe() {
    local result
    systemctl is-active --quiet jremote-login.service
    result=$(curl -sS --retry 4 --retry-connrefused --retry-delay 1 --max-time 4 -o /dev/null -w '%{http_code}' \
        -H 'Content-Type: application/json' --data '{}' 'http://127.0.0.1:17666/jremote/pair/new')
    [[ "$result" == 403 ]]
    result=$(curl -sS --retry 4 --retry-connrefused --retry-delay 1 --max-time 4 -o /dev/null -w '%{http_code}' \
        -H 'Content-Type: application/json' --data '{}' 'http://127.0.0.1:17666/jremote/devices/session')
    [[ "$result" == 403 ]]
    result=$(curl -sS --retry 4 --retry-connrefused --retry-delay 1 --max-time 4 -o /dev/null -w '%{http_code}' \
        'http://127.0.0.1:17666/jremote/health')
    [[ "$result" == 200 ]]
    printf 'API local 0.9.21-beta lista; /health OK y acceso anónimo a emparejamiento y sesiones rechazado.\n'
    if systemctl cat jremote-wss.service >/dev/null 2>&1; then
        systemctl is-active --quiet jremote-wss.service
        result=$(curl -sS --retry 4 --retry-connrefused --retry-delay 1 --max-time 4 -o /dev/null -w '%{http_code}' 'http://127.0.0.1:17667/jremote/tunnel')
        [[ "$result" == 426 || "$result" == 400 || "$result" == 401 ]]
        printf 'Transporte WebSocket activo.\n'
    fi
}

probe_basic() {
    local result
    systemctl is-active --quiet jremote-login.service
    result=$(curl -sS --retry 4 --retry-connrefused --retry-delay 1 --max-time 4 -o /dev/null -w '%{http_code}' \
        -H 'Content-Type: application/json' --data '{}' 'http://127.0.0.1:17666/jremote/pair/new')
    [[ "$result" == 403 ]]
    if systemctl cat jremote-wss.service >/dev/null 2>&1; then
        systemctl is-active --quiet jremote-wss.service
    fi
}

verify_backup() {
    local backup=$1
    local with_data=${2:-0}
    [[ -d "$backup" && -f "$backup/relay-login.py" ]] || {
        printf 'Respaldo inválido o incompleto: %s\n' "$backup" >&2
        return 1
    }
    if [[ -f "$backup/SHA256SUMS" ]]; then
        (cd -- "$backup" && sha256sum -c --quiet SHA256SUMS) || {
            printf 'Falló la verificación SHA-256 del respaldo: %s\n' "$backup" >&2
            return 1
        }
    fi
    /usr/bin/python3 - "$backup" "$with_data" <<'PY'
import json
from pathlib import Path
import sys

backup = Path(sys.argv[1])
with_data = sys.argv[2] == "1"
for name in ("relay-login.py", "relay-wss.py"):
    p = backup / name
    if p.exists():
        compile(p.read_bytes(), str(p), "exec")
if with_data:
    state_file = backup / "state.json"
    if not state_file.is_file():
        raise SystemExit("Falta state.json en el respaldo solicitado con --con-datos")
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "devices" not in data or "operators" not in data:
        raise SystemExit("state.json del respaldo no tiene estructura válida")
PY
}

restore_code() {
    local backup=$1
    local with_data=${2:-0}
    verify_backup "$backup" "$with_data"
    if (( with_data == 1 )); then
        local safety
        install -d -m 0700 "$archive"
        safety=$(mktemp -d "$archive/pre-revert-$(date -u +%Y%m%dT%H%M%SZ).XXXXXXXX")
        [[ -f "$state/state.json" ]] && install -m 0600 "$state/state.json" "$safety/state.json"
        printf 'Copia de seguridad del estado previo a reversión: %s\n' "$safety"
        systemctl stop jremote-login.service || true
        if systemctl cat jremote-wss.service >/dev/null 2>&1; then
            systemctl stop jremote-wss.service || true
        fi
        local tmp_state
        tmp_state=$(mktemp "$state/.state.restore.XXXXXXXX")
        install -m 0600 "$backup/state.json" "$tmp_state"
        mv -f -- "$tmp_state" "$state/state.json"
    fi
    install -m 0644 "$backup/relay-login.py" "$config/relay-login.py"
    if [[ -f "$backup/relay-wss.py" ]]; then
        install -m 0644 "$backup/relay-wss.py" "$config/relay-wss.py"
    fi
    if [[ -f "$backup/mail-auto.conf" ]]; then
        install -m 0644 "$backup/mail-auto.conf" "$auto_dropin"
    elif [[ -f "$backup/mail-auto-absent" ]]; then
        rm -f -- "$auto_dropin"
    fi
    systemctl daemon-reload
    systemctl restart jremote-login.service
    if systemctl cat jremote-wss.service >/dev/null 2>&1; then
        systemctl restart jremote-wss.service
    fi
    probe_basic
}

report_mail_missing() {
    printf '%s\n' 'Correo de salida pendiente. El VPS no expone una configuración SMTP de JolufaSoft, una credencial de Cloudflare Email Sending ni un Postfix con relay saliente comprobable.' >&2
}

configure_mail() {
    local settings label relay_host
    if [[ -s "$mail" ]] && grep -Eq '^[[:space:]]*JREMOTE_SMTP_HOST=.+$' "$mail" &&
        grep -Eq '^[[:space:]]*JREMOTE_SMTP_FROM=.+$' "$mail"; then
        settings="EnvironmentFile=$mail"
        label='Configuración SMTP de JolufaSoft existente'
    elif [[ -f "$cf_credential" && ! -L "$cf_credential" && -s "$cf_credential" &&
        $(stat -c '%u:%a' -- "$cf_credential") == 0:600 ]] &&
        grep -q '[^[:space:]]' "$cf_credential"; then
        settings="LoadCredential=cloudflare-email.token:$cf_credential"
        label='Cloudflare Email Sending'
    elif command -v postconf >/dev/null &&
        systemctl is-active --quiet postfix.service &&
        relay_host=$(postconf -h relayhost 2>/dev/null) &&
        [[ -n "$relay_host" ]] &&
        /usr/bin/python3 -c 'import smtplib; s=smtplib.SMTP("127.0.0.1",25,timeout=3); raise SystemExit(s.ehlo()[0] != 250)' >/dev/null 2>&1; then
        settings='Environment=JREMOTE_MAIL_LOCAL=1'
        label='Postfix local con relay saliente'
    else
        return 1
    fi
    install -d -m 0755 "$(dirname -- "$auto_dropin")" || return 2
    local stage
    stage=$(mktemp "$(dirname -- "$auto_dropin")/.mail.XXXXXXXX") || return 2
    if ! printf '[Service]\n%s\n' "$settings" > "$stage" ||
        ! chmod 0644 "$stage" ||
        ! mv -f -- "$stage" "$auto_dropin"; then
        rm -f -- "$stage"
        return 2
    fi
    printf 'Salida configurada mediante %s. La entrega se comprueba al pedir un código.\n' "$label"
}

case "${1:-}" in
    --estado)
        probe
        exit 0
        ;;
    --revertir)
        if [[ $# -eq 2 ]]; then
            restore_code "$2" 0
            printf 'Código del relay restaurado y verificado. El respaldo de datos de esa versión está en %s.\n' "$2"
            exit 0
        elif [[ $# -eq 3 && "$3" == --con-datos ]]; then
            restore_code "$2" 1
            printf 'Código y state.json del relay restaurados y verificados desde %s.\n' "$2"
            exit 0
        else
            usage >&2
            exit 2
        fi
        ;;
    --correo)
        [[ $# -eq 1 ]]
        configure_mail || {
            result=$?
            if [[ "$result" == 1 ]]; then report_mail_missing; exit 3; fi
            exit "$result"
        }
        systemctl daemon-reload
        systemctl restart jremote-login.service jremote-wss.service
        probe
        exit 0
        ;;
    "")
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

[[ -f "$config/relay-login.py" && -f "$state/state.json" ]]
if ! systemctl cat jremote-wss.service >/dev/null 2>&1; then
    printf 'Falta el relay HTTPS con WebSocket. Instalalo primero con setup-https-relay.sh.\n' >&2
    exit 2
fi
/usr/bin/python3 - "$src" <<'PY'
from pathlib import Path
import sys
import websockets.legacy.server

for name in ("relay-login.py", "relay-wss.py"):
    path = Path(sys.argv[1]) / name
    compile(path.read_bytes(), str(path), "exec")
PY
/usr/bin/python3 "$src/test-relay-015.py"
install -d -m 0700 "$archive"
install -d -m 0750 "$state/updates" "$state/security"
install -d -m 0700 "$state/files"
backup=$(mktemp -d "$archive/pre-0.9.21-$(date -u +%Y%m%dT%H%M%SZ).XXXXXXXX")
install -m 0600 "$config/relay-login.py" "$config/relay-wss.py" "$state/state.json" "$backup/"
if [[ -f "$auto_dropin" ]]; then
    install -m 0600 "$auto_dropin" "$backup/mail-auto.conf"
else
    touch "$backup/mail-auto-absent"
fi
(
    cd -- "$backup"
    sha256sum relay-login.py relay-wss.py state.json > SHA256SUMS
    chmod 0600 SHA256SUMS
)
printf 'Respaldo previo al cambio (con SHA256SUMS): %s\n' "$backup"
rollback_on_error() {
    local code=$?
    trap - ERR
    printf 'Falló la comprobación posterior. Restauro el código desde %s.\n' "$backup" >&2
    restore_code "$backup" 0 || printf 'Restauración automática incompleta. Revisá %s.\n' "$backup" >&2
    exit "$code"
}
trap rollback_on_error ERR
install -m 0644 "$src/relay-login.py" "$src/relay-wss.py" "$config/"
mail_status=0
configure_mail || mail_status=$?
if [[ "$mail_status" == 1 ]]; then
    report_mail_missing
elif [[ "$mail_status" != 0 ]]; then
    false
fi
systemctl daemon-reload
systemctl restart jremote-login.service jremote-wss.service
probe
trap - ERR
printf 'Relay 0.9.21-beta instalado.\n'
