#!/usr/bin/env bash
set -euo pipefail

# JolufaSoft Remote — Guía y verificación reproducible de aceptación entre dos dispositivos (0.9.21-beta)
# Escenario principal:
#   Dispositivo A (Mamá, p.ej. OPPO): solicita ayuda urgente («Hijo, no puedo abrir Facebook»)
#   Dispositivo B (Hijo, p.ej. HONOR 200): recibe notificación, responde, recibe autorización acotada y asiste.

RELAY_HOST="${JREMOTE_RELAY_HOST:-remoto.jolufasoft.com}"
APK_PATH="${1:-/sdcard/Download/JolufaSoft-Remote-0.9.21-beta.apk}"
SCRIPT_DIR="$(cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== 1. Verificación del relay ($RELAY_HOST) ==="
curl -fsS --max-time 8 "https://${RELAY_HOST}/jremote/health" | python3 -m json.tool

echo "=== 2. Verificación criptográfica de firma permanente del APK ==="
if [[ ! -f "$APK_PATH" ]]; then
    echo "Falta APK firmada en: $APK_PATH" >&2
    echo "Fírmala antes con JolufaSoft-Remote-clave-permanente.p12 y vuelve a ejecutar." >&2
    exit 1
fi
bash "$SCRIPT_DIR/verify-release-signature.sh" "$APK_PATH"

echo "=== 3. Detección de dispositivos conectados por ADB ==="
adb devices -l

cat <<'CHECKLIST'

=== 4. Lista de comprobación física entre Dispositivo A (Mamá) y Dispositivo B (Hijo) ===
[ ] 1. Instalar APK verificada sobre versión previa (conservar cuenta, bloqueos y dispositivos):
      adb -s <SERIAL_MAMA> install -r "$APK_PATH"
      adb -s <SERIAL_HIJO> install -r "$APK_PATH"
[ ] 2. Primer inicio obligatorio en ambos equipos: verificar alta de PIN >= 6 dígitos y que Recientes oculte pantalla.
[ ] 3. Desde Mamá (incluso bloqueada/minimizada mediante notificación o widget «Necesito ayuda»):
      - Abrir "Solicitar ayuda" -> elegir contacto Hijo -> prioridad 🔴 Urgente -> problema "No puedo abrir una aplicación"
      - Mensaje: "Hijo, no puedo abrir Facebook" -> Enviar.
      - Verificar en Centro de asistencia que figura "Enviada" (NO "Recibida" antes de que Hijo sincronice).
[ ] 4. Verificar seguridad Fail-Closed en Hijo antes de autorización:
      - Confirmar que Hijo NO ve botón "Asistir ahora" habilitado ni puede abrir túnel sin aprobación de Mamá.
[ ] 5. Respuesta rápida y autorización en tiempo real:
      - Hijo recibe push / sincroniza -> Mamá ve transición real a "Recibida" y luego "Leída".
      - Hijo pulsa "Ya te atiendo, mamá." -> Mamá recibe respuesta en tarjeta.
      - Mamá pulsa "Autorizar asistencia (60 min)" -> Hijo pulsa "Asistir ahora" -> inicia sesión scrcpy autorizada y resuelve Facebook.
[ ] 6. Prueba de revocación / Parada de emergencia y Transferencia E2EE:
      - En Hijo: marcar solicitud como "Resuelta" o desde Mamá (incluso con pantalla bloqueada) pulsar "Parada de emergencia".
      - Verificar corte inmediato del túnel ADB en <= 1s y rechazo de reconexión.
      - Enviar un archivo de prueba por "Transferencia segura de archivos" y verificar aceptación + SHA-256 final.
CHECKLIST
