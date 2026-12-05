"""A fake Tuya Wi-Fi device that speaks the LAN protocol 3.2 to 3.5.

`FakeTuyaDevice(device_id, key, version)` listens on 127.0.0.1 on a free
port. Pass `port` to `TinyTuyaClient`. The fake answers DP queries,
applies controls, answers heartbeats and `UPDATEDPS`, and sends `STATUS`
on `push(dps)`. `drop()` closes all connections. While `online` is False,
the fake closes each new connection at once. A client with the wrong key
cannot complete a request, because the fake closes the connection on a
bad frame.

Modes that copy the behavior of real devices:

- `hidden` DPs are absent from a DP query. `UPDATEDPS` and `push` report them.
- `device22=True` (always on for 3.2) rejects `DP_QUERY` with "data unvalid"
  and answers a `CONTROL_NEW` with only null values as a query for those DPs.
- `strict_query=True` (3.5) rejects the empty `{}` query, as some IR and
  RF hubs do: https://github.com/jasonacox/tinytuya/issues/730
- `max_sessions=1` accepts a second connection and closes it at once.
- `silent=True`, or `freeze()`, reads frames and sends nothing back, as a
  half-open socket does.
"""

import hashlib
import hmac
import json
import os
import socket
import struct
import threading
import time
from types import TracebackType
from typing import Any, Self

from tinytuya.core import header as H
from tinytuya.core.crypto_helper import AESCipher
from tinytuya.core.message_helper import TuyaMessage, pack_message, parse_header, unpack_message

SESS_KEY_NEG_START = 0x03
SESS_KEY_NEG_RESP = 0x04
SESS_KEY_NEG_FINISH = 0x05
CONTROL = 0x07
STATUS = 0x08
HEART_BEAT = 0x09
DP_QUERY = 0x0A
CONTROL_NEW = 0x0D
DP_QUERY_NEW = 0x10
UPDATEDPS = 0x12

_DATA_UNVALID = b"json obj data unvalid"

_RETCODE = struct.pack(">I", 0)
_POLL = 0.05


class BadFrame(Exception):
    """The client sent a frame that the device cannot authenticate or decode."""


class FakeTuyaDevice:
    def __init__(
        self,
        device_id: str,
        key: str,
        version: str,
        dps: dict[str, Any] | None = None,
        *,
        hidden: dict[str, Any] | None = None,
        device22: bool = False,
        strict_query: bool = False,
        max_sessions: int | None = None,
        silent: bool = False,
    ) -> None:
        if version not in ("3.2", "3.3", "3.4", "3.5"):
            raise ValueError("the fake supports 3.2, 3.3, 3.4, and 3.5")
        self.device_id = device_id
        self.version = version
        self.dps: dict[str, Any] = dict(dps or {"1": False})
        self.hidden: dict[str, Any] = dict(hidden or {})
        self.device22 = device22 or version == "3.2"
        self.strict_query = strict_query
        self.max_sessions = max_sessions
        self.silent = silent
        self.controls: list[dict[str, Any]] = []
        self.queries: list[dict[str, Any]] = []
        self.update_requests: list[list[int]] = []
        self.connections = 0
        self.rejected = 0
        self.bad_frames = 0
        self.online = True
        self._key = key.encode("latin1")
        self._lock = threading.Lock()
        self._sessions: list[_Session] = []
        self._stop = threading.Event()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(_POLL)
        self.port: int = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._accept, name="fake-tuya", daemon=True)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(5)
        self._listener.close()
        self.drop()

    def drop(self) -> None:
        """Close all open connections."""
        with self._lock:
            sessions, self._sessions = self._sessions, []
        for session in sessions:
            session.close()

    def freeze(self) -> None:
        """Keep each connection open and stop all replies, as a half-open socket does."""
        self.silent = True

    def push(self, dps: dict[str, Any]) -> None:
        """Change DPs on the device side and send STATUS to each client."""
        with self._lock:
            for dp, value in dps.items():
                (self.hidden if dp in self.hidden else self.dps)[dp] = value
            sessions = list(self._sessions)
        for session in sessions:
            session.send_status(dps)

    def wait_for(self, predicate: Any, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if not self.online:
                conn.close()
                continue
            with self._lock:
                full = self.max_sessions is not None and len(self._sessions) >= self.max_sessions
                if full:
                    self.rejected += 1
            if full:
                conn.close()
                continue
            session = _Session(self, conn)
            with self._lock:
                self.connections += 1
                self._sessions.append(session)
            threading.Thread(target=session.run, name="fake-tuya-conn", daemon=True).start()

    def _apply(self, dps: dict[str, Any]) -> None:
        with self._lock:
            self.controls.append(dict(dps))
            self.dps.update(dps)

    def _snapshot(self, requested: Any = None) -> dict[str, Any]:
        with self._lock:
            if requested is None:
                return dict(self.dps)
            known = self.dps | self.hidden
            return {dp: known[dp] for dp in requested if dp in known}

    def _remove(self, session: "_Session") -> None:
        with self._lock:
            if session in self._sessions:
                self._sessions.remove(session)


class _Session:
    """One client connection."""

    def __init__(self, device: FakeTuyaDevice, conn: socket.socket) -> None:
        self._device = device
        self._conn = conn
        self._conn.settimeout(_POLL)
        self._send_lock = threading.Lock()
        self._version = device.version
        self._version_bytes = device.version.encode()
        self._real_key = device._key
        self._key = device._key
        self._local_nonce = b""
        self._remote_nonce = b""
        self._ready = device.version in ("3.2", "3.3")
        self._seqno = 0x1000
        self._closed = False

    def close(self) -> None:
        self._closed = True
        try:
            self._conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._conn.close()

    def run(self) -> None:
        buffer = b""
        try:
            while not self._closed and not self._device._stop.is_set():
                try:
                    chunk = self._conn.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    return
                buffer += chunk
                buffer = self._handle_frames(buffer)
        except (BadFrame, OSError):
            with self._device._lock:
                self._device.bad_frames += 1
        finally:
            self._device._remove(self)
            self.close()

    def send_status(self, dps: dict[str, Any]) -> None:
        if not self._ready or self._device.silent:
            return
        if self._version in ("3.2", "3.3"):
            body: dict[str, Any] = {"devId": self._device.device_id, "dps": dps, "t": _now()}
        else:
            body = {"protocol": 4, "t": _now(), "data": {"dps": dps}}
        payload = self._version_bytes + H.PROTOCOL_3x_HEADER + _json(body)
        self._seqno += 1
        try:
            self._send(self._seqno, STATUS, payload, versioned=True)
        except OSError:
            self.close()

    def _handle_frames(self, buffer: bytes) -> bytes:
        while len(buffer) >= struct.calcsize(H.MESSAGE_HEADER_FMT_55AA):
            try:
                header = parse_header(buffer)
            except Exception as exc:
                raise BadFrame from exc
            if len(buffer) < header.total_length:
                return buffer
            frame, buffer = buffer[: header.total_length], buffer[header.total_length :]
            self._handle(frame, header)
        return buffer

    def _handle(self, frame: bytes, header: Any) -> None:
        hmac_key = self._key if self._version in ("3.4", "3.5") else None
        try:
            msg = unpack_message(frame, hmac_key=hmac_key, header=header, no_retcode=True)
        except Exception as exc:
            raise BadFrame from exc
        if not msg.crc_good:
            raise BadFrame("bad checksum, HMAC, or tag")
        payload = self._decrypt(msg.payload)
        if payload.startswith(self._version_bytes):
            payload = payload[len(self._version_bytes) + len(H.PROTOCOL_3x_HEADER) :]

        if self._device.silent:
            return
        if msg.cmd == SESS_KEY_NEG_START:
            self._negotiate_start(msg.seqno, payload)
        elif msg.cmd == SESS_KEY_NEG_FINISH:
            self._negotiate_finish(payload)
        elif not self._ready:
            raise BadFrame("no session key")
        elif msg.cmd in (DP_QUERY, DP_QUERY_NEW):
            request = _parse(payload)
            with self._device._lock:
                self._device.queries.append(request)
            rejected = self._device.device22 or (self._device.strict_query and not request)
            if rejected:
                self._send(msg.seqno, msg.cmd, _DATA_UNVALID)
                return
            body = {"devId": self._device.device_id, "dps": self._device._snapshot()}
            self._send(msg.seqno, msg.cmd, _json(body))
        elif msg.cmd in (CONTROL, CONTROL_NEW):
            request = _parse(payload)
            dps = request.get("dps") or request.get("data", {}).get("dps")
            if not isinstance(dps, dict):
                raise BadFrame("control without dps")
            if self._device.device22 and all(v is None for v in dps.values()):
                with self._device._lock:
                    self._device.queries.append(request)
                body = {"devId": self._device.device_id, "dps": self._device._snapshot(dps)}
                header = self._version_bytes + H.PROTOCOL_3x_HEADER
                self._send(msg.seqno, msg.cmd, header + _json(body), versioned=True)
                return
            self._device._apply(dps)
            self._send(msg.seqno, msg.cmd, b"")
            self.send_status(dps)
        elif msg.cmd == HEART_BEAT:
            self._send(msg.seqno, HEART_BEAT, b"")
        elif msg.cmd == UPDATEDPS:
            ids = _parse(payload).get("dpId")
            if not isinstance(ids, list):
                raise BadFrame("updatedps without dpId")
            with self._device._lock:
                self._device.update_requests.append(list(ids))
            self._send(msg.seqno, UPDATEDPS, b"")
            dps = self._device._snapshot(str(dp) for dp in ids)
            if dps:
                self.send_status(dps)
        else:
            raise BadFrame(f"unexpected command {msg.cmd}")

    def _negotiate_start(self, seqno: int, local_nonce: bytes) -> None:
        if self._version in ("3.2", "3.3") or len(local_nonce) != 16:
            raise BadFrame("unexpected session key negotiation")
        self._local_nonce = local_nonce
        self._remote_nonce = os.urandom(16)
        proof = hmac.new(self._real_key, local_nonce, hashlib.sha256).digest()
        self._send(seqno, SESS_KEY_NEG_RESP, self._remote_nonce + proof)

    def _negotiate_finish(self, proof: bytes) -> None:
        expected = hmac.new(self._real_key, self._remote_nonce, hashlib.sha256).digest()
        if not self._remote_nonce or not hmac.compare_digest(proof, expected):
            raise BadFrame("bad session key proof")
        xor = bytes(a ^ b for a, b in zip(self._local_nonce, self._remote_nonce, strict=True))
        cipher = AESCipher(self._real_key)
        if self._version == "3.4":
            self._key = cipher.encrypt(xor, False, pad=False)
        else:
            self._key = cipher.encrypt(xor, use_base64=False, pad=False, iv=self._local_nonce[:12])[
                12:28
            ]
        self._ready = True

    def _decrypt(self, payload: bytes) -> bytes:
        if self._version == "3.5":
            return payload
        if self._version in ("3.2", "3.3") and payload.startswith(self._version_bytes):
            payload = payload[len(self._version_bytes) + len(H.PROTOCOL_3x_HEADER) :]
        if not payload:
            return payload
        try:
            plain: bytes = AESCipher(self._key).decrypt(
                payload, False, decode_text=False, verify_padding=True
            )
        except Exception as exc:
            raise BadFrame("cannot decrypt") from exc
        return plain

    def _send(self, seqno: int, cmd: int, payload: bytes, *, versioned: bool = False) -> None:
        if self._version == "3.5":
            msg = TuyaMessage(seqno, cmd, 0, payload, 0, True, H.PREFIX_6699_VALUE, True)
            data = pack_message(msg, hmac_key=self._key)
        else:
            # An empty payload stays empty; the client reads it as an ack.
            if payload:
                cipher = AESCipher(self._key)
                if versioned and self._version in ("3.2", "3.3"):
                    size = len(H.PROTOCOL_33_HEADER)
                    payload = payload[:size] + cipher.encrypt(payload[size:], use_base64=False)
                else:
                    payload = cipher.encrypt(payload, use_base64=False)
            hmac_key = self._key if self._version == "3.4" else None
            msg = TuyaMessage(seqno, cmd, 0, _RETCODE + payload, 0, True, H.PREFIX_55AA_VALUE, None)
            data = pack_message(msg, hmac_key=hmac_key)
        with self._send_lock:
            self._conn.sendall(data)


def _json(value: dict[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _parse(payload: bytes) -> dict[str, Any]:
    try:
        value = json.loads(payload)
    except ValueError as exc:
        raise BadFrame("payload is not JSON") from exc
    if not isinstance(value, dict):
        raise BadFrame("payload is not a JSON object")
    return value


def _now() -> int:
    return int(time.time())
