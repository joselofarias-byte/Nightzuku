#!/usr/bin/env python3
"""Authenticated WebSocket transport for SSH tunneling (/jremote/tunnel) and push signaling (/jremote/events)."""
import asyncio
import hashlib
import hmac
import json
import sys
import time
from collections import Counter
from http import HTTPStatus
from pathlib import Path

from websockets.datastructures import MultipleValuesError
from websockets.exceptions import ConnectionClosed
from websockets.legacy.server import WebSocketServerProtocol, serve

STATE = Path("/var/lib/jremote-login/state.json")
SSH_HOST, SSH_PORT = "127.0.0.1", 2223
PORT = 17667
PATH = "/jremote/tunnel"
EVENTS_PATH = "/jremote/events"
ACTIVE = Counter()
EVENT_SUBSCRIBERS = Counter()


def events_file():
    return STATE.with_name("events.json")


def authenticated(headers):
    try:
        token = headers.get("Authorization", "")
        role = headers.get("X-Jremote-Role", "")
    except (ValueError, MultipleValuesError):
        return None
    if not token.startswith("Bearer ") or len(token) != 50 or role not in ("operator", "device"):
        return None
    digest = hashlib.sha256(token[7:].encode()).hexdigest()
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None
    accounts = state.get("accounts", {})
    records = state["operators"] if role == "operator" else state["devices"]
    for identity, rec in records.items():
        if (not hmac.compare_digest(digest, rec.get("token", "")) or not rec.get("authorized", True)
                or not rec.get("port") or not accounts.get(rec["account"], {}).get("enabled")):
            continue
        if role == "operator":
            target = next(((key, value) for key, value in state["devices"].items()
                           if value["port"] == rec["port"]), None)
            if target is None:
                return None
            device_id, device = target
            if not device.get("authorized", True) or not accounts.get(device["account"], {}).get("enabled"):
                return None
            same_account = rec["account"] == device["account"]
            legacy_admin = rec["account"] == "remote-operator-01" and device["account"] == "remote-device-01"
            grant = state.get("pairLinks", {}).get(device_id, {}).get(identity)
            linked = (grant and grant["account"] == rec["account"]
                      and (grant["expires"] == 0 or grant["expires"] > int(time.time())))
            now = int(time.time())
            active_session = device.get("activeSession")
            # Cross-account access granted by an owner authorization rule (help requests, advanced rules).
            by_rule = False
            if isinstance(active_session, dict) and active_session.get("authorizationId") \
                    and active_session.get("operatorId") == identity:
                rule = next((r for r in state.get("authorizations", {}).get(device["account"], [])
                             if r.get("id") == active_session["authorizationId"]), None)
                by_rule = bool(rule and rule.get("status") == "active"
                               and rule.get("targetUser") == rec["account"]
                               and (not rule.get("expiresAt") or int(rule["expiresAt"]) > now))
            if not same_account:
                for item in state.get("blacklists", {}).get(device["account"], []):
                    exp = item.get("expiresAt")
                    if exp and int(exp) <= now:
                        continue
                    kind, target = item.get("targetType"), item.get("targetId")
                    if (kind == "user" and target == rec["account"]) \
                            or (kind == "device" and target in (rec.get("deviceId"), identity)) \
                            or (kind == "request" and target in (rec["account"], rec.get("deviceId"), identity)):
                        return None
            if not (same_account or legacy_admin or linked or by_rule):
                return None
            if isinstance(active_session, dict):
                if (
                    active_session.get("revoked")
                    or int(active_session.get("expiresAt", 0)) <= int(time.time())
                    or active_session.get("operatorId") != identity
                    or active_session.get("sessionId") != rec.get("connection")
                ):
                    return None
        return digest, rec["port"], rec.get("connection")
    return None


def authenticated_events(headers):
    """Authenticate an operator or device for the push signaling stream (/jremote/events)."""
    try:
        token = headers.get("Authorization", "")
        role = headers.get("X-Jremote-Role", "")
    except (ValueError, MultipleValuesError):
        return None
    if not token.startswith("Bearer ") or len(token) != 50 or role not in ("operator", "device"):
        return None
    digest = hashlib.sha256(token[7:].encode()).hexdigest()
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None
    accounts = state.get("accounts", {})
    if role == "operator":
        for identity, rec in state.get("operators", {}).items():
            if hmac.compare_digest(digest, rec.get("token", "")) and accounts.get(rec["account"], {}).get("enabled"):
                return role, identity, rec["account"]
    else:
        for identity, rec in state.get("devices", {}).items():
            caps = (rec.get("presenceToken", ""), rec.get("token", ""))
            if (
                rec.get("authorized", True)
                and accounts.get(rec["account"], {}).get("enabled")
                and any(cap and hmac.compare_digest(digest, cap) for cap in caps)
            ):
                return role, identity, rec["account"]
    return None


async def accept(path, headers):
    clean = path.split("?", 1)[0]
    if clean == PATH:
        if not authenticated(headers):
            return HTTPStatus.UNAUTHORIZED, [], b""
        return None
    if clean == EVENTS_PATH:
        if not authenticated_events(headers):
            return HTTPStatus.UNAUTHORIZED, [], b""
        return None
    return HTTPStatus.NOT_FOUND, [], b""


async def receive(ws, writer):
    async for data in ws:
        if not isinstance(data, bytes):
            await ws.close(1003)
            return
        writer.write(data)
        await writer.drain()


async def send(ws, reader):
    while data := await reader.read(32_768):
        await ws.send(data)


async def monitor(ws, identity):
    last_mtime_ns = -1
    last_full_check = time.monotonic()
    while True:
        await asyncio.sleep(0.5)
        now = time.monotonic()
        try:
            mtime_ns = STATE.stat().st_mtime_ns
        except OSError:
            mtime_ns = -1
        if mtime_ns != last_mtime_ns or now - last_full_check >= 5.0:
            last_mtime_ns = mtime_ns
            last_full_check = now
            if authenticated(ws.request_headers) != identity:
                await ws.close(1008)
                return


async def push_events(ws):
    principal = authenticated_events(ws.request_headers)
    if not principal or EVENT_SUBSCRIBERS[principal] >= 4 or sum(EVENT_SUBSCRIBERS.values()) >= 128:
        await ws.close(1008)
        return
    EVENT_SUBSCRIBERS[principal] += 1
    role, identity, account = principal
    last_seq = 0
    last_mtime_ns = -1
    last_auth_check = time.monotonic()
    try:
        ev_path = events_file()
        if ev_path.is_file():
            try:
                existing = json.loads(ev_path.read_text(encoding="utf-8"))
                last_seq = max((int(e.get("seq", 0)) for e in existing if isinstance(e, dict)), default=0)
                last_mtime_ns = ev_path.stat().st_mtime_ns
            except (OSError, ValueError):
                pass
        await ws.send(json.dumps({"type": "connected", "role": role, "serverTime": int(time.time())}))
        while True:
            await asyncio.sleep(0.3)
            now = time.monotonic()
            if now - last_auth_check >= 5.0:
                last_auth_check = now
                if authenticated_events(ws.request_headers) != principal:
                    await ws.close(1008)
                    return
            try:
                mtime_ns = ev_path.stat().st_mtime_ns
            except OSError:
                continue
            if mtime_ns == last_mtime_ns:
                continue
            last_mtime_ns = mtime_ns
            try:
                records = json.loads(ev_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for item in records:
                if not isinstance(item, dict):
                    continue
                seq = int(item.get("seq", 0))
                if seq <= last_seq:
                    continue
                last_seq = seq
                if item.get("account") != account:
                    continue
                if role == "device" and item.get("type") == "session_revoked" and item.get("deviceId") not in (None, identity):
                    continue
                await ws.send(json.dumps(item, ensure_ascii=False))
    except (OSError, TimeoutError, ConnectionClosed):
        pass
    finally:
        EVENT_SUBSCRIBERS[principal] -= 1
        if not EVENT_SUBSCRIBERS[principal]:
            del EVENT_SUBSCRIBERS[principal]
        try:
            await ws.close()
        except Exception:
            pass


async def tunnel(ws, path):
    if path.split("?", 1)[0] == EVENTS_PATH:
        await push_events(ws)
        return
    identity = authenticated(ws.request_headers)
    if not identity or ACTIVE[identity] >= 2 or sum(ACTIVE.values()) >= 64:
        await ws.close(1008)
        return
    ACTIVE[identity] += 1
    writer = None
    jobs = []
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(SSH_HOST, SSH_PORT), 5)
        jobs = [asyncio.create_task(fn) for fn in (receive(ws, writer), send(ws, reader), monitor(ws, identity))]
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    except (OSError, TimeoutError, ConnectionClosed):
        pass
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        try:
            await ws.close()
        finally:
            if writer is not None:
                writer.close()
            ACTIVE[identity] -= 1
            if not ACTIVE[identity]:
                del ACTIVE[identity]


class RelayProtocol(WebSocketServerProtocol):
    async def handshake(self, *args, **kwargs):
        return await asyncio.wait_for(super().handshake(*args, **kwargs), 5)


async def main():
    async with serve(tunnel, "127.0.0.1", PORT, process_request=accept, create_protocol=RelayProtocol,
                     compression=None, max_size=65_536, max_queue=8, close_timeout=2):
        await asyncio.Future()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: relay-wss.py STATE_JSON")
    STATE = Path(sys.argv[1])
    asyncio.run(main())
