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
sudo bash update-relay-015.sh
sudo bash update-relay-015.sh --correo
sudo bash update-relay-015.sh --estado
sudo bash update-relay-015.sh --revertir RUTA_DEL_RESPALDO

La instalación detecta una salida de correo existente en el VPS.
--correo vuelve a detectar la salida, sin solicitar datos ni enviar mensajes.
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
    printf 'API local 0.9.18-beta lista; acceso anónimo a emparejamiento y sesiones rechazado.\n'
    if systemctl cat jremote-wss.service >/dev/null 2>&1; then
        systemctl is-active --quiet jremote-wss.service
        result=$(curl -sS --retry 4 --retry-connrefused --retry-delay 1 --max-time 4 -o /dev/null -w '%{http_code}' 'http://127.0.0.1:17667/jremote/tunnel')
        [[ "$result" == 426 || "$result" == 400 || "$result" == 401 ]]
        printf 'Transporte WebSocket activo.\n'
    fi
}

restore_code() {
    local backup=$1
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
        [[ $# -eq 2 && -f "$2/relay-login.py" ]]
        restore_code "$2"
        printf 'Código del relay restaurado. El respaldo de datos de esa versión está en %s.\n' "$2"
        exit 0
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
backup=$(mktemp -d "$archive/pre-0.9.18-$(date -u +%Y%m%dT%H%M%SZ).XXXXXXXX")
install -m 0600 "$config/relay-login.py" "$config/relay-wss.py" "$state/state.json" "$backup/"
if [[ -f "$auto_dropin" ]]; then
    install -m 0600 "$auto_dropin" "$backup/mail-auto.conf"
else
    touch "$backup/mail-auto-absent"
fi
printf 'Respaldo previo al cambio: %s\n' "$backup"
rollback_on_error() {
    local code=$?
    trap - ERR
    printf 'Falló la comprobación posterior. Restauro el código desde %s.\n' "$backup" >&2
    restore_code "$backup" || printf 'Restauración automática incompleta. Revisá %s.\n' "$backup" >&2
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
printf 'Relay 0.9.18-beta instalado.\n'
