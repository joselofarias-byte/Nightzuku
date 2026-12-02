#!/usr/bin/env bash
set -euo pipefail

apk=(remote-assistance/dist/local/JolufaSoft-Remote-*-local.apk)
[[ ${#apk[@]} -eq 1 && -f ${apk[0]} ]]
mkdir -p screenshots
adb install "${apk[0]}"
adb shell wm size 1080x2400
adb shell wm density 440
adb shell cmd uimode night yes
adb shell input keyevent KEYCODE_WAKEUP
adb shell wm dismiss-keyguard
adb shell am force-stop com.google.android.apps.nexuslauncher
adb shell am force-stop com.android.launcher3
adb logcat -c
adb shell am start -W -n com.jolufasoft.remote/com.scrcpy.remote.ui.AssistLauncherActivity

python3 - <<'PY'
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory

def adb(*args):
    return subprocess.check_output(["adb", *args], timeout=35)

def tree():
    adb("shell", "uiautomator", "dump", "/sdcard/window.xml")
    return ET.fromstring(adb("exec-out", "cat", "/sdcard/window.xml"))

def wait_for(label, attempts=8, exact=False, interactive=False):
    for _ in range(attempts):
        current = list(tree().iter("node"))
        launcher_errors = ("launcher isn't responding", "quickstep isn't responding")
        if any(any(error in node.get("text", "").casefold() for error in launcher_errors) for node in current):
            close = next((node for node in current if node.get("text", "").casefold() == "close app"), None)
            if close is not None:
                tap_node(close)
                adb("shell", "am", "start", "-W", "-n",
                    "com.jolufasoft.remote/com.scrcpy.remote.ui.AssistLauncherActivity")
                continue
        for node in current:
            if interactive and node.get("enabled") != "true":
                continue
            labels = [" ".join(node.get(key, "").split()).casefold() for key in ("text", "content-desc")]
            if label.casefold() in labels or not exact and any(label.casefold() in value for value in labels):
                return node
        time.sleep(1)
    print("Elementos visibles:", [(n.get("package"), n.get("text"), n.get("content-desc"))
                                 for n in current if n.get("text") or n.get("content-desc")], flush=True)
    print(adb("logcat", "-d", "-s", "AndroidRuntime:E").decode("utf-8", errors="replace")[-14000:], flush=True)
    raise RuntimeError("No se encontró la etiqueta " + label)

def tap_node(node):
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds")))
    adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))

def open_home():
    adb("shell", "am", "force-stop", "com.jolufasoft.remote")
    adb("shell", "am", "start", "-W", "-n",
        "com.jolufasoft.remote/com.scrcpy.remote.ui.AssistLauncherActivity")
    ensure_unlocked()

def ensure_unlocked():
    for _ in range(4):
        current = list(tree().iter("node"))
        texts = {" ".join(n.get("text", "").split()).casefold() for n in current if n.get("text")}
        edits = [n for n in current if n.get("class") == "android.widget.EditText" and n.get("enabled") == "true"]
        if any("protege jolufasoft remote" in t for t in texts) and len(edits) >= 2:
            for e in edits[:2]:
                tap_node(e)
                adb("shell", "input", "text", "246810")
            tap("Guardar protección")
            time.sleep(.6)
            continue
        if any("está bloqueado" in t or "esta bloqueado" in t for t in texts) and edits:
            tap_node(edits[0])
            adb("shell", "input", "text", "246810")
            tap("Desbloquear")
            time.sleep(.6)
            continue
        break

def ensure_advanced_mode():
    tap("Ajustes")
    current = list(tree().iter("node"))
    if any("ajustes avanzados" in n.get("text", "").casefold() for n in current):
        adb("shell", "input", "keyevent", "4")
        return
    tap("Modo de interfaz")
    tap("Modo avanzado")
    time.sleep(.4)

def tap(label):
    tap_node(wait_for(label, exact=True, interactive=True))

def seek(label):
    for _ in range(9):
        for node in tree().iter("node"):
            if label.casefold() in node.get("text", "").casefold():
                return
        adb("shell", "input", "swipe", "530", "1940", "530", "1030", "350")
    raise RuntimeError("No apareció en la pantalla: " + label)

def shot(name, label):
    wait_for(label)
    time.sleep(.35)
    image = adb("exec-out", "screencap", "-p")
    if not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("Captura PNG inválida")
    Path("screenshots", name + ".png").write_bytes(image)

# The extra account preview uses sample state on this emulator only.
if adb("shell", "getprop", "ro.kernel.qemu").strip() != b"1":
    raise RuntimeError("La vista de prueba de usuarios requiere un emulador.")
adb("root")
adb("wait-for-device")
if adb("shell", "id", "-u").strip() != b"0":
    raise RuntimeError("El emulador no permite preparar el usuario de muestra.")
package = "com.jolufasoft.remote"
owner = adb("shell", "stat", "-c", "%u", "/data/user/0/" + package).decode().strip()
if not owner.isascii() or not owner.isdigit():
    raise RuntimeError("No se pudo identificar el usuario Android de la app.")
adb("shell", "am", "force-stop", package)
prefs = "/data/user/0/" + package + "/shared_prefs"
adb("shell", "mkdir", "-p", prefs)
with TemporaryDirectory() as directory:
    fixture = Path(directory, "relay_login.xml")
    fixture.write_text(
        '<map><string name="server.OPERATOR">capturas.invalid</string>'
        '<string name="token">token-local-sin-servidor</string>'
        '<string name="server.DEVICE">capturas.invalid</string>'
        '<string name="username.OPERATOR">usuario-prueba</string>'
        '<string name="username.DEVICE">usuario-prueba</string>' 
        '<boolean name="singleSession" value="true"/>'
        '<boolean name="admin" value="true"/></map>',
        encoding="utf-8",
    )
    adb("push", str(fixture), prefs + "/relay_login.xml")
    receiver = Path(directory, "remote_assistance.xml")
    receiver.write_text(
        '<map><string name="DEVICE.host">capturas.invalid</string>'
        '<string name="DEVICE.user">remote-device-01</string>'
        '<string name="DEVICE.fingerprint">SHA256:' + 'A' * 43 + '</string></map>',
        encoding="utf-8",
    )
    adb("push", str(receiver), prefs + "/remote_assistance.xml")
adb("shell", "chown", "-R", owner + ":" + owner, prefs)
adb("shell", "chmod", "770", prefs)
adb("shell", "chmod", "660", prefs + "/relay_login.xml", prefs + "/remote_assistance.xml")
adb("shell", "restorecon", "-R", prefs)
adb("shell", "am", "start", "-W", "-n", package + "/com.scrcpy.remote.ui.AssistLauncherActivity")
ensure_unlocked()
shot("15-operador", "Tu código de asistencia")
wait_for("Conectar por código", exact=True)
seek("Activar asistencia permanente")
tap("Activar asistencia permanente")
shot("22-aceptacion-asistencia", "Aceptación de asistencia remota")
confirm = wait_for("Aceptar y activar", exact=True)
assert confirm.get("enabled") == "false"
seek("Acepto por decisión propia")
shot("23-aceptacion-voluntaria", "Acepto por decisión propia")
tap_node(wait_for("Acepto por decisión propia"))
assert wait_for("Aceptar y activar", exact=True).get("enabled") == "false"
tap("No aceptar")
open_home()
seek("Perfil · Personalizado")
tap("Perfil · Personalizado")
shot("24-perfil-de-asistencia", "Permitir solicitar activación de asistencia remota")
tap("Personalizado")
shot("25-tipos-de-perfil", "Persona vulnerable")
tap("Persona vulnerable")
tap("Guardar")
wait_for("La asistencia remota está deshabilitada en este perfil")
seek("Activar asistencia permanente")
assert wait_for("Activar asistencia permanente", exact=True).get("enabled") == "false"
open_home()
seek("Perfil · Persona vulnerable")
tap("Perfil · Persona vulnerable")
permissions = (
    "Permitir solicitar activación de asistencia remota",
    "Permitir Avisos",
    "Permitir Cuidado y localización",
)
text_size = "Agrandar los controles de asistencia"
tap("Autorizar todo")
for permission in permissions:
    assert wait_for(permission, exact=True).get("checked") == "true"
tap("Solo acceso")
assert wait_for(permissions[0], exact=True).get("checked") == "true"
for permission in permissions[1:]:
    assert wait_for(permission, exact=True).get("checked") == "false"
assert wait_for(text_size, exact=True).get("checked") == "true"
shot("27-solo-asistencia-remota", "Solo acceso")
tap("Negar todo")
for permission in permissions:
    assert wait_for(permission, exact=True).get("checked") == "false"
assert wait_for(text_size, exact=True).get("checked") == "true"
shot("26-permisos-del-perfil", "Negar todo")
tap("Guardar")
wait_for("La asistencia remota está deshabilitada en este perfil")
# A force-stop interrupts queued SharedPreferences writes. Wait for the saved flags on disk.
for _ in range(8):
    profile = ET.fromstring(adb("shell", "cat", prefs + "/assisted_profile.xml"))
    saved = {node.get("name"): node.get("value") for node in profile.findall("boolean")}
    if all(saved.get(key) == "false" for key in ("remote", "alerts", "care")):
        break
    time.sleep(.35)
else:
    raise RuntimeError("El perfil no guardó la denegación de las tres opciones.")
open_home()
seek("Perfil · Persona vulnerable")
tap("Perfil · Persona vulnerable")
for permission in permissions:
    assert wait_for(permission, exact=True).get("checked") == "false"
adb("shell", "input", "keyevent", "4")
open_home()
tap("Ajustes")
shot("03-menu", "Permisos y seguridad")
assert all("Cerrar sesión" != n.get("text", "") for n in tree().iter("node"))
tap("Cuenta y respaldos")
tap("Agregar usuario")
shot("05-agregar-usuario", "Agregar usuario")

try:
    wait_for("Generar contraseña", attempts=1)
except RuntimeError:
    adb("shell", "input", "swipe", "540", "1750", "540", "870", "350")
tap("Generar contraseña")
shot("06-fortaleza-y-confirmacion", "Seguridad estimada · Alta")

# Reset the emulator app before testing the signed-out screens.
adb("shell", "pm", "clear", package)
open_home()

shot("01-inicio", "Asistencia remota simple y segura")
wait_for("Ingresar con correo", exact=True)
wait_for("Ingresar con usuario y contraseña", exact=True)
wait_for("Continuar sin cuenta", exact=True)
def assert_hidden(*labels):
    actual = {node.get("text", "") for node in tree().iter("node")}
    assert not actual.intersection(labels), actual.intersection(labels)

assert_hidden("Nombre del teléfono", "Servidor · Oracle · JolufaSoft ▾", "Dirección IP")
tap("Ingresar con usuario y contraseña")
wait_for("Recordar mi sesión")
open_home()
ensure_advanced_mode()
tap("Ajustes")
tap("Ajustes avanzados")
tap("Configuración de servidores")
shot("16-servidores", "Tailscale · Oracle A1 Hop")
adb("shell", "input", "keyevent", "4")
open_home()
tap("Ajustes")
tap("Permisos y seguridad")
shot("28-centro-permisos", "Centro de permisos")
adb("shell", "input", "keyevent", "4")
open_home()
tap("Ajustes")
tap("Comunicaciones y ubicación")
tap("Avisos entre teléfonos")
seek("Autorizar identificación de llamadas")
shot("14-avisos", "Permisos de este dispositivo")
seek("Avisar de SMS enviados")
shot("20-sms-enviados", "Avisar de SMS enviados")
seek("Avisar de llamadas salientes")
shot("21-llamadas-salientes", "Avisar de llamadas salientes")
open_home()
tap("Ajustes")
tap("Cuenta y respaldos")
tap("Respaldo y restauración")
shot("12-respaldo", "Respaldo y restauración")
adb("shell", "input", "keyevent", "4")

open_home()
tap("Ajustes")
tap("Servicio y recuperación")
tap("Configurar ADB de este teléfono")
shot("02-configuracion-adb", "Vincular este teléfono")
wait_for("detecta el puerto automáticamente")
assert all("ingresar puerto" not in n.get("text", "").casefold() for n in tree().iter("node"))
adb("shell", "input", "keyevent", "4")
tap("Ajustes")
tap("Ajustes avanzados")
tap("Herramientas del dispositivo")
shot("04-herramientas", "Verificar conectividad")

open_home()
tap("Ajustes")
tap("Ajustes avanzados")
tap("Conexión local por ADB")
shot("07-dispositivos-adb", "Tus dispositivos")
tap("Vincular dispositivo")
shot("13-vinculacion-wifi", "Buscando dispositivos")
assert_hidden("Dirección IP", "Puerto de vinculación")
adb("shell", "input", "keyevent", "4")
tap("Ajustes")
shot("08-ajustes-duplicacion", "Ajustes de duplicación")
open_home()
tap("Ajustes")
tap("Comunicaciones y ubicación")
tap("Cuidado y localización")
shot("09-cuidado", "Ver última ubicación en el mapa")
tap("Ver última ubicación en el mapa")
shot("10-mapa-sin-ubicacion", "Todavía no hay una ubicación recibida.")
wait_for("Mapa de ubicación")
adb("shell", "input", "keyevent", "4")
tap("Proveedor del mapa")
shot("11-proveedor-mapa", "Dirección HTTPS del estilo del mapa")
adb("shell", "input", "keyevent", "4")
seek("Agregar zona")
tap("Agregar zona")
shot("18-editor-de-zona", "Radio en metros")
adb("shell", "input", "keyevent", "4")
seek("Elegir aplicaciones")
tap("Elegir aplicaciones")
shot("19-selector-de-aplicaciones", "Aplicaciones seleccionadas")
open_home()
tap("Ajustes")
tap("Acerca de JolufaSoft Remote")
shot("31-acerca-de", "Cerca, estés donde estés.")
adb("shell", "input", "keyevent", "4")
open_home()
tap("Seguridad del dispositivo")
shot("30-seguridad-dispositivo", "Seguridad del dispositivo")
open_home()
adb("shell", "am", "start", "-W", "-n", package + "/com.scrcpy.remote.ui.OneTapHelpActivity")
shot("29-asistencia-un-toque", "Asistencia a un toque")
PY
