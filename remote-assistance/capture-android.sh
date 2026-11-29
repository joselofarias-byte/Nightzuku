#!/usr/bin/env bash
set -euo pipefail

apk=(remote-assistance/dist/local/JolufaSoft-Remote-*-local.apk)
[[ ${#apk[@]} -eq 1 && -f ${apk[0]} ]]
mkdir -p screenshots
adb install "${apk[0]}"
adb shell wm size 1080x2400
adb shell wm density 440
adb shell cmd uimode night yes
adb shell am start -W -n com.jolufasoft.remote/com.scrcpy.remote.ui.AssistLauncherActivity

python3 - <<'PY'
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

def adb(*args):
    return subprocess.check_output(["adb", *args], timeout=35)

def tree():
    adb("shell", "uiautomator", "dump", "/sdcard/window.xml")
    return ET.fromstring(adb("exec-out", "cat", "/sdcard/window.xml"))

def wait_for(label):
    for _ in range(8):
        for node in tree().iter("node"):
            if label.casefold() in (node.get("text", "") + node.get("content-desc", "")).casefold():
                return node
        time.sleep(1)
    raise RuntimeError("No se encontró la etiqueta " + label)

def tap(label):
    node = wait_for(label)
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds")))
    adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))

def shot(name, label):
    wait_for(label)
    time.sleep(.35)
    image = adb("exec-out", "screencap", "-p")
    if not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("Captura PNG inválida")
    Path("screenshots", name + ".png").write_bytes(image)

shot("01-inicio", "Configurar ADB de este teléfono")
tap("Configurar ADB de este teléfono")
shot("02-configuracion-adb", "Vincular este teléfono")
adb("shell", "input", "keyevent", "4")
tap("Menú")
shot("03-menu", "Herramientas del dispositivo")
tap("Herramientas del dispositivo")
shot("04-herramientas", "Verificar conectividad")
PY
