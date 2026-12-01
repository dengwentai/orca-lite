from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
from typing import Any, BinaryIO, Optional, Set, Tuple
from urllib.parse import urlsplit

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
_DEFAULT_IO_TIMEOUT = 5.0
_CLOSE_LOCK_TIMEOUT = 0.5

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


class WebSocketError(Exception):
    pass


def verify_origin(origin: Optional[str], host: Optional[str]) -> bool:
    if origin is None:
        return True
    cleaned_origin = origin.strip()
    cleaned_host = (host or "").strip()
    if not cleaned_origin or not cleaned_host:
        return False
    parsed = urlsplit(cleaned_origin)
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return parsed.netloc.lower() == cleaned_host.lower()


def compute_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key.strip() + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def accept_websocket(
    sock: socket.socket,
    rfile: BinaryIO,
    upgrade_header: str,
    key_header: str,
    origin: Optional[str] = None,
    host: Optional[str] = None,
) -> WebSocketConnection:
    if origin is not None and not verify_origin(origin, host):
        raise WebSocketError("Cross-origin WebSocket rejected")
    if upgrade_header.strip().lower() != "websocket" or not key_header.strip():
        raise WebSocketError("Invalid WebSocket upgrade headers")
    accept_key = compute_accept_key(key_header)
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept_key}\r\n"
        "\r\n"
    ).encode("ascii")
    sock.settimeout(_DEFAULT_IO_TIMEOUT)
    sock.sendall(response)
    return WebSocketConnection(sock, rfile, io_timeout=_DEFAULT_IO_TIMEOUT)


def _unmask(payload: bytes, mask_key: bytes) -> bytes:
    out = bytearray(payload)
    for idx in range(len(out)):
        out[idx] ^= mask_key[idx & 3]
    return bytes(out)


class WebSocketConnection:
    def __init__(
        self,
        sock: socket.socket,
        rfile: Optional[BinaryIO] = None,
        io_timeout: float = _DEFAULT_IO_TIMEOUT,
    ) -> None:
        self._sock = sock
        self._recv_buf = bytearray()
        if rfile is not None:
            try:
                sock.setblocking(False)
                read1 = getattr(rfile, "read1", None)
                chunk = read1(65536) if callable(read1) else rfile.read(65536)
                if chunk:
                    self._recv_buf.extend(chunk)
            except (AttributeError, OSError, BlockingIOError):
                pass
        try:
            self._sock.settimeout(io_timeout)
        except OSError:
            pass
        self._send_lock = threading.Lock()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def _read_exact(self, length: int) -> bytes:
        if length == 0:
            return b""
        while len(self._recv_buf) < length:
            if self._closed:
                raise EOFError("WebSocket connection closed")
            try:
                chunk = self._sock.recv(max(4096, length - len(self._recv_buf)))
            except socket.timeout:
                continue
            if not chunk:
                raise EOFError("WebSocket connection closed")
            self._recv_buf.extend(chunk)
        out = bytes(self._recv_buf[:length])
        del self._recv_buf[:length]
        return out

    def _read_frame(self) -> Tuple[bool, int, bytes]:
        header = self._read_exact(2)
        first, second = header[0], header[1]
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F

        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]

        if length > _MAX_PAYLOAD_BYTES:
            raise WebSocketError("WebSocket frame exceeds maximum allowed size")

        mask_key = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = _unmask(payload, mask_key)
        return fin, opcode, payload

    def recv_message(self) -> Optional[str]:
        fragments = bytearray()
        active_opcode: Optional[int] = None
        while not self._closed:
            try:
                fin, opcode, payload = self._read_frame()
            except (EOFError, OSError, WebSocketError):
                self._closed = True
                return None

            if opcode == OP_CLOSE:
                self.close(1000)
                return None
            if opcode == OP_PING:
                self._send_frame(OP_PONG, payload[:125])
                continue
            if opcode == OP_PONG:
                continue

            if opcode in (OP_TEXT, OP_BINARY):
                if active_opcode is not None:
                    self.close(1002)
                    return None
                active_opcode = opcode
                fragments = bytearray(payload)
            elif opcode == OP_CONTINUATION:
                if active_opcode is None:
                    self.close(1002)
                    return None
                if len(fragments) + len(payload) > _MAX_PAYLOAD_BYTES:
                    self.close(1009)
                    return None
                fragments.extend(payload)
            else:
                self.close(1002)
                return None

            if fin:
                data = bytes(fragments)
                fragments = bytearray()
                active_opcode = None
                return data.decode("utf-8", errors="replace")
        return None

    def _send_frame(self, opcode: int, payload: bytes) -> bool:
        with self._send_lock:
            if self._closed:
                return False
            first = 0x80 | (opcode & 0x0F)
            length = len(payload)
            if length < 126:
                header = struct.pack("!BB", first, length)
            elif length <= 0xFFFF:
                header = struct.pack("!BBH", first, 126, length)
            else:
                header = struct.pack("!BBQ", first, 127, length)
            try:
                self._sock.sendall(header + payload)
                return True
            except OSError:
                self._closed = True
                return False

    def send_text(self, text: str) -> bool:
        return self._send_frame(OP_TEXT, text.encode("utf-8"))

    def send_json(self, obj: Any) -> bool:
        return self.send_text(json.dumps(obj, separators=(",", ":")))

    def close(self, code: int = 1000) -> None:
        was_closed = self._closed
        self._closed = True
        if not was_closed:
            acquired = self._send_lock.acquire(timeout=_CLOSE_LOCK_TIMEOUT)
            try:
                if acquired:
                    payload = struct.pack("!H", code)
                    header = struct.pack("!BB", 0x80 | OP_CLOSE, len(payload))
                    try:
                        self._sock.settimeout(_CLOSE_LOCK_TIMEOUT)
                        self._sock.sendall(header + payload)
                    except OSError:
                        pass
            finally:
                if acquired:
                    self._send_lock.release()
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


class EventHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: Set[WebSocketConnection] = set()

    def subscribe(self, ws: WebSocketConnection) -> None:
        with self._lock:
            self._clients.add(ws)

    def unsubscribe(self, ws: WebSocketConnection) -> None:
        with self._lock:
            self._clients.discard(ws)

    def broadcast(self, payload: Any) -> None:
        with self._lock:
            clients = list(self._clients)
        dead: Set[WebSocketConnection] = set()
        for client in clients:
            if not client.send_json(payload):
                dead.add(client)
        if dead:
            with self._lock:
                self._clients.difference_update(dead)

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            client.close(1001)
