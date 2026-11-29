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


@contextlib.contextmanager
def relay_target(host, username, requested, key_path):
    import paramiko
    import websocket

    key = load_operator_key(key_path, paramiko)
    secret = getpass.getpass("Contraseña del operador: ")
    login = relay_request(host, "login", {
        "username": username, "password": secret, "name": "Control web",
        "publicKey": f"{key.get_name()} {key.get_base64()} jremote-web",
        "role": OPERATOR, "websocket": not host.endswith(".ts.net"),
    })
    del secret
    token = login["token"]
    devices = login.get("devices") or relay_request(host, "devices", {}, token).get("devices", [])
    if not devices:
        raise PanelError("El relay no devolvió teléfonos para esta cuenta.")
    if requested:
        matches = [item for item in devices if item["id"] == requested or item["name"] == requested]
        if len(matches) != 1:
            raise PanelError("El teléfono indicado no figura con un nombre o ID único.")
        device = matches[0]
    elif len(devices) == 1:
        device = devices[0]
    else:
        for index, item in enumerate(devices, 1):
            print(f"{index}. {item['name']} · {item.get('status', 'sin estado')}")
        choice = input("Número del teléfono: ").strip()
        if not choice.isdigit() or not 1 <= int(choice) <= len(devices):
            raise PanelError("Selecciona un número de la lista.")
        device = devices[int(choice) - 1]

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
                version = device.get("version")
                label = f"{device['name']} · {version}" if version else device["name"]
                yield f"127.0.0.1:{forward.server_address[1]}", label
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
        if self.path not in ("/api/status", "/api/frame"):
            self.json_reply(404, {"error": "Ruta desconocida."})
            return
        if not self.authorized():
            self.json_reply(401, {"error": "Ingresa el código del panel."})
            return
        try:
            if self.path == "/api/status":
                self.json_reply(200, {"device": self.server.android.label})
            else:
                self.reply(200, self.server.android.screenshot(), "image/png")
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
            self.json_reply(200, {"device": self.server.android.label}, f"jremote_session={self.server.session}{flags}")
            return
        if self.path != "/api/input":
            self.json_reply(404, {"error": "Ruta desconocida."})
            return
        if not self.authorized():
            self.json_reply(401, {"error": "La sesión del panel expiró."})
            return
        try:
            self.server.android.input(data)
            self.json_reply(200, {"ok": True})
        except (PanelError, TypeError) as error:
            self.json_reply(400, {"error": str(error)})


def run_panel(options, android):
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
        server.android = android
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
            run_panel(options, Android(adb, options.adb_serial, options.adb_serial))
        else:
            with relay_target(options.relay, options.operator, options.device, options.ssh_key) as (serial, label):
                subprocess.run([adb, "connect", serial], check=False, timeout=10)
                try:
                    run_panel(options, Android(adb, serial, label))
                finally:
                    subprocess.run([adb, "disconnect", serial], check=False, timeout=5)
    except KeyboardInterrupt:
        return 0
    except (PanelError, OSError, ValueError, KeyError, ImportError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"JolufaSoft Remote: {error}\n")


if __name__ == "__main__":
    main()
