#!/usr/bin/env python3
"""JolufaSoft Remote operator panel. The web listener and ADB stay separate."""
import argparse
import contextlib
import getpass
import hashlib
import hmac
import http.cookies
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socket
import socketserver
import ssl
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path(__file__).resolve().parent
PNG = b"\x89PNG\r\n\x1a\n"
HOST = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*")
OPERATOR = "remote-operator-01"
ANDROID_KEYS = {
    "back": 4, "home": 3, "recent": 187, "up": 19, "down": 20,
    "left": 21, "right": 22, "enter": 23, "wake": 224,
}
PUBLIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/panel.css": ("panel.css", "text/css; charset=utf-8"),
    "/panel.js": ("panel.js", "application/javascript; charset=utf-8"),
}


class PanelError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, new_url):
        return None


def relay_request(host, path, payload, token=""):
    port = 8443 if host.endswith(".ts.net") else 443
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        f"https://{host}:{port}/jremote/{path}", json.dumps(payload).encode(), headers,
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=10) as response:
            body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise PanelError("El relay envió una respuesta demasiado grande.")
            return json.loads(body)
    except urllib.error.HTTPError as error:
        raise PanelError(f"El relay rechazó la solicitud (HTTP {error.code}).") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise PanelError("No se pudo conectar al relay por HTTPS.") from error


class RelaySocket:
    """Present an authenticated binary WebSocket as the socket Paramiko expects."""

    def __init__(self, websocket, host):
        self.websocket = websocket
        self.peer = (host, 443)
        self.buffer = bytearray()

    def settimeout(self, timeout):
        self.websocket.settimeout(timeout)

    def getpeername(self):
        return self.peer

    def recv(self, count):
        from websocket import WebSocketTimeoutException
        while not self.buffer:
            try:
                op, data = self.websocket.recv_data()
            except WebSocketTimeoutException as error:
                raise socket.timeout() from error
            if op == 8:
                return b""
            if op != 2:
                raise OSError("El relay envió una trama que no es binaria.")
            self.buffer.extend(data)
        chunk = bytes(self.buffer[:count])
        del self.buffer[:count]
        return chunk

    def send(self, data):
        self.websocket.send_binary(bytes(data))
        return len(data)

    def close(self):
        self.websocket.close(timeout=1)


def load_operator_key(path, paramiko):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        if path.stat().st_mode & 0o077:
            raise PanelError(f"La clave del operador necesita permisos 600: {path}")
        return paramiko.ECDSAKey.from_private_key_file(str(path))
    key = paramiko.ECDSAKey.generate(bits=256)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as file:
        key.write_private_key(file)
    return key


def relay_login(host, username, key_path):
    import paramiko

    key = load_operator_key(key_path, paramiko)
    login = relay_request(host, "login", {
        "username": username, "password": getpass.getpass("Contraseña del operador: "),
        "name": "Control web", "publicKey": f"{key.get_name()} {key.get_base64()} jremote-web",
        "role": OPERATOR, "websocket": not host.endswith(".ts.net"),
    })
    return login["token"], key


def relay_email_login(host, email, key_path):
    import paramiko

    key = load_operator_key(key_path, paramiko)
    dev_key_path = key_path.with_name(key_path.stem + "-device.key")
    dev_key = load_operator_key(dev_key_path, paramiko)
    challenge = relay_request(host, "email/start", {"email": email.strip().lower()})["challenge"]
    code = input("Código de 8 dígitos enviado al correo: ").strip()
    if not re.fullmatch(r"[0-9]{8}", code):
        raise PanelError("El código debe tener 8 dígitos.")
    result = relay_request(host, "email/verify", {
        "challenge": challenge,
        "code": code,
        "name": "Control web",
        "websocket": not host.endswith(".ts.net"),
        "publicKeys": {
            OPERATOR: f"{key.get_name()} {key.get_base64()} jremote-web-op",
            "remote-device-01": f"{dev_key.get_name()} {dev_key.get_base64()} jremote-web-dev",
        },
    })
    return result["permissions"][OPERATOR]["token"], key


@contextlib.contextmanager
def relay_target(host, token, key, device):
    import paramiko
    import websocket

    profile = relay_request(host, "connect", {"id": device["id"]}, token)
    relay_port = profile["relayPort"]
    if type(relay_port) is not int or not 1024 <= relay_port <= 65535:
        raise PanelError("El relay devolvió un puerto inválido.")

    with contextlib.ExitStack() as cleanup:
        if host.endswith(".ts.net"):
            if profile["host"] != host or type(profile["port"]) is not int or not 1 <= profile["port"] <= 65535:
                raise PanelError("El transporte no coincide con el relay configurado.")
            stream = cleanup.enter_context(socket.create_connection((host, profile["port"]), 10))
        else:
            ws = websocket.create_connection(
                f"wss://{host}/jremote/tunnel",
                header={"Authorization": f"Bearer {token}", "X-Jremote-Role": "operator"},
                timeout=10, redirect_limit=0, http_no_proxy=[host],
            )
            stream = RelaySocket(ws, host)
            cleanup.callback(stream.close)
        transport = paramiko.Transport(stream)
        cleanup.callback(transport.close)
        transport.start_client(timeout=10)
        actual = "SHA256:" + b64encode(hashlib.sha256(transport.get_remote_server_key().asbytes()).digest()).decode().rstrip("=")
        if not hmac.compare_digest(actual, profile["fingerprint"]):
            raise PanelError("La huella SSH del relay no coincide.")
        transport.auth_publickey(OPERATOR, key)
        if not transport.is_authenticated():
            raise PanelError("El relay no autorizó la clave SSH del operador.")

        class Forward(socketserver.BaseRequestHandler):
            def handle(self):
                try:
                    channel = transport.open_channel(
                        "direct-tcpip", ("127.0.0.1", relay_port), self.client_address, timeout=8,
                    )
                except (paramiko.SSHException, OSError):
                    return
                with contextlib.closing(channel):
                    import select
                    try:
                        while transport.is_active():
                            readable, _, _ = select.select([self.request, channel], [], [], 5)
                            for source in readable:
                                data = source.recv(32_768)
                                if not data:
                                    return
                                destination = channel if source is self.request else self.request
                                destination.sendall(data)
                    except OSError:
                        return

        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Forward) as forward:
            forward.daemon_threads = True
            thread = threading.Thread(target=forward.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"127.0.0.1:{forward.server_address[1]}"
            finally:
                forward.shutdown()
                thread.join()


class Android:
    def __init__(self, adb, serial, label):
        self.adb = adb
        self.serial = serial
        self.label = label
        self.lock = threading.Lock()
        self.frame = None

    def command(self, *args):
        try:
            result = subprocess.run([self.adb, "-s", self.serial, *args], capture_output=True, timeout=6)
        except subprocess.TimeoutExpired as error:
            raise PanelError("Android demoró demasiado en responder.") from error
        if result.returncode:
            if b"unauthorized" in result.stderr:
                raise PanelError("Autoriza la nueva clave ADB en el Android asistido y vuelve a probar.")
            raise PanelError("El Android asistido no responde por ADB.")
        return result.stdout

    def diagnostics(self):
        state = self.command("get-state").decode("utf-8", errors="replace").strip()
        if state != "device":
            raise PanelError("ADB no confirmó que el teléfono esté disponible.")
        result = {"adb": True}
        with contextlib.suppress(PanelError):
            result["android"] = self.command("shell", "getprop", "ro.build.version.release").decode(
                "utf-8", errors="replace",
            ).strip()[:32]
        with contextlib.suppress(PanelError):
            battery = self.command("shell", "dumpsys", "battery").decode("utf-8", errors="replace")
            level = re.search(r"^\s*level:\s*([0-9]{1,3})\s*$", battery, re.MULTILINE)
            scale = re.search(r"^\s*scale:\s*([0-9]{1,5})\s*$", battery, re.MULTILINE)
            if level and scale and 0 <= int(level[1]) <= int(scale[1]) and int(scale[1]):
                result["battery"] = round(int(level[1]) * 100 / int(scale[1]))
        return result

    def packages(self, category):
        flag = {"installed": "-3", "system": "-s"}.get(category) if isinstance(category, str) else None
        if flag is None:
            raise PanelError("Elige aplicaciones instaladas o del sistema.")
        user = self.command("shell", "am", "get-current-user").decode("utf-8", errors="replace").strip()
        if not re.fullmatch(r"[0-9]{1,9}", user):
            raise PanelError("Android no devolvió el usuario activo.")
        output = self.command("shell", "pm", "list", "packages", "--user", user, flag).decode(
            "utf-8", errors="replace",
        )
        packages = sorted({
            line.removeprefix("package:") for line in output.splitlines()
            if re.fullmatch(r"package:[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*", line)
        })
        if output.strip() and not packages:
            raise PanelError("Android no devolvió un inventario de aplicaciones válido.")
        return packages

    def app_action(self, package_name, action):
        actions = {
            "stop": "am force-stop",
            "freeze": "pm disable-user",
            "unfreeze": "pm default-state",
            "suspend": "pm suspend",
            "resume": "pm unsuspend",
        }
        operation = actions.get(action)
        if operation is None:
            raise PanelError("Acción de aplicación no permitida.")
        if (
            not isinstance(package_name, str)
            or package_name == "com.jolufasoft.remote"
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", package_name)
        ):
            raise PanelError("Nombre de paquete inválido o protegido.")
        script = (
            "u=$(am get-current-user) || exit\n"
            "case \"$u\" in ''|*[!0-9]*) exit 2;; esac\n"
            f"installed=$(pm list packages -3 --user \"$u\" '{package_name}') || exit\n"
            f"printf '%s\\n' \"$installed\" | grep -Fqx 'package:{package_name}' || exit 3\n"
            f"{operation} --user \"$u\" '{package_name}' && printf '\\n%s\\n' 'JREMOTE_APP_ACTION_OK'"
        )
        output = self.command("shell", script).decode("utf-8", errors="replace")
        if "JREMOTE_APP_ACTION_OK" not in output:
            raise PanelError("Android rechazó la operación para esta aplicación.")
        return {"ok": True, "package": package_name, "action": action}

    def screenshot(self):
        with self.lock:
            data = self.command("exec-out", "screencap", "-p")
            if not data.startswith(PNG) or len(data) < 24 or len(data) > 24_000_000 or data[12:16] != b"IHDR":
                raise PanelError("Android no devolvió una captura PNG.")
            width, height = struct.unpack(">II", data[16:24])
            if not 1 <= width <= 8192 or not 1 <= height <= 8192:
                raise PanelError("La captura tiene dimensiones inválidas.")
            self.frame = (width, height)
            return data

    def input(self, event):
        with self.lock:
            kind = event.get("kind")
            if kind == "key":
                key = ANDROID_KEYS.get(event.get("key"))
                if key is None:
                    raise PanelError("Tecla fuera de los controles disponibles.")
                self.command("shell", "input", "keyevent", str(key))
                return
            if kind not in {"tap", "swipe"} or self.frame is None:
                raise PanelError("Espera a que se vea la pantalla del Android.")
            width, height = self.frame

            def coordinate(name, length):
                value = event.get(name)
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                    raise PanelError("Coordenada fuera de la pantalla.")
                return str(min(length - 1, round(value * length)))

            pixels = [coordinate("x", width), coordinate("y", height)]
            if kind == "swipe":
                pixels += [coordinate("endX", width), coordinate("endY", height), "320"]
            self.command("shell", "input", kind, *pixels)


class TargetChanged(PanelError):
    pass


class PanelTargets:
    def __init__(self, adb, *, android=None, relay=None, requested=None):
        self.adb = adb
        self.android = android
        self.relay = relay
        self.only_id = None
        self.devices = []
        self.device_id = None
        self.generation = 0
        self.next_refresh = 0
        self.directory_error = ""
        self.connection = contextlib.ExitStack()
        self.lock = threading.Lock()
        if relay and requested:
            self.refresh()
            if self.directory_error:
                raise PanelError(self.directory_error)
            matches = [item for item in self.devices if requested in (item["id"], item["name"])]
            if len(matches) != 1:
                raise PanelError("El teléfono indicado no figura con un nombre o ID único.")
            self.only_id = matches[0]["id"]
            self.devices = matches

    def refresh(self, force=False):
        if not self.relay or not force and time.monotonic() < self.next_refresh:
            return
        self.next_refresh = time.monotonic() + 8
        host, token, _ = self.relay
        try:
            payload = relay_request(host, "devices", {}, token)
            devices = (
                payload["devices"]
                if isinstance(payload.get("devices"), list)
                else [row for row in payload.get("items", []) if row.get("canReceive")]
            )
        except (PanelError, KeyError, ValueError):
            self.directory_error = "No se pudo actualizar la lista de teléfonos."
            return
        self.directory_error = ""
        self.devices = [item for item in devices if self.only_id is None or item["id"] == self.only_id]
        if self.device_id and not any(item["id"] == self.device_id for item in self.devices):
            self.disconnect()

    def _status_locked(self):
        return {
            "device": self.android.label if self.android else "Teléfonos",
            "deviceId": self.device_id, "devices": self.devices, "generation": self.generation,
            "selected": self.android is not None, "relay": self.relay is not None,
            "directoryError": self.directory_error,
        }

    def status(self):
        with self.lock:
            self.refresh()
            return self._status_locked()

    def disconnect(self):
        had_target = self.device_id is not None or self.android is not None
        self.generation += 1
        self.device_id = None
        self.android = None
        self.connection.close()
        if had_target and self.relay:
            host, token, _ = self.relay
            with contextlib.suppress(PanelError):
                relay_request(host, "disconnect", {}, token)

    def select(self, device_id):
        if not self.relay or not isinstance(device_id, str):
            raise PanelError("Elige un teléfono de la lista.")
        import paramiko
        import websocket

        with self.lock:
            self.refresh(force=True)
            if self.directory_error:
                raise PanelError(self.directory_error)
            device = next((item for item in self.devices if item["id"] == device_id), None)
            if device is None:
                raise PanelError("El teléfono ya no está disponible para esta cuenta.")
            self.disconnect()
            try:
                with contextlib.ExitStack() as cleanup:
                    serial = cleanup.enter_context(relay_target(*self.relay, device))
                    cleanup.callback(self.disconnect_adb, serial)
                    subprocess.run([self.adb, "connect", serial], capture_output=True, timeout=10)
                    android = Android(self.adb, serial, device["name"])
                    android.command("get-state")
                    self.android = android
                    self.device_id = device_id
                    self.connection = cleanup.pop_all()
            except (OSError, KeyError, ValueError, subprocess.TimeoutExpired, paramiko.SSHException, websocket.WebSocketException) as error:
                raise PanelError("No se pudo abrir la conexión con el teléfono.") from error

    def disconnect_adb(self, serial):
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run([self.adb, "disconnect", serial], capture_output=True, timeout=5)

    def release(self, generation):
        with self.lock:
            self.checked_target(generation)
            if not self.relay:
                raise PanelError("La conexión ADB directa se gestiona desde la terminal.")
            self.disconnect()

    def diagnostics(self, generation):
        with self.lock:
            return self.checked_target(generation).diagnostics()

    def packages(self, generation, category):
        with self.lock:
            return self.checked_target(generation).packages(category)

    def app_action(self, generation, package_name, action):
        with self.lock:
            return self.checked_target(generation).app_action(package_name, action)

    def rename_device(self, device_id, name):
        if not self.relay or not isinstance(device_id, str) or not isinstance(name, str) or not name.strip():
            raise PanelError("Indica un dispositivo y nombre válidos.")
        host, token, _ = self.relay
        with self.lock:
            relay_request(host, "devices/name", {"id": device_id, "name": name.strip()}, token)
            self.refresh(force=True)
            return self._status_locked()

    def remove_device(self, device_id):
        if not self.relay or not isinstance(device_id, str) or not device_id:
            raise PanelError("Indica un dispositivo válido.")
        host, token, _ = self.relay
        with self.lock:
            if self.device_id == device_id:
                self.disconnect()
            relay_request(host, "devices/remove", {"id": device_id}, token)
            self.refresh(force=True)
            return self._status_locked()

    def help_requests(self):
        if not self.relay:
            return {"requests": [], "relay": False}
        host, token, _ = self.relay
        res = relay_request(host, "help/requests/list", {"direction": "received"}, token)
        requests = res.get("requests", [])
        for req in requests:
            if req.get("status") == "sent" and isinstance(req.get("id"), str):
                with contextlib.suppress(PanelError):
                    relay_request(host, "help/requests/ack", {"id": req["id"], "state": "received"}, token)
                    req["status"] = "received"
        return {"requests": requests, "relay": True}

    def reply_help_request(self, request_id, text, status="accepted"):
        if not self.relay:
            raise PanelError("Las solicitudes de ayuda requieren conexión al relay.")
        if not isinstance(request_id, str) or not request_id.strip():
            raise PanelError("Selecciona una solicitud válida.")
        if not isinstance(text, str) or not text.strip():
            raise PanelError("Indica un mensaje de respuesta.")
        host, token, _ = self.relay
        payload = {"id": request_id.strip(), "kind": "quick_reply", "text": text.strip()[:400]}
        if status in ("accepted", "scheduled", "in_progress", "resolved"):
            payload["status"] = status
        res = relay_request(host, "help/requests/reply", payload, token)
        return {"request": res.get("request", {})}

    def checked_target(self, generation):
        if type(generation) is not int or generation != self.generation:
            raise TargetChanged("El teléfono seleccionado cambió. Actualiza la vista.")
        if self.android is None:
            raise PanelError("Selecciona un teléfono para iniciar el control.")
        return self.android

    def screenshot(self, generation):
        with self.lock:
            return self.checked_target(generation).screenshot()

    def input(self, event):
        with self.lock:
            self.checked_target(event.get("generation")).input(event)


class PanelHTTP(ThreadingHTTPServer):
    slots = threading.BoundedSemaphore(16)
    tls = None

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        if self.server.tls:
            self.request = self.server.tls.wrap_socket(self.request, server_side=True)
        super().setup()

    def log_message(self, *_):
        pass

    def reply(self, status, body, content_type="application/json; charset=utf-8", cookie=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def json_reply(self, status, value, cookie=None):
        self.reply(status, json.dumps(value, ensure_ascii=False).encode(), cookie=cookie)

    def valid_host(self):
        return self.headers.get("Host", "").lower() == self.server.panel_host

    def authorized(self):
        cookies = http.cookies.SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return False
        cookie = cookies.get("jremote_session")
        return cookie is not None and hmac.compare_digest(cookie.value, self.server.session)

    def do_GET(self):
        if not self.valid_host():
            self.json_reply(421, {"error": "Dirección del panel inválida."})
            return
        resource = PUBLIC_FILES.get(self.path)
        if resource:
            self.reply(200, (HOME / "static" / resource[0]).read_bytes(), resource[1])
            return
        path, _, query = self.path.partition("?")
        if path not in ("/api/status", "/api/frame", "/api/help-requests"):
            self.json_reply(404, {"error": "Ruta desconocida."})
            return
        if not self.authorized():
            self.json_reply(401, {"error": "Ingresa el código del panel."})
            return
        try:
            if path == "/api/status":
                self.json_reply(200, self.server.targets.status())
            elif path == "/api/help-requests":
                self.json_reply(200, self.server.targets.help_requests())
            else:
                generation = urllib.parse.parse_qs(query, max_num_fields=8).get("generation", [""])[0]
                revision = int(generation) if re.fullmatch(r"[0-9]{1,16}", generation) else None
                self.reply(200, self.server.targets.screenshot(revision), "image/png")
        except TargetChanged as error:
            self.json_reply(409, {"error": str(error)})
        except ValueError:
            self.json_reply(400, {"error": "Solicitud inválida."})
        except PanelError as error:
            self.json_reply(503, {"error": str(error)})

    def do_POST(self):
        if not self.valid_host() or self.headers.get("Origin") != self.server.origin:
            self.json_reply(403, {"error": "Origen del panel inválido."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 2048 or self.headers.get_content_type() != "application/json":
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, TimeoutError):
            self.json_reply(400, {"error": "Solicitud inválida."})
            return
        if self.path == "/api/login":
            code = data.get("code")
            if not isinstance(code, str) or not code.isascii() or not hmac.compare_digest(code, self.server.code):
                self.json_reply(401, {"error": "Código incorrecto."})
                return
            flags = "; Path=/; HttpOnly; SameSite=Strict"
            if self.server.origin.startswith("https://"):
                flags += "; Secure"
            self.json_reply(200, {}, f"jremote_session={self.server.session}{flags}")
            return
        if self.path not in (
            "/api/input", "/api/device", "/api/device/rename", "/api/device/remove",
            "/api/release", "/api/diagnostics", "/api/packages", "/api/app/action",
            "/api/help-reply",
        ):
            self.json_reply(404, {"error": "Ruta desconocida."})
            return
        if not self.authorized():
            self.json_reply(401, {"error": "La sesión del panel expiró."})
            return
        try:
            if self.path == "/api/device":
                self.server.targets.select(data.get("id"))
                self.json_reply(200, self.server.targets.status())
            elif self.path == "/api/device/rename":
                self.json_reply(200, self.server.targets.rename_device(data.get("id"), data.get("name")))
            elif self.path == "/api/device/remove":
                self.json_reply(200, self.server.targets.remove_device(data.get("id")))
            elif self.path == "/api/help-reply":
                self.json_reply(200, self.server.targets.reply_help_request(
                    data.get("id"), data.get("text"), data.get("status", "accepted"),
                ))
            elif self.path == "/api/release":
                self.server.targets.release(data.get("generation"))
                self.json_reply(200, self.server.targets.status())
            elif self.path == "/api/diagnostics":
                self.json_reply(200, self.server.targets.diagnostics(data.get("generation")))
            elif self.path == "/api/packages":
                packages = self.server.targets.packages(data.get("generation"), data.get("category"))
                self.json_reply(200, {"packages": packages})
            elif self.path == "/api/app/action":
                result = self.server.targets.app_action(
                    data.get("generation"), data.get("package"), data.get("action"),
                )
                self.json_reply(200, result)
            else:
                self.server.targets.input(data)
                self.json_reply(200, {"ok": True})
        except TargetChanged as error:
            self.json_reply(409, {"error": str(error)})
        except (PanelError, TypeError) as error:
            self.json_reply(400, {"error": str(error)})


def run_panel(options, targets):
    listen = ipaddress.ip_address(options.listen)
    if (options.cert is None) != (options.tls_key is None):
        raise PanelError("Indica ambos archivos de TLS.")
    if listen.is_unspecified or listen.is_multicast:
        raise PanelError("Indica la dirección IPv4 concreta de la interfaz.")
    if not listen.is_loopback and not options.cert:
        raise PanelError("Para escuchar fuera de la computadora, configura TLS con --cert y --tls-key.")
    host = f"[{listen}]" if listen.version == 6 else str(listen)
    origin = options.public_origin or f"{'https' if options.cert else 'http'}://{host}:{options.port}"
    parsed = urllib.parse.urlsplit(origin)
    if not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username:
        raise PanelError("Indica solo un origen, por ejemplo https://panel.ejemplo.uy.")
    if options.public_origin and (not listen.is_loopback or parsed.scheme != "https"):
        raise PanelError("El proxy HTTPS requiere que el panel escuche en loopback.")
    if listen.version == 6:
        raise PanelError("Usa una dirección IPv4 para el panel.")
    with PanelHTTP((str(listen), options.port), Handler) as server:
        server.code = secrets.token_urlsafe(16)
        server.session = secrets.token_urlsafe(32)
        server.panel_host = parsed.netloc.lower()
        server.origin = origin
        server.targets = targets
        if options.cert:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            tls.load_cert_chain(options.cert, options.tls_key)
            server.tls = tls
        print(f"Panel: {origin}\nCódigo de acceso: {server.code}", flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="Control web de JolufaSoft Remote")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--adb-serial")
    source.add_argument("--relay")
    parser.add_argument("--operator", default=OPERATOR)
    parser.add_argument("--email", help="Iniciar sesión en el relay mediante correo electrónico verificado")
    parser.add_argument("--device")
    parser.add_argument("--ssh-key", type=Path, default=Path("~/.config/jremote-web/operador.key").expanduser())
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--cert")
    parser.add_argument("--tls-key")
    parser.add_argument("--public-origin")
    options = parser.parse_args()
    if not 1 <= options.port <= 65535:
        parser.error("Usa un puerto de 1 a 65535.")
    adb = shutil.which("adb")
    if not adb:
        parser.error("Instala Android Platform-Tools y agrega adb al PATH.")
    if options.relay and not HOST.fullmatch(options.relay):
        parser.error("Indica el dominio HTTPS del relay sin prefijo ni ruta.")
    try:
        if options.adb_serial:
            targets = PanelTargets(adb, android=Android(adb, options.adb_serial, options.adb_serial))
        else:
            if options.email:
                token, key = relay_email_login(options.relay, options.email, options.ssh_key)
            else:
                token, key = relay_login(options.relay, options.operator, options.ssh_key)
            targets = PanelTargets(adb, relay=(options.relay, token, key), requested=options.device)
        try:
            run_panel(options, targets)
        finally:
            targets.disconnect()
    except KeyboardInterrupt:
        return 0
    except (PanelError, OSError, ValueError, KeyError, ImportError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"JolufaSoft Remote: {error}\n")


if __name__ == "__main__":
    main()
