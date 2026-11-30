#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
config=/etc/jremote-login
state=/var/lib/jremote-login
archive=/var/backups/jremote-login
dropin=/etc/systemd/system/jremote-login.service.d/20-jremote-smtp.conf
mail="$config/smtp.env"

usage() {
    cat <<'USAGE'
sudo bash update-relay-015.sh
sudo bash update-relay-015.sh --correo
sudo bash update-relay-015.sh --correo HOST PUERTO REMITENTE USUARIO
sudo bash update-relay-015.sh --estado
sudo bash update-relay-015.sh --revertir RUTA_DEL_RESPALDO

PUERTO puede ser 587 (STARTTLS) o 465 (TLS). Con USUARIO vacío, usa el
servidor SMTP con TLS y sin autenticar. La contraseña se lee por terminal.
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
    printf 'API local lista y acceso anónimo al emparejamiento rechazado.\n'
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
    systemctl restart jremote-login.service
    if systemctl cat jremote-wss.service >/dev/null 2>&1; then
        systemctl restart jremote-wss.service
    fi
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
        if [[ $# -eq 1 ]]; then
            [[ -t 0 ]]
            read -erp "Servidor SMTP: " smtp_host
            read -erp "Puerto SMTP [587]: " smtp_port
            read -erp "Remitente [registro@jolufasoft.com]: " smtp_sender
            smtp_sender=${smtp_sender:-registro@jolufasoft.com}
            read -erp "Usuario SMTP [$smtp_sender, o - sin autenticación]: " smtp_user
            smtp_user=${smtp_user:-"$smtp_sender"}
            [[ "$smtp_user" != - ]] || smtp_user=
            set -- --correo "$smtp_host" "${smtp_port:-587}" "$smtp_sender" "$smtp_user"
        fi
        [[ $# -eq 5 && "$2" =~ ^[A-Za-z0-9.-]+$ && ( "$3" == 587 || "$3" == 465 ) ]]
        [[ "$4" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]]
        [[ ! "$5" =~ [[:cntrl:]] ]]
        smtp_password=
        if [[ -n "$5" ]]; then
            [[ -t 0 ]]
            read -rsp "Contraseña SMTP: " smtp_password
            printf '\n'
            [[ -n "$smtp_password" && ! "$smtp_password" =~ [[:cntrl:]] ]]
        fi
        install -d -m 0755 "$(dirname -- "$dropin")"
        temp_mail=$(mktemp "$config/.smtp.XXXXXXXX")
        trap 'rm -f -- "$temp_mail"' EXIT
        put_env() {
            local value=$2
            value=${value//\\/\\\\}
            value=${value//\"/\\\"}
            value=${value//\$/\\$}
            value=${value//\`/\\\`}
            printf '%s="%s"\n' "$1" "$value"
        }
        {
            put_env JREMOTE_SMTP_HOST "$2"
            put_env JREMOTE_SMTP_PORT "$3"
            put_env JREMOTE_SMTP_FROM "$4"
            put_env JREMOTE_SMTP_USER "$5"
            put_env JREMOTE_SMTP_PASSWORD "$smtp_password"
        } >"$temp_mail"
        unset smtp_password
        install -m 0600 "$temp_mail" "$mail"
        printf '[Service]\nEnvironmentFile=%s\n' "$mail" >"$dropin"
        chmod 0644 "$dropin"
        systemctl daemon-reload
        systemctl restart jremote-login.service jremote-wss.service
        probe
        printf 'SMTP configurado. Solicitá un código desde la APK para comprobar la entrega real.\n'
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
backup=$(mktemp -d "$archive/pre-0.9.15-$(date -u +%Y%m%dT%H%M%SZ).XXXXXXXX")
install -m 0600 "$config/relay-login.py" "$config/relay-wss.py" "$state/state.json" "$backup/"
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
systemctl restart jremote-login.service jremote-wss.service
probe
trap - ERR
printf 'Relay 0.9.15-beta instalado.\n'
