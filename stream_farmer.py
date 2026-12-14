#!/usr/bin/env python3
"""
Discord Stream Farmer (Lightweight Silence Mode)

Ultra-low resource headless Gateway + Voice + Go Live streamer that accumulates
streaming hours for the Discord Streaming Badge using only Opus silence frames
(no FFmpeg, no video decoding/encoding, 0% GPU).

Features:
- Pure Opus silence frames (OPUS_SILENCE) for minimal CPU and 0% GPU usage
- Automatic 10-hour session rollover (streams 9h 50m, takes a 10m 15s break,
  then resumes) so Discord counts every hour on long/24-7 runs
- Optional automated alt viewer (Opcode 20 STREAM_WATCH)
- Low-priority background process scheduling
- Session persistence via session.json (token + cf_clearance)
"""
from __future__ import annotations

import base64
import getpass
import json
import os
import re
import select
import shutil
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False

try:
    import dave
    HAS_DAVE = True
except ImportError:
    HAS_DAVE = False

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "session.json"

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ME_URL = "https://discord.com/api/v9/users/@me?with_analytics_token=true"
USERS_URL = "https://discord.com/api/v9/users"
PROPERTIES_URL = "https://cordapi.dolfi.es/api/v2/properties/windows"
GATEWAY_URL = "gateway.discord.gg"

CLIENT_VERSION = "1.0.9253"
CLIENT_BUILD_NUMBER = 594031
NATIVE_BUILD_NUMBER = 88414
OS_VERSION = "10.0.26200"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) discord/1.0.9253 Chrome/148.0.7778.280 "
    "Electron/42.7.1 Safari/537.36"
)

AUTH_MAX_AGE = 12 * 3600

# Discord discards/caps single continuous Go Live sessions past ~10 hours.
# Roll over at 9h 50m with a 10m 15s break so every cycle is counted.
MAX_CONTINUOUS_STREAM_SECONDS = 9 * 3600 + 50 * 60
BREAK_DURATION_SECONDS = 10 * 60 + 15

MAX_WS_FRAME_SIZE = 16 * 1024 * 1024  # 16 MiB cap

STREAM_TIERS = [
    (1, "Newcomer", 1),
    (2, "Fledgling", 5),
    (3, "Breakout", 20),
    (4, "Standout", 75),
    (5, "Trendsetter", 150),
    (6, "Headliner", 300),
    (7, "Star", 500),
    (8, "Sensation", 1000),
    (9, "Visionary", 2000),
    (10, "Phenomenon", 5000),
]

OPUS_SILENCE = b"\xf8\xff\xfe"


def _set_low_priority() -> None:
    """Lower process priority so background farming does not impact gaming."""
    if sys.platform == "win32":
        try:
            import ctypes
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetCurrentProcess()
            kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        except Exception:
            pass
    else:
        try:
            os.nice(10)
        except Exception:
            pass


def _user_id_from_token(token: str) -> str:
    try:
        first = token.split(".", 1)[0]
        pad = "=" * (-len(first) % 4)
        return base64.b64decode(first + pad).decode("utf-8")
    except Exception:
        return ""


class Console:
    RED = "\x1b[91m"
    GREEN = "\x1b[92m"
    YELLOW = "\x1b[93m"
    CYAN = "\x1b[96m"
    WHITE = "\x1b[97m"
    GREY = "\x1b[90m"
    RESET = "\x1b[0m"

    def __init__(self) -> None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
        if sys.platform == "win32":
            self._enable_ansi()

    @staticmethod
    def _enable_ansi() -> None:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)

    @staticmethod
    def get_terminal_size() -> int:
        try:
            columns, _ = shutil.get_terminal_size()
            return min(columns, 80)
        except Exception:
            return 72

    def _stamp(self) -> str:
        return f"{self.GREY}{time.strftime('%H:%M:%S')}{self.RESET}"

    def _line(self, tag: str, target: str, detail: str, color: str) -> None:
        print(f"  {self._stamp()} {color}{tag}{self.RESET} {self.WHITE}{target}{self.RESET}: {detail}")

    def ok(self, target: str, detail: str) -> None:
        self._line("[ok]", target, detail, self.GREEN)

    def live(self, target: str, detail: str) -> None:
        self._line("[live]", target, detail, self.CYAN)

    def warn(self, target: str, detail: str) -> None:
        self._line("[warn]", target, detail, self.YELLOW)

    def err(self, target: str, detail: str) -> None:
        self._line("[err]", target, detail, self.RED)

    def info(self, target_or_detail: str, detail: str = "") -> None:
        if detail:
            self._line("[info]", target_or_detail, detail, self.CYAN)
        else:
            print(f"  {self._stamp()} {target_or_detail}")

    def rule(self, char: str = "-") -> None:
        width = self.get_terminal_size()
        print(f"  {self.GREY}{char * max(20, width - 4)}{self.RESET}")

    def clear(self) -> None:
        print("\x1b[2J\x1b[3J\x1b[H", end="")

    def banner(self) -> None:
        self.clear()
        print()
        print(f"  {self.WHITE}Discord Stream Farmer{self.RESET} {self.GREY}(Silence Mode · Low-Resource){self.RESET}")
        self.rule()


@dataclass
class State:
    token: str = ""
    cookie: str = ""
    fingerprint: str = ""
    analytics_token: str = ""
    fetched_at: int = 0
    total_stream_hours_claimed: float = 0.0
    total_stream_sessions: int = 0
    last_guild_id: str = ""
    last_channel_id: str = ""
    viewer_token: str = ""

    @classmethod
    def load(cls) -> "State":
        if STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                known_keys = set(cls().__dict__.keys())
                filtered = {k: v for k, v in data.items() if k in known_keys}
                return cls(**filtered)
            except Exception:
                pass
        return cls()

    def save(self) -> None:
        existing = {}
        if STATE_FILE.exists():
            try:
                existing = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                pass
        existing.update(asdict(self))
        STATE_FILE.write_text(json.dumps(existing, indent=2), encoding="utf-8")

    @property
    def is_stale(self) -> bool:
        return not self.analytics_token or (time.time() - self.fetched_at) > AUTH_MAX_AGE

    @property
    def has_cookie(self) -> bool:
        return bool(self.cookie.strip())

    @property
    def has_token(self) -> bool:
        return bool(self.token.strip())

    @property
    def has_viewer_token(self) -> bool:
        return bool(self.viewer_token.strip())


def _local_props() -> dict:
    return {
        "os": "Windows",
        "browser": "Discord Client",
        "release_channel": "stable",
        "client_version": CLIENT_VERSION,
        "os_version": OS_VERSION,
        "os_arch": "x64",
        "app_arch": "x64",
        "system_locale": "en-US",
        "has_client_mods": False,
        "browser_user_agent": USER_AGENT,
        "browser_version": "42.7.1",
        "os_sdk_version": "26200",
        "client_build_number": CLIENT_BUILD_NUMBER,
        "native_build_number": NATIVE_BUILD_NUMBER,
        "client_event_source": None,
        "client_app_state": "focused",
    }


def build_super_props(launch_signature: str, heartbeat_session: str) -> tuple[str, dict]:
    try:
        req = urllib.request.Request(
            PROPERTIES_URL,
            method="POST",
            data=b"{}",
            headers={"content-type": "application/json", "user-agent": USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            props = json.loads(resp.read().decode("utf-8"))["properties"]
    except Exception:
        props = _local_props()
    props["client_launch_id"] = str(uuid.uuid4())
    props["launch_signature"] = launch_signature
    props["client_heartbeat_session_id"] = heartbeat_session
    raw = json.dumps(props, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii"), props


def _read_analytics_token(auth_token: str, super_props: str) -> str:
    req = urllib.request.Request(
        ME_URL,
        headers={
            "authorization": auth_token,
            "user-agent": USER_AGENT,
            "x-super-properties": super_props,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"token rejected (HTTP {exc.code})") from exc
    token = data.get("analytics_token")
    if not token:
        raise RuntimeError("no analytics_token returned by discord")
    return token


def ensure_token(state: State, super_props: str) -> None:
    if not state.is_stale:
        return
    state.analytics_token = _read_analytics_token(state.token, super_props)
    state.fetched_at = int(time.time())
    state.save()


@dataclass(frozen=True)
class Session:
    heartbeat_session: str
    launch_signature: str
    super_props: str
    props_dict: dict

    @classmethod
    def new(cls) -> "Session":
        hb = str(uuid.uuid4())
        sig = str(uuid.uuid4())
        b64_props, raw_props = build_super_props(sig, hb)
        return cls(hb, sig, b64_props, raw_props)


class MiniWebSocket:
    """Pure stdlib WebSocket client (RFC 6455) for Discord gateway communication."""

    def __init__(self, host: str, port: int = 443, path: str = "/") -> None:
        host_clean = host.replace("wss://", "").replace("https://", "").rstrip("/")
        if ":" in host_clean:
            h, p = host_clean.split(":", 1)
            self.host = h
            try:
                self.port = int(p)
            except ValueError:
                self.port = port
        else:
            self.host = host_clean
            self.port = port

        self.path = path
        self.sock: ssl.SSLSocket | None = None
        self.closed = True
        self._lock = threading.RLock()
        self._recv_buf = bytearray()

    def connect(self) -> None:
        raw_sock = socket.create_connection((self.host, self.port), timeout=15)
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")

        host_hdr = self.host if self.port == 443 else f"{self.host}:{self.port}"
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {sec_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: {USER_AGENT}\r\n\r\n"
        )
        self.sock.sendall(req.encode("utf-8"))

        header_data = b""
        while b"\r\n\r\n" not in header_data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("failed handshake")
            header_data += chunk

        header_end = header_data.index(b"\r\n\r\n") + 4
        self._recv_buf = bytearray(header_data[header_end:])

        first_line = header_data[:header_end].split(b"\r\n")[0].decode("utf-8", "ignore")
        if "101" not in first_line:
            raise ConnectionError(f"handshake rejected: {first_line}")
        self.closed = False

    def send(self, data: str) -> None:
        self._send_frame(0x81, data.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send_frame(0x82, data)

    def _send_frame(self, first_byte: int, payload: bytes) -> None:
        with self._lock:
            if self.closed or not self.sock:
                raise ConnectionError("socket closed")
            try:
                length = len(payload)
                mask_key = os.urandom(4)
                header = bytearray([first_byte])
                if length <= 125:
                    header.append(0x80 | length)
                elif length <= 65535:
                    header.append(0x80 | 126)
                    header.extend(length.to_bytes(2, "big"))
                else:
                    header.append(0x80 | 127)
                    header.extend(length.to_bytes(8, "big"))
                header.extend(mask_key)
                masked = bytearray(payload[i] ^ mask_key[i % 4] for i in range(length))
                self.sock.sendall(header + masked)
            except Exception as e:
                self.close()
                raise ConnectionError(f"socket write error: {e}") from e

    def _recv_exact(self, n: int) -> bytes:
        if n == 0:
            return b""
        buf = bytearray()
        if self._recv_buf:
            take = min(n, len(self._recv_buf))
            buf.extend(self._recv_buf[:take])
            del self._recv_buf[:take]
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("socket closed during read")
            buf.extend(chunk)
        return bytes(buf)

    def recv(self, timeout: float = 5.0) -> dict | None:
        if self.closed or not self.sock:
            return None
        try:
            # Check buffered bytes and OpenSSL pending buffer before select()
            if not self._recv_buf and self.sock.pending() == 0:
                r, _, _ = select.select([self.sock], [], [], timeout)
                if not r:
                    return None
            head = self._recv_exact(2)
        except Exception:
            self.close()
            return None

        opcode = head[0] & 0x0F
        if opcode == 0x8:
            code = 0
            reason = ""
            try:
                c_len = head[1] & 0x7F
                if c_len >= 2:
                    p = self._recv_exact(c_len)
                    code = struct.unpack(">H", p[:2])[0]
                    reason = p[2:].decode("utf-8", "ignore")
            except Exception:
                pass
            self.close()
            return {"op": "close", "code": code, "reason": reason}
        if opcode == 0x9:
            try:
                with self._lock:
                    if self.sock and not self.closed:
                        pong = bytearray([0x8A, 0x80])
                        pong.extend(os.urandom(4))
                        self.sock.sendall(pong)
            except Exception:
                self.close()
            return {"op": "ping"}

        length = head[1] & 0x7F
        try:
            if length == 126:
                length = int.from_bytes(self._recv_exact(2), "big")
            elif length == 127:
                length = int.from_bytes(self._recv_exact(8), "big")

            if length > MAX_WS_FRAME_SIZE:
                raise ValueError(f"frame too large: {length}")

            payload = self._recv_exact(length)
            if opcode == 0x2:
                return {"op": "binary", "data": payload}
            return json.loads(payload.decode("utf-8"))
        except Exception:
            self.close()
            return None

    def close(self) -> None:
        self.closed = True
        with self._lock:
            if self.sock:
                try:
                    self.sock.close()
                except Exception:
                    pass
                self.sock = None
            self._recv_buf.clear()


class VoiceConnection:
    """Lightweight voice/stream RTC connection pumping only Opus silence frames."""

    def __init__(
        self,
        endpoint: str,
        server_id: str,
        user_id: str,
        session_id: str,
        token: str,
        console: Console,
        label: str = "voice",
        is_stream: bool = False,
        stream_key: str = "",
        channel_id: str = "",
    ) -> None:
        cleaned = endpoint.replace("wss://", "").replace("https://", "").rstrip("/")
        if ":" in cleaned:
            self.host, port_str = cleaned.split(":", 1)
            try:
                self.port = int(port_str)
            except ValueError:
                self.port = 443
        else:
            self.host = cleaned
            self.port = 443
        self.endpoint = f"{self.host}:{self.port}"
        self.server_id = server_id
        self.user_id = user_id
        self.session_id = session_id
        self.token = token
        self.console = console
        self.label = label
        self.is_stream = is_stream
        self.stream_key = stream_key
        self.channel_id = channel_id

        self.ws: MiniWebSocket | None = None
        self.udp_sock: socket.socket | None = None
        self.ssrc: int = 0
        self.video_ssrc: int = 0
        self.rtx_ssrc: int = 0
        self.voice_ip: str = ""
        self.voice_port: int = 0
        self.external_ip: str = ""
        self.external_port: int = 0
        self.secret_key: bytes = b""
        self._aesgcm: Any = None
        self.encryption_mode: str = ""
        self.heartbeat_interval: float = 13.75
        self.running: bool = False
        self.closed: bool = False
        self.nonce_counter: int = 0
        self._nonce_lock = threading.Lock()
        self._hb_thread: threading.Thread | None = None
        self._audio_thread: threading.Thread | None = None
        self.connected_users: set[str] = set()
        self.dave_session: Any = None
        self.dave_encryptor: Any = None
        self.dave_protocol_version: int = 0

    def _init_dave(self) -> None:
        if not HAS_DAVE:
            return
        try:
            ver = self.dave_protocol_version if self.dave_protocol_version > 0 else 1
            gid = (
                (int(self.server_id) - 1)
                if (self.is_stream and str(self.server_id).isdigit())
                else (
                    int(self.channel_id)
                    if (self.channel_id and str(self.channel_id).isdigit())
                    else (int(self.server_id) if str(self.server_id).isdigit() else 0)
                )
            )
            self.dave_session = dave.Session()
            self.dave_session.init(ver, gid, str(self.user_id))
            self.dave_encryptor = dave.Encryptor()
            self.dave_encryptor.set_passthrough_mode(True)
            if self.ssrc:
                self.dave_encryptor.assign_ssrc_to_codec(self.ssrc, dave.Codec.opus)
            v_ssrc = self.video_ssrc or (self.ssrc + 1)
            self.dave_encryptor.assign_ssrc_to_codec(v_ssrc, dave.Codec.h264)
            pkg = self.dave_session.get_marshalled_key_package()
            if pkg and self.ws and not self.ws.closed:
                self.ws.send_binary(bytes([26]) + pkg)
        except Exception:
            pass

    def _update_dave_ratchet(self) -> None:
        if not HAS_DAVE or not self.dave_session:
            return
        try:
            if self.dave_protocol_version == 0:
                if self.dave_encryptor:
                    self.dave_encryptor.set_passthrough_mode(True)
                return
            if self.dave_session.has_established_group():
                ratchet = self.dave_session.get_key_ratchet(str(self.user_id))
                if ratchet and self.dave_encryptor:
                    self.dave_encryptor.set_key_ratchet(ratchet)
                    self.dave_encryptor.set_passthrough_mode(False)
        except Exception:
            pass

    def connect(self) -> bool:
        C = self.console
        try:
            self.ws = MiniWebSocket(self.host, port=self.port, path="/?v=7")
            self.ws.connect()
        except Exception as exc:
            C.err(self.label, f"ws connect failed: {exc}")
            return False

        msg = self._recv_op(8, timeout=10)
        if not msg:
            C.err(self.label, "no Hello from voice server")
            return False
        self.heartbeat_interval = msg.get("d", {}).get("heartbeat_interval", 13750) / 1000.0

        identify_d: dict[str, Any] = {
            "server_id": self.server_id,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "token": self.token,
            "max_dave_protocol_version": 1,
        }
        if self.is_stream:
            if self.stream_key:
                identify_d["stream_key"] = self.stream_key
            identify_d["video"] = True
            identify_d["streams"] = [
                {"type": "screen", "rid": "100", "quality": 100}
            ]
        self.ws.send(json.dumps({"op": 0, "d": identify_d}))

        msg = self._recv_op(2, timeout=10)
        if not msg:
            C.err(self.label, "no Ready from voice server")
            return False

        d = msg.get("d", {})
        self.ssrc = d.get("ssrc", 0)
        streams = d.get("streams", [])
        if streams and isinstance(streams, list):
            st = streams[0]
            self.video_ssrc = st.get("ssrc", self.ssrc + 1)
            self.rtx_ssrc = st.get("rtx_ssrc", self.video_ssrc + 1)
        else:
            self.video_ssrc = self.ssrc + 1
            self.rtx_ssrc = self.ssrc + 2
        self.voice_ip = d.get("ip", "")
        self.voice_port = d.get("port", 0)
        modes = d.get("modes", [])

        preferred = [
            "aead_aes256_gcm_rtpsize",
            "aead_xchacha20_poly1305_rtpsize",
            "xsalsa20_poly1305_lite",
            "xsalsa20_poly1305",
        ]
        for mode in preferred:
            if mode in modes:
                self.encryption_mode = mode
                break
        if not self.encryption_mode and modes:
            self.encryption_mode = modes[0]

        if not self._udp_discovery():
            C.err(self.label, "UDP discovery failed")
            self.close()
            return False

        codecs = [
            {
                "name": "opus",
                "type": "audio",
                "priority": 1000,
                "payload_type": 120,
            },
        ]
        if self.is_stream:
            codecs.append({
                "name": "H264",
                "type": "video",
                "priority": 1000,
                "payload_type": 101,
                "rtx_payload_type": 102,
                "encode": True,
                "decode": True,
            })

        self.ws.send(json.dumps({
            "op": 1,
            "d": {
                "protocol": "udp",
                "data": {
                    "address": self.external_ip,
                    "port": self.external_port,
                    "mode": self.encryption_mode,
                },
                "codecs": codecs,
            },
        }))

        msg = self._recv_op(4, timeout=10)
        if not msg:
            C.err(self.label, "no Session Description (op 4) from voice server")
            self.close()
            return False

        d = msg.get("d", {})
        self.secret_key = bytes(d.get("secret_key", []))
        if not self.secret_key:
            C.err(self.label, "empty secret_key in op 4")
            self.close()
            return False

        if HAS_CRYPTO and len(self.secret_key) >= 32:
            self._aesgcm = AESGCM(self.secret_key[:32])
        self.encryption_mode = d.get("mode", self.encryption_mode)
        self.dave_protocol_version = d.get("dave_protocol_version", 0)
        C.ok(self.label, f"media route ready (mode={self.encryption_mode}, silence-only)")
        if HAS_DAVE:
            self._init_dave()

        self.running = True
        return True

    def _recv_op(self, target_op: int, timeout: float = 10) -> dict | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(0.1, deadline - time.time())
            msg = self.ws.recv(timeout=min(remaining, 2.0))
            if msg is None:
                if self.ws.closed:
                    return None
                continue
            if msg.get("op") == "close":
                self.console.err(self.label, f"voice server closed: {msg.get('code')} ({msg.get('reason')})")
                return None
            if msg.get("op") == target_op:
                return msg
            if msg.get("op") == 3:
                self._send_heartbeat()
        return None

    def _send_heartbeat(self) -> None:
        if self.ws and not self.ws.closed:
            try:
                nonce = int(time.time() * 1000)
                self.ws.send(json.dumps({"op": 3, "d": nonce}))
            except Exception:
                pass

    def _udp_discovery(self) -> bool:
        try:
            self.udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if sys.platform == "win32":
                try:
                    self.udp_sock.ioctl(0x9800000C, False)
                except Exception:
                    pass
            self.udp_sock.settimeout(5)
            packet = bytearray(74)
            struct.pack_into(">HHI", packet, 0, 0x0001, 70, self.ssrc)
            self.udp_sock.sendto(bytes(packet), (self.voice_ip, self.voice_port))
            data, _ = self.udp_sock.recvfrom(256)
            if len(data) < 74:
                return False
            ip_start = 8
            ip_end = data.index(0, ip_start)
            self.external_ip = data[ip_start:ip_end].decode("utf-8")
            self.external_port = struct.unpack_from(">H", data, 72)[0]
            return bool(self.external_ip)
        except Exception:
            if self.udp_sock:
                try:
                    self.udp_sock.close()
                except Exception:
                    pass
                self.udp_sock = None
            return False

    def start_heartbeat(self) -> None:
        def _loop():
            if str(self.user_id):
                self.connected_users.add(str(self.user_id))
            last_hb = time.time()
            while self.running and self.ws and not self.ws.closed:
                now = time.time()
                remaining = self.heartbeat_interval - (now - last_hb)
                if remaining <= 0:
                    self._send_heartbeat()
                    last_hb = now
                    remaining = self.heartbeat_interval
                try:
                    msg = self.ws.recv(timeout=max(0.5, remaining))
                    if not msg:
                        continue
                    op = msg.get("op")
                    if op == 3:
                        self._send_heartbeat()
                        last_hb = time.time()
                    elif op == 11:
                        d = msg.get("d") or {}
                        for uid in d.get("user_ids", []):
                            self.connected_users.add(str(uid))
                        if str(self.user_id):
                            self.connected_users.add(str(self.user_id))
                    elif op == 13:
                        d = msg.get("d") or {}
                        self.connected_users.discard(str(d.get("user_id", "")))
                    elif op == 21:
                        d = msg.get("d") or {}
                        t_id = d.get("transition_id")
                        self.dave_protocol_version = d.get("protocol_version", 1)
                        if not self.dave_session:
                            self._init_dave()
                        if t_id is not None:
                            if t_id == 0:
                                self._init_dave()
                                self._update_dave_ratchet()
                            else:
                                try:
                                    self.ws.send(json.dumps({"op": 23, "d": {"transition_id": t_id}}))
                                except Exception:
                                    pass
                    elif op == 22:
                        self._update_dave_ratchet()
                    elif op == 24:
                        d = msg.get("d") or {}
                        self.dave_protocol_version = d.get("protocol_version", 1)
                        self._init_dave()
                    elif op == "binary":
                        raw = msg.get("data", b"")
                        if raw:
                            if not self.dave_session:
                                self._init_dave()
                            b_op = (
                                raw[0]
                                if raw[0] in (25, 26, 27, 28, 29, 30)
                                else (raw[2] if len(raw) >= 3 and raw[2] in (25, 26, 27, 28, 29, 30) else None)
                            )
                            offset = 1 if (b_op is not None and raw[0] == b_op) else 3
                            if b_op == 25 and self.dave_session:
                                try:
                                    self.dave_session.set_external_sender(raw[offset:])
                                except Exception:
                                    pass
                            elif b_op == 27 and self.dave_session:
                                try:
                                    commit = self.dave_session.process_proposals(raw[offset:], self.connected_users)
                                    if commit and self.ws and not self.ws.closed:
                                        self.ws.send_binary(bytes([28]) + commit)
                                except Exception:
                                    pass
                            elif b_op == 29:
                                t_id = struct.unpack(">H", raw[offset:offset + 2])[0] if len(raw) >= offset + 2 else 0
                                if self.dave_session:
                                    try:
                                        self.dave_session.process_commit(raw[offset + 2:])
                                    except Exception:
                                        if t_id and self.ws and not self.ws.closed:
                                            try:
                                                self.ws.send(json.dumps({"op": 31, "d": {"transition_id": t_id}}))
                                            except Exception:
                                                pass
                                        self._init_dave()
                                if t_id and self.ws and not self.ws.closed:
                                    try:
                                        self.ws.send(json.dumps({"op": 23, "d": {"transition_id": t_id}}))
                                    except Exception:
                                        pass
                                self._update_dave_ratchet()
                            elif b_op == 30:
                                t_id = struct.unpack(">H", raw[offset:offset + 2])[0] if len(raw) >= offset + 2 else 0
                                if self.dave_session:
                                    try:
                                        self.dave_session.process_welcome(raw[offset + 2:], self.connected_users)
                                    except Exception:
                                        if t_id and self.ws and not self.ws.closed:
                                            try:
                                                self.ws.send(json.dumps({"op": 31, "d": {"transition_id": t_id}}))
                                            except Exception:
                                                pass
                                        self._init_dave()
                                if t_id and self.ws and not self.ws.closed:
                                    try:
                                        self.ws.send(json.dumps({"op": 23, "d": {"transition_id": t_id}}))
                                    except Exception:
                                        pass
                                self._update_dave_ratchet()
                    elif op == "close":
                        self.console.warn(self.label, f"voice server closed: {msg.get('code')} ({msg.get('reason')})")
                        self.running = False
                        self.closed = True
                        break
                except Exception:
                    pass

        self._hb_thread = threading.Thread(target=_loop, daemon=True)
        self._hb_thread.start()

    def send_speaking(self, speaking: bool = True, is_video: bool = True) -> None:
        if self.ws and not self.ws.closed:
            try:
                if self.is_stream:
                    mask = 2 if speaking else 0
                else:
                    mask = 5 if (speaking and is_video) else (1 if speaking else 0)
                self.ws.send(json.dumps({
                    "op": 5,
                    "d": {
                        "speaking": mask,
                        "delay": 0,
                        "ssrc": self.ssrc,
                    },
                }))
            except Exception:
                pass

    def start_silence_pump(self) -> None:
        if not self.udp_sock or not self.secret_key:
            return

        def _pump():
            seq = 0
            ts = 0
            while self.running:
                try:
                    if self._aesgcm and "aes256_gcm" in self.encryption_mode:
                        self._send_encrypted_silence_gcm(seq, ts)
                    else:
                        keepalive = struct.pack(">I", seq) + b"\xc9"
                        try:
                            self.udp_sock.sendto(keepalive, (self.voice_ip, self.voice_port))
                        except Exception:
                            pass
                    seq = (seq + 1) & 0xFFFF
                    ts = (ts + 960) & 0xFFFFFFFF
                    time.sleep(1.0)
                except Exception:
                    break

        self._audio_thread = threading.Thread(target=_pump, daemon=True)
        self._audio_thread.start()

    def _send_encrypted_silence_gcm(self, seq: int, ts: int) -> None:
        if not self.udp_sock or not self._aesgcm:
            return
        try:
            rtp_header = struct.pack(
                ">BBHII",
                0x80,
                0x78,
                seq & 0xFFFF,
                ts & 0xFFFFFFFF,
                self.ssrc,
            )
            with self._nonce_lock:
                self.nonce_counter += 1
                cnt = self.nonce_counter
            nonce = struct.pack(">I", cnt) + b"\x00" * 8
            encrypted = self._aesgcm.encrypt(nonce, OPUS_SILENCE, rtp_header)
            packet = rtp_header + encrypted + struct.pack(">I", cnt)
            self.udp_sock.sendto(packet, (self.voice_ip, self.voice_port))
        except Exception:
            pass

    def close(self) -> None:
        self.running = False
        self.closed = True
        if self.udp_sock:
            try:
                self.udp_sock.close()
            except Exception:
                pass
            self.udp_sock = None
        if self.ws:
            self.ws.close()


PERMISSION_ADMINISTRATOR = 1 << 3
PERMISSION_STREAM = 1 << 9
PERMISSION_VIEW_CHANNEL = 1 << 10
PERMISSION_CONNECT = 1 << 20


def _discord_api_get(url: str, token: str, super_props: str = "") -> tuple[int, dict]:
    headers = {
        "authorization": token,
        "user-agent": USER_AGENT,
    }
    if super_props:
        headers["x-super-properties"] = super_props
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            err_data = json.loads(exc.read().decode("utf-8"))
        except Exception:
            err_data = {"message": str(exc.reason)}
        return exc.code, err_data
    except Exception as exc:
        return 0, {"message": str(exc)}


def format_timer(seconds: float | int) -> str:
    total_secs = max(0, int(seconds))
    h = total_secs // 3600
    m = (total_secs % 3600) // 60
    s = total_secs % 60
    return f"{h:02d}h:{m:02d}m:{s:02d}s"


def extract_channel_id(raw_input: str) -> str:
    raw = (raw_input or "").strip()
    m = re.search(r"channels/(?:\d+|@me)/(\d{17,21})", raw)
    if m:
        return m.group(1)
    all_snowflakes = re.findall(r"\d{17,21}", raw)
    if all_snowflakes:
        return all_snowflakes[-1]
    return raw


def validate_stream_target(
    token: str,
    super_props: str,
    channel_id: str,
    console: Console,
    guild_id: str = "",
) -> tuple[bool, str, str]:
    C = console

    cid = extract_channel_id(channel_id)
    if not cid.isdigit():
        C.err("channel", f"invalid channel ID format: '{channel_id}'")
        return False, "", "invalid channel id format"

    status, user_data = _discord_api_get("https://discord.com/api/v9/users/@me", token, super_props)
    if status == 401:
        C.err("auth", "discord token is invalid or expired (HTTP 401). Update it via Option 4 or 5.")
        return False, "", "unauthorized"
    if status != 200:
        C.err("auth", f"could not reach discord API (HTTP {status}: {user_data.get('message', 'network error')})")
        return False, "", "api error"

    ch_status, ch_data = _discord_api_get(f"https://discord.com/api/v9/channels/{cid}", token, super_props)
    if ch_status in (403, 404):
        C.err("channel", f"channel not found or no access ({cid})")
        return False, "", "channel not found"
    elif ch_status != 200:
        C.err("channel", f"channel lookup failed (HTTP {ch_status}: {ch_data.get('message', 'unknown error')})")
        return False, "", "channel lookup error"

    ch_name = ch_data.get("name", "channel")
    resolved_guild_id = str(ch_data.get("guild_id", ""))
    ch_type = ch_data.get("type")

    if not resolved_guild_id:
        C.err("channel", f"channel '{ch_name}' is not in a server (DM channels not supported)")
        return False, "", "dm channel"

    if guild_id and str(guild_id) != resolved_guild_id:
        C.err("channel", f"channel '{ch_name}' belongs to server {resolved_guild_id}, not {guild_id}")
        return False, "", "channel guild mismatch"

    if ch_type not in (2, 13):
        C.err("channel", f"'{ch_name}' is not a voice or stage channel")
        return False, "", "not a voice channel"

    g_status, g_data = _discord_api_get(f"https://discord.com/api/v9/guilds/{resolved_guild_id}", token, super_props)
    if g_status in (403, 404):
        ug_status, ug_list = _discord_api_get("https://discord.com/api/v9/users/@me/guilds", token, super_props)
        guild_found = None
        if ug_status == 200 and isinstance(ug_list, list):
            guild_found = next((g for g in ug_list if str(g.get("id")) == resolved_guild_id), None)
        if not guild_found:
            C.err("server", f"server not found ({resolved_guild_id})")
            return False, "", "server not found"
        guild_name = guild_found.get("name", "Server")
    elif g_status != 200:
        guild_name = "Server"
    else:
        guild_name = g_data.get("name", "Server")

    C.ok("target", f"{guild_name} / #{ch_name} ({cid})")

    raw_perms = ch_data.get("permissions")
    if raw_perms is not None:
        try:
            perms = int(raw_perms)
            is_admin = bool(perms & PERMISSION_ADMINISTRATOR)
            if not (is_admin or bool(perms & PERMISSION_VIEW_CHANNEL)):
                C.err("perms", f"missing VIEW_CHANNEL on #{ch_name}")
                return False, "", "cannot view channel"
            if not (is_admin or bool(perms & PERMISSION_CONNECT)):
                C.err("perms", f"missing CONNECT on #{ch_name}")
                return False, "", "cannot connect"
            if not (is_admin or bool(perms & PERMISSION_STREAM)):
                C.err("perms", f"missing STREAM (Go Live) permission on #{ch_name}")
                return False, "", "cannot stream"
        except Exception:
            pass

    return True, resolved_guild_id, ch_name


class ViewerEngine:
    """Optional automated alt account that joins the VC and watches the stream."""

    def __init__(self, token: str, console: Console) -> None:
        self.token = token.strip()
        self.console = console
        self.ws: MiniWebSocket | None = None
        self.running = False
        self.guild_id = ""
        self.channel_id = ""
        self.stream_key = ""
        self.user_id = ""
        self.username = ""
        self.heartbeat_interval = 41.25
        self.sequence: int | None = None
        self._thread: threading.Thread | None = None
        self._is_watching = False
        self._last_watch_sent = 0.0

    def start(self, guild_id: str, channel_id: str) -> None:
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.running = True
        self._is_watching = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def join_voice(self) -> None:
        if not self.ws or self.ws.closed or not self.guild_id or not self.channel_id:
            return
        try:
            self.ws.send(json.dumps({
                "op": 4,
                "d": {
                    "guild_id": self.guild_id,
                    "channel_id": self.channel_id,
                    "self_mute": True,
                    "self_deaf": True,
                    "self_video": False,
                },
            }))
        except Exception:
            pass

    def leave_voice(self) -> None:
        self._is_watching = False
        self.stream_key = ""
        if not self.ws or self.ws.closed or not self.guild_id:
            return
        try:
            self.ws.send(json.dumps({
                "op": 4,
                "d": {
                    "guild_id": self.guild_id,
                    "channel_id": None,
                    "self_mute": True,
                    "self_deaf": True,
                    "self_video": False,
                },
            }))
        except Exception:
            pass

    def watch(self, stream_key: str, force: bool = False) -> None:
        now = time.time()
        if not force and self._is_watching and self.stream_key == stream_key and (now - self._last_watch_sent) < 60:
            return
        self.stream_key = stream_key
        if not self.ws or self.ws.closed:
            return
        try:
            self.ws.send(json.dumps({
                "op": 20,
                "d": {"stream_key": stream_key},
            }))
            self._last_watch_sent = now
            if not self._is_watching:
                self._is_watching = True
                self.console.ok("viewer", f"alt ({self.username or 'alt'}) watching stream")
        except Exception:
            pass

    def _run(self) -> None:
        C = self.console
        while self.running:
            try:
                self.ws = MiniWebSocket(GATEWAY_URL, path="/?v=9&encoding=json")
                self.ws.connect()
                last_hb = time.time()
                while self.running and self.ws and not self.ws.closed:
                    now = time.time()
                    remaining = self.heartbeat_interval - (now - last_hb)
                    if remaining <= 0:
                        self.ws.send(json.dumps({"op": 1, "d": self.sequence}))
                        last_hb = now
                        remaining = self.heartbeat_interval

                    msg = self.ws.recv(timeout=max(0.5, remaining))
                    if not msg:
                        continue
                    if isinstance(msg, dict) and msg.get("op") == "close":
                        code = msg.get("code")
                        if code == 4004:
                            C.err("viewer", "alt token invalid/expired (code 4004) — update via Option 3 or 6")
                            self.running = False
                        break

                    op = msg.get("op")
                    s = msg.get("s")
                    t = msg.get("t")
                    d = msg.get("d") or {}

                    if s is not None:
                        self.sequence = s

                    if op == 10:
                        self.heartbeat_interval = d.get("heartbeat_interval", 41250) / 1000.0
                        last_hb = time.time()
                        self.ws.send(json.dumps({"op": 1, "d": self.sequence}))
                        self.ws.send(json.dumps({
                            "op": 2,
                            "d": {
                                "token": self.token,
                                "capabilities": 16381,
                                "properties": _local_props(),
                                "presence": {
                                    "status": "online",
                                    "since": 0,
                                    "activities": [],
                                    "afk": False,
                                },
                            },
                        }))
                    elif op == 1:
                        self.ws.send(json.dumps({"op": 1, "d": self.sequence}))
                        last_hb = now
                    elif op == 0:
                        if t == "READY":
                            u = d.get("user") or {}
                            self.user_id = str(u.get("id", ""))
                            self.username = u.get("username", "alt")
                            C.ok("viewer", f"alt connected ({self.username})")
                            self.join_voice()
                            if self.stream_key:
                                time.sleep(1.0)
                                self.watch(self.stream_key, force=True)
                        elif t == "STREAM_CREATE":
                            key = d.get("stream_key", "")
                            if key and (not self.channel_id or f":{self.channel_id}:" in key) and (not self.stream_key or key == self.stream_key):
                                time.sleep(0.5)
                                self.watch(key, force=True)
                        elif t == "STREAM_DELETE":
                            if d.get("stream_key") == self.stream_key:
                                self._is_watching = False
                                self.stream_key = ""
            except Exception:
                pass
            if not self.running:
                break
            time.sleep(3.0)

    def stop(self) -> None:
        self.running = False
        self.leave_voice()
        if self.ws and not self.ws.closed:
            try:
                self.ws.close()
            except Exception:
                pass


class GatewayStreamEngine:
    def __init__(self, state: State, session: Session, console: Console) -> None:
        self.state = state
        self.session = session
        self.console = console
        self.ws: MiniWebSocket | None = None
        self.voice_conn: VoiceConnection | None = None
        self.stream_conn: VoiceConnection | None = None
        self.running = False
        self.heartbeat_interval = 41.25
        self.sequence: int | None = None
        self.start_time = 0.0

        self.gateway_session_id = ""
        self.user_id = ""
        self.stream_key = ""

        self.voice_session_id = ""
        self.voice_token = ""
        self.voice_endpoint = ""
        self.voice_connected = False
        self._voice_gen = 0

        self.stream_token = ""
        self.stream_endpoint = ""
        self.rtc_server_id = ""
        self.stream_connected = False
        self.stream_ever_active = False
        self._stream_recreate_attempts = 0
        self._user_left_vc = False
        self._was_already_in_vc = False
        self._rejoining_voice = False
        self._on_break = False
        self._break_until = 0.0
        self.viewer_engine: ViewerEngine | None = None

        self._status_thread: threading.Thread | None = None
        self._ticker_thread: threading.Thread | None = None

        self.guild_id = ""
        self.channel_id = ""
        self.channel_name = ""
        self.detected_guild_id = ""
        self.detected_channel_id = ""
        self.channel_members: set[str] = set()
        self.stream_viewer_ids: set[str] = set()
        self.counted_stream_seconds = 0.0
        self.current_session_stream_seconds = 0.0
        self._saved_stream_seconds = 0.0
        self._cycle_count = 0
        self.last_tick_time = 0.0
        self.ready_received = threading.Event()
        self._stop_event = threading.Event()
        self._cached_supplemental_guilds: list[dict] = []

    def get_viewer_count(self) -> int:
        members = set(self.channel_members) | set(self.stream_viewer_ids)
        if self.user_id:
            members.discard(str(self.user_id))
        if self.viewer_engine and self.viewer_engine.running and not self._on_break:
            if self.viewer_engine.user_id:
                members.add(str(self.viewer_engine.user_id))
            else:
                return max(len(members), 1)
        return len(members)

    def _save_unsaved_hours(self, count_session: bool = True) -> None:
        unsaved = self.counted_stream_seconds - self._saved_stream_seconds
        if unsaved >= 10:
            self.state.total_stream_hours_claimed += unsaved / 3600.0
            if count_session:
                self.state.total_stream_sessions += 1
            self._saved_stream_seconds = self.counted_stream_seconds
            self.state.save()

    def _run_cycle_break(self) -> None:
        """Stop stream cleanly before Discord's 10h limit, wait 10m 15s, then resume."""
        C = self.console
        self._on_break = True
        self._cycle_count += 1
        self._break_until = time.time() + BREAK_DURATION_SECONDS
        self.stream_connected = False
        self.voice_connected = False

        C.warn(
            "rollover",
            f"cycle {self._cycle_count} reached {format_timer(self.current_session_stream_seconds)} — "
            f"taking {BREAK_DURATION_SECONDS // 60}m {BREAK_DURATION_SECONDS % 60}s break so Discord counts this session",
        )
        self._save_unsaved_hours(count_session=True)

        if self.ws and not self.ws.closed and self.stream_key:
            try:
                self.ws.send(json.dumps({
                    "op": 19,
                    "d": {"stream_key": self.stream_key},
                }))
            except Exception:
                pass
        self.stream_key = ""

        if self.stream_conn:
            try:
                self.stream_conn.close()
            except Exception:
                pass
            self.stream_conn = None

        if self.voice_conn:
            try:
                self.voice_conn.close()
            except Exception:
                pass
            self.voice_conn = None

        if self.ws and not self.ws.closed and self.guild_id:
            try:
                self.ws.send(json.dumps({
                    "op": 4,
                    "d": {
                        "guild_id": self.guild_id,
                        "channel_id": None,
                        "self_mute": False,
                        "self_deaf": False,
                        "self_video": False,
                    },
                }))
            except Exception:
                pass

        if self.viewer_engine:
            self.viewer_engine.leave_voice()

        while self.running and time.time() < self._break_until:
            self._stop_event.wait(min(10.0, max(0.5, self._break_until - time.time())))

        if not self.running:
            self._on_break = False
            return

        self.current_session_stream_seconds = 0.0
        self._stream_recreate_attempts = 0
        self._on_break = False
        C.ok("rollover", "break complete — starting next stream cycle...")

        if self.viewer_engine:
            self.viewer_engine.join_voice()

        if self.ws and not self.ws.closed and self.guild_id and self.channel_id:
            try:
                self.ws.send(json.dumps({
                    "op": 4,
                    "d": {
                        "guild_id": self.guild_id,
                        "channel_id": self.channel_id,
                        "self_mute": False,
                        "self_deaf": False,
                        "self_video": False,
                    },
                }))
            except Exception:
                pass

    def _stream_ticker(self) -> None:
        self.last_tick_time = time.time()
        while self.running:
            if self._stop_event.wait(30.0) or not self.running:
                break
            now = time.time()
            dt = now - self.last_tick_time
            self.last_tick_time = now
            if self._on_break:
                continue
            if self.stream_connected and self.get_viewer_count() > 0:
                self.counted_stream_seconds += dt
                self.current_session_stream_seconds += dt
                if self.current_session_stream_seconds >= MAX_CONTINUOUS_STREAM_SECONDS:
                    self._run_cycle_break()
                    self.last_tick_time = time.time()

    def _lookup_channel_name(self, channel_id: str) -> tuple[str, str]:
        try:
            status, data = _discord_api_get(
                f"https://discord.com/api/v9/channels/{channel_id}",
                self.state.token,
                self.session.super_props,
            )
            if status == 200 and isinstance(data, dict):
                return str(data.get("name", "channel")), str(data.get("guild_id", ""))
        except Exception:
            pass
        return "channel", ""

    def start_stream(self, guild_id: str = "", channel_id: str = "") -> None:
        C = self.console
        C.rule()
        C.info("connecting to discord gateway...")

        self.ws = MiniWebSocket(GATEWAY_URL, path="/?v=9&encoding=json")
        try:
            self.ws.connect()
        except Exception as exc:
            C.err("gateway", f"connection failed: {exc}")
            C.rule()
            input("  press enter to return to menu")
            return

        C.ok("gateway", "connected")
        self.running = True
        self.start_time = time.time()
        self.counted_stream_seconds = 0.0
        self.current_session_stream_seconds = 0.0
        self._saved_stream_seconds = 0.0
        self._cycle_count = 0
        self._on_break = False
        self.user_id = _user_id_from_token(self.state.token) or ""
        self.stream_ever_active = False
        self._stream_recreate_attempts = 0
        self._user_left_vc = False
        self._was_already_in_vc = False
        self.ready_received.clear()
        self._stop_event.clear()

        threading.Thread(target=self._event_loop, daemon=True).start()
        self.ready_received.wait(timeout=5.0)

        if not self.running:
            C.rule()
            input("  press enter to return to menu")
            return

        if self.detected_channel_id:
            self._was_already_in_vc = True
            target_channel_id = self.detected_channel_id
            target_guild_id = self.detected_guild_id
            ch_name, api_gid = self._lookup_channel_name(target_channel_id)
            if not target_guild_id and api_gid:
                target_guild_id = api_gid
            self.channel_name = ch_name
            C.ok("voice", f"detected active voice channel #{ch_name} ({target_channel_id})")
        else:
            C.info("no active voice channel detected.")
            target_guild_id = ""
            target_channel_id = ""
            while True:
                default_cid = self.state.last_channel_id
                prompt_str = (
                    f"  voice channel id or link [default: {default_cid}]: "
                    if default_cid
                    else "  voice channel id or link: "
                )
                raw_in = input(prompt_str).strip()
                if not raw_in and default_cid:
                    raw_in = default_cid
                if not raw_in or raw_in.lower() in ("q", "quit", "exit"):
                    self._cleanup(self.guild_id)
                    return

                cid = extract_channel_id(raw_in)
                valid, gid, name = validate_stream_target(
                    token=self.state.token,
                    super_props=self.session.super_props,
                    channel_id=cid,
                    console=C,
                )
                if valid:
                    target_channel_id = cid
                    target_guild_id = gid
                    self.channel_name = name
                    self.state.last_guild_id = gid
                    self.state.last_channel_id = cid
                    self.state.save()
                    break

                retry = input("  try again? (y/n, default y): ").strip().lower()
                if retry in ("n", "no", "q", "exit"):
                    self._cleanup(self.guild_id)
                    return

        self.guild_id = target_guild_id
        self.channel_id = target_channel_id

        for g in self._cached_supplemental_guilds:
            if str(g.get("id")) == str(self.guild_id):
                for vs in g.get("voice_states", []):
                    if str(vs.get("channel_id")) == str(self.channel_id):
                        u = str(vs.get("user_id"))
                        if u != str(self.user_id):
                            self.channel_members.add(u)

        if self.state.has_viewer_token:
            C.info("viewer", "starting automated alt viewer...")
            self.viewer_engine = ViewerEngine(self.state.viewer_token, C)
            self.viewer_engine.start(self.guild_id, self.channel_id)
        else:
            C.info("viewer", "no alt token set (Option 3) — ensure at least 1 viewer is in VC")

        try:
            self.ws.send(json.dumps({
                "op": 4,
                "d": {
                    "guild_id": self.guild_id,
                    "channel_id": self.channel_id,
                    "self_mute": False,
                    "self_deaf": False,
                    "self_video": False,
                },
            }))
            C.ok("voice", f"joining #{self.channel_name} ({self.channel_id})")
        except Exception as exc:
            C.err("voice", f"failed to join voice channel: {exc}")
            self._cleanup(self.guild_id)
            return

        self._ticker_thread = threading.Thread(target=self._stream_ticker, daemon=True)
        self._ticker_thread.start()

        self._status_thread = threading.Thread(target=self._status_display, daemon=True)
        self._status_thread.start()

        C.info("press enter at any time to stop streaming")
        C.rule()
        try:
            import msvcrt
            while self.running:
                if msvcrt.kbhit():
                    ch = msvcrt.getch()
                    if ch in (b"\r", b"\n", b"\x03"):
                        break
                time.sleep(0.25)
        except Exception:
            while self.running:
                time.sleep(0.5)

        self._cleanup(self.guild_id)

    def _force_rejoin_voice(self) -> None:
        if not self.running or self._on_break or not self.ws or self.ws.closed or not self.channel_id:
            return
        self._rejoining_voice = True
        self.stream_connected = False
        self.voice_connected = False
        if self.stream_conn:
            try:
                self.stream_conn.close()
            except Exception:
                pass
            self.stream_conn = None
        if self.voice_conn:
            try:
                self.voice_conn.close()
            except Exception:
                pass
            self.voice_conn = None
        try:
            self.ws.send(json.dumps({
                "op": 4,
                "d": {
                    "guild_id": self.guild_id,
                    "channel_id": None,
                    "self_mute": False,
                    "self_deaf": False,
                    "self_video": False,
                },
            }))
        except Exception:
            pass
        time.sleep(0.5)
        try:
            self.ws.send(json.dumps({
                "op": 4,
                "d": {
                    "guild_id": self.guild_id,
                    "channel_id": self.channel_id,
                    "self_mute": False,
                    "self_deaf": False,
                    "self_video": False,
                },
            }))
            self.console.ok("voice", f"re-joining #{self.channel_name} ({self.channel_id})")
        except Exception:
            pass

    def _status_display(self) -> None:
        disconnected_ticks = 0
        while self.running:
            if self._stop_event.wait(30.0) or not self.running:
                break

            counted_hours = self.counted_stream_seconds / 3600.0
            timer_str = format_timer(self.counted_stream_seconds)

            if self._on_break:
                disconnected_ticks = 0
                rem = max(0, int(self._break_until - time.time()))
                self.console.info("break", f"cooldown {rem // 60:02d}m:{rem % 60:02d}s left · {timer_str} ({counted_hours:.2f}h) counted")
                continue

            if self.voice_conn and (getattr(self.voice_conn, "closed", False) or not self.voice_conn.running or not self.voice_conn.ws or self.voice_conn.ws.closed):
                self.voice_connected = False
            if self.stream_conn and (getattr(self.stream_conn, "closed", False) or not self.stream_conn.running or not self.stream_conn.ws or self.stream_conn.ws.closed):
                self.stream_connected = False

            viewers = self.get_viewer_count()
            if self.stream_connected:
                disconnected_ticks = 0
                if viewers > 0:
                    lbl = f"{viewers} viewer" if viewers == 1 else f"{viewers} viewers"
                    cycle_str = format_timer(self.current_session_stream_seconds)
                    self.console.live("stream", f"LIVE ({lbl}) · cycle {cycle_str} · total {timer_str} ({counted_hours:.2f}h)")
                else:
                    self.console.warn("stream", f"PAUSED (0 viewers) · total {timer_str} ({counted_hours:.2f}h)")
            elif self.voice_connected:
                disconnected_ticks = 0
                self.console.info("stream", f"starting stream · total {timer_str} ({counted_hours:.2f}h)")
            else:
                disconnected_ticks += 1
                self.console.info("stream", f"reconnecting · total {timer_str} ({counted_hours:.2f}h)")
                if disconnected_ticks >= 2 and not self._user_left_vc:
                    self.console.warn("watchdog", "connection stalled — rejoining voice...")
                    self._force_rejoin_voice()
                    disconnected_ticks = 0

    def _reconnect(self, can_resume: bool = True) -> bool:
        C = self.console
        if not self.running:
            return False

        self.stream_connected = False
        self.voice_connected = False

        if not can_resume:
            self.gateway_session_id = ""
            self.sequence = None

        if self.stream_conn:
            try:
                self.stream_conn.close()
            except Exception:
                pass
            self.stream_conn = None

        if self.voice_conn:
            try:
                self.voice_conn.close()
            except Exception:
                pass
            self.voice_conn = None

        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None

        attempts = 0
        backoff = 3
        while self.running:
            attempts += 1
            C.warn("gateway", f"reconnecting in {backoff}s (attempt {attempts})...")
            for _ in range(backoff * 10):
                if not self.running:
                    return False
                time.sleep(0.1)

            try:
                self.ws = MiniWebSocket(GATEWAY_URL, path="/?v=9&encoding=json")
                self.ws.connect()

                hello_msg = None
                for _ in range(15):
                    m = self.ws.recv(timeout=1.0)
                    if isinstance(m, dict) and m.get("op") == "close":
                        if m.get("code") == 4004:
                            C.err("auth", "invalid token (code 4004). Update via Option 4 or 5.")
                            self.running = False
                            return False
                    if m and m.get("op") == 10:
                        hello_msg = m
                        break

                if not hello_msg:
                    C.warn("gateway", "no Hello received, retrying...")
                    self.ws.close()
                    self.ws = None
                    backoff = min(15, backoff + 2)
                    continue

                d_hello = hello_msg.get("d", {})
                self.heartbeat_interval = d_hello.get("heartbeat_interval", 41250) / 1000.0
                self.ws.send(json.dumps({"op": 1, "d": self.sequence}))

                resumed = False
                if can_resume and self.gateway_session_id and self.sequence is not None:
                    C.info("gateway", "resuming session (op 6)...")
                    try:
                        self.ws.send(json.dumps({
                            "op": 6,
                            "d": {
                                "token": self.state.token,
                                "session_id": self.gateway_session_id,
                                "seq": self.sequence,
                            },
                        }))

                        for _ in range(30):
                            res_msg = self.ws.recv(timeout=1.0)
                            if isinstance(res_msg, dict):
                                if res_msg.get("op") == "close":
                                    if res_msg.get("code") == 4004:
                                        C.err("auth", "invalid token (code 4004). Update via Option 4 or 5.")
                                        self.running = False
                                        return False
                                    break
                                op_res = res_msg.get("op")
                                t_res = res_msg.get("t")
                                if op_res == 0 and t_res == "RESUMED":
                                    C.ok("gateway", "session resumed")
                                    resumed = True
                                    break
                                elif op_res == 9:
                                    C.warn("gateway", "resume rejected, falling back to identify")
                                    self.gateway_session_id = ""
                                    self.sequence = None
                                    time.sleep(1.0)
                                    break
                                elif op_res == 0 and t_res == "READY":
                                    self._handle_dispatch("READY", res_msg.get("d", {}))
                                    resumed = True
                                    break
                    except Exception:
                        resumed = False

                if not resumed:
                    self.gateway_session_id = ""
                    self.sequence = None
                    C.info("gateway", "identifying (op 2)...")
                    self.ws.send(json.dumps({
                        "op": 2,
                        "d": {
                            "token": self.state.token,
                            "capabilities": 16381,
                            "properties": self.session.props_dict,
                            "presence": {
                                "status": "online",
                                "since": 0,
                                "activities": [],
                                "afk": False,
                            },
                        },
                    }))

                    for _ in range(30):
                        test_msg = self.ws.recv(timeout=1.0)
                        if isinstance(test_msg, dict):
                            if test_msg.get("op") == "close":
                                if test_msg.get("code") == 4004:
                                    C.err("auth", "invalid token (code 4004). Update via Option 4 or 5.")
                                    self.running = False
                                    return False
                                break
                            elif test_msg.get("op") == 0 and test_msg.get("t") == "READY":
                                self._handle_dispatch("READY", test_msg.get("d", {}))
                                resumed = True
                                break

                if not resumed:
                    C.warn("gateway", "READY not received, retrying...")
                    if self.ws:
                        self.ws.close()
                        self.ws = None
                    backoff = min(15, backoff + 2)
                    continue

                if self.channel_id and not self._on_break:
                    self._force_rejoin_voice()

                C.ok("gateway", "reconnected")
                return True

            except Exception as exc:
                C.warn("gateway", f"reconnect attempt {attempts} failed: {exc}")
                if self.ws:
                    self.ws.close()
                    self.ws = None
                backoff = min(15, backoff + 2)

        return False

    def _event_loop(self) -> None:
        last_hb = time.time()

        while self.running:
            try:
                if not self.ws or self.ws.closed:
                    if not self._reconnect():
                        break
                    last_hb = time.time()
                    continue

                now = time.time()
                remaining = self.heartbeat_interval - (now - last_hb)
                if remaining <= 0:
                    if self.ws and not self.ws.closed:
                        try:
                            self.ws.send(json.dumps({"op": 1, "d": self.sequence}))
                            last_hb = now
                            remaining = self.heartbeat_interval
                        except Exception as exc:
                            self.console.warn("gateway", f"heartbeat failed ({exc})")
                            if not self._reconnect():
                                break
                            last_hb = time.time()
                            continue

                msg = self.ws.recv(timeout=max(0.5, remaining))
                if not msg:
                    continue

                if isinstance(msg, dict) and msg.get("op") == "close":
                    code = msg.get("code")
                    reason = msg.get("reason", "")
                    self.console.warn("gateway", f"closed (code {code}: {reason})")
                    if code == 4004:
                        self.console.err("auth", "invalid token (code 4004). Update via Option 4 or 5.")
                        self.running = False
                        break
                    elif code in (4010, 4011, 4012, 4013, 4014):
                        self.console.err("gateway", f"fatal error (code {code}: {reason})")
                        self.running = False
                        break

                    if not self._reconnect():
                        break
                    last_hb = time.time()
                    continue

                op = msg.get("op")
                seq = msg.get("s")
                t = msg.get("t")
                d = msg.get("d") or {}

                if seq is not None:
                    self.sequence = seq

                if op == 10:
                    self.heartbeat_interval = d.get("heartbeat_interval", 41250) / 1000.0
                    last_hb = time.time()
                    self.ws.send(json.dumps({"op": 1, "d": self.sequence}))
                    self.ws.send(json.dumps({
                        "op": 2,
                        "d": {
                            "token": self.state.token,
                            "capabilities": 16381,
                            "properties": self.session.props_dict,
                            "presence": {
                                "status": "online",
                                "since": 0,
                                "activities": [],
                                "afk": False,
                            },
                        },
                    }))
                elif op == 1:
                    self.ws.send(json.dumps({"op": 1, "d": self.sequence}))
                    last_hb = now
                elif op == 0:
                    if t == "RESUMED":
                        self.console.ok("gateway", "session resumed")
                        if self.channel_id and not self._on_break:
                            self._force_rejoin_voice()
                    else:
                        self._handle_dispatch(t, d)
                elif op == 7:
                    self.console.warn("gateway", "reconnect requested (op 7)")
                    if not self._reconnect(can_resume=True):
                        break
                    last_hb = time.time()
                elif op == 9:
                    resumable = bool(d)
                    self.console.warn("gateway", f"session invalidated (op 9, resumable={resumable})")
                    if not self._reconnect(can_resume=resumable):
                        break
                    last_hb = time.time()

            except Exception as exc:
                if not self.running:
                    break
                self.console.warn("gateway", f"connection dropped: {exc}")
                if not self._reconnect():
                    break
                last_hb = time.time()

    def _handle_dispatch(self, event_type: str, d: dict) -> None:
        C = self.console

        if event_type == "READY":
            self.gateway_session_id = d.get("session_id", "")
            user_data = d.get("user", {})
            username = user_data.get("username", "?")
            self.user_id = str(user_data.get("id", self.user_id))
            C.ok("auth", f"authenticated as {username}")

        elif event_type == "READY_SUPPLEMENTAL":
            guilds = d.get("guilds", [])
            self._cached_supplemental_guilds = guilds
            for g in guilds:
                gid = str(g.get("id"))
                for vs in g.get("voice_states", []):
                    vs_uid = str(vs.get("user_id"))
                    vs_cid = str(vs.get("channel_id") or "")
                    if vs_uid == str(self.user_id) and vs_cid:
                        self.detected_guild_id = gid
                        self.detected_channel_id = vs_cid
                        if vs.get("session_id"):
                            self.voice_session_id = vs.get("session_id")
                    elif self.channel_id and vs_cid == str(self.channel_id) and vs_uid != str(self.user_id):
                        self.channel_members.add(vs_uid)
            self.ready_received.set()

        elif event_type == "VOICE_STATE_UPDATE":
            vs_user_id = str(d.get("user_id"))
            vs_channel_id = d.get("channel_id")
            vs_guild_id = str(d.get("guild_id") or "")

            if not self.detected_channel_id and not self.ready_received.is_set():
                if vs_user_id == str(self.user_id) and vs_channel_id:
                    self.detected_channel_id = str(vs_channel_id)
                    self.detected_guild_id = vs_guild_id

            if vs_user_id == str(self.user_id):
                new_session = d.get("session_id", "")
                if new_session:
                    self.voice_session_id = new_session

                if vs_channel_id and str(vs_channel_id) == str(self.channel_id):
                    self._rejoining_voice = False

                if self._on_break or self._rejoining_voice:
                    return

                if self.voice_connected or self.stream_connected or self.stream_ever_active:
                    if vs_channel_id is None:
                        if not self.voice_conn or self.voice_conn.ws is None or self.voice_conn.ws.closed:
                            C.warn("voice", "disconnected from voice channel — stopping stream")
                            self._user_left_vc = True
                            self.voice_connected = False
                            self.stream_connected = False
                            self.running = False
                            return
                    elif self.channel_id and str(vs_channel_id) != str(self.channel_id):
                        if not self.voice_conn or self.voice_conn.ws is None or self.voice_conn.ws.closed:
                            C.warn("voice", f"moved to another voice channel ({vs_channel_id}) — stopping stream")
                            self._user_left_vc = True
                            self.voice_connected = False
                            self.stream_connected = False
                            self.running = False
                            return
            else:
                if self.channel_id:
                    if vs_channel_id and str(vs_channel_id) == str(self.channel_id):
                        was_zero = self.get_viewer_count() == 0
                        self.channel_members.add(vs_user_id)
                        if was_zero and self.stream_connected:
                            C.ok("viewer", "viewer joined VC — accumulation resumed")
                    elif vs_user_id in self.channel_members:
                        self.channel_members.discard(vs_user_id)
                        if self.get_viewer_count() == 0 and self.stream_connected:
                            C.warn("viewer", "0 viewers in VC — accumulation paused")

        elif event_type == "VOICE_SERVER_UPDATE":
            if self._on_break:
                return
            self._rejoining_voice = False
            token = d.get("token", "")
            endpoint = d.get("endpoint") or ""
            v_guild = d.get("guild_id", self.guild_id)

            if not endpoint or not token:
                C.err("voice", "empty voice server endpoint/token")
                return

            if self.voice_conn:
                self.voice_conn.close()
                self.voice_conn = None
            self.voice_connected = False

            self.voice_token = token
            self.voice_endpoint = endpoint
            self._voice_gen += 1
            gen = self._voice_gen

            session_id = self.voice_session_id or self.gateway_session_id
            conn = VoiceConnection(
                endpoint=self.voice_endpoint,
                server_id=v_guild,
                user_id=self.user_id,
                session_id=session_id,
                token=self.voice_token,
                console=C,
                label="voice",
                is_stream=False,
                channel_id=self.channel_id,
            )
            self.voice_conn = conn

            def _connect_voice():
                if not self.running or self._on_break or gen != self._voice_gen:
                    conn.close()
                    return
                if conn.connect():
                    if not self.running or self._on_break or gen != self._voice_gen:
                        conn.close()
                        return
                    conn.start_heartbeat()
                    conn.send_speaking(False)
                    conn.start_silence_pump()
                    self.voice_connected = True
                    C.ok("voice", f"connected (ssrc={conn.ssrc})")

                    time.sleep(0.5)
                    if self.running and not self._on_break and self.ws and not self.ws.closed:
                        try:
                            self.ws.send(json.dumps({
                                "op": 18,
                                "d": {
                                    "type": "guild",
                                    "guild_id": self.guild_id,
                                    "channel_id": self.channel_id,
                                    "preferred_region": None,
                                },
                            }))
                        except Exception as exc:
                            C.warn("stream", f"stream create send error: {exc}")
                else:
                    C.err("voice", "handshake failed, retrying in 2s...")
                    time.sleep(2.0)
                    if self.running and not self._on_break and not self.voice_connected and gen == self._voice_gen:
                        self._force_rejoin_voice()

            threading.Thread(target=_connect_voice, daemon=True).start()

        elif event_type == "STREAM_CREATE":
            self.stream_key = d.get("stream_key", "")
            self.rtc_server_id = d.get("rtc_server_id", "")
            C.ok("stream", f"Go Live active ({self.stream_key})")
            self.stream_connected = True
            self.stream_ever_active = True
            self._stream_recreate_attempts = 0

            viewer_ids = d.get("viewer_ids")
            if viewer_ids is not None:
                self.stream_viewer_ids = set(str(u) for u in viewer_ids if str(u) != str(self.user_id))

            if self.ws and not self.ws.closed and self.stream_key:
                try:
                    self.ws.send(json.dumps({
                        "op": 22,
                        "d": {"stream_key": self.stream_key, "paused": False},
                    }))
                except Exception:
                    pass

            if self.viewer_engine and self.stream_key:
                self.viewer_engine.watch(self.stream_key, force=True)

            viewers = self.get_viewer_count()
            if viewers == 0:
                C.warn("viewer", "0 viewers detected — waiting for a viewer for hours to count")
            else:
                C.ok("viewer", f"{viewers} viewer(s) present — accumulating hours")

        elif event_type == "STREAM_UPDATE":
            viewer_ids = d.get("viewer_ids")
            if viewer_ids is not None:
                self.stream_viewer_ids = set(str(u) for u in viewer_ids if str(u) != str(self.user_id))

        elif event_type == "STREAM_SERVER_UPDATE":
            if self._on_break:
                return
            token = d.get("token", "")
            endpoint = d.get("endpoint") or ""
            s_key = d.get("stream_key") or self.stream_key
            if endpoint and token:
                self.stream_token = token
                self.stream_endpoint = endpoint
                if self.stream_conn:
                    self.stream_conn.close()
                    self.stream_conn = None
                target_server = (
                    self.rtc_server_id
                    or d.get("rtc_server_id")
                    or d.get("guild_id")
                    or self.guild_id
                    or self.channel_id
                )
                v_session = self.voice_session_id or self.gateway_session_id
                conn = VoiceConnection(
                    endpoint=endpoint,
                    server_id=target_server,
                    user_id=self.user_id,
                    session_id=v_session,
                    token=token,
                    console=C,
                    label="stream_rtc",
                    is_stream=True,
                    stream_key=s_key,
                    channel_id=self.channel_id,
                )
                self.stream_conn = conn

                def _connect_stream():
                    if not self.running or self._on_break:
                        conn.close()
                        return
                    if conn.connect():
                        conn.start_heartbeat()
                        try:
                            v_ssrc = conn.video_ssrc
                            r_ssrc = conn.rtx_ssrc
                            conn.ws.send(json.dumps({
                                "op": 12,
                                "d": {
                                    "audio_ssrc": conn.ssrc,
                                    "video_ssrc": v_ssrc,
                                    "rtx_ssrc": r_ssrc,
                                    "streams": [
                                        {
                                            "type": "video",
                                            "rid": "100",
                                            "ssrc": v_ssrc,
                                            "rtx_ssrc": r_ssrc,
                                            "active": True,
                                            "quality": 100,
                                            "max_bitrate": 2500000,
                                            "max_framerate": 30,
                                            "max_resolution": {"type": "fixed", "width": 848, "height": 480},
                                        }
                                    ],
                                },
                            }))
                            conn.send_speaking(True)
                        except Exception:
                            pass
                        conn.start_silence_pump()
                    else:
                        C.warn("stream_rtc", "stream media handshake failed")

                threading.Thread(target=_connect_stream, daemon=True).start()

        elif event_type == "STREAM_DELETE":
            self.stream_connected = False
            if self.stream_conn:
                self.stream_conn.close()
                self.stream_conn = None

            if not self.running or self._on_break or not self.voice_connected or self._user_left_vc:
                return

            if self._stream_recreate_attempts < 3:
                self._stream_recreate_attempts += 1
                C.warn("stream", f"stream stopped by server, retrying in 2s ({self._stream_recreate_attempts}/3)...")

                def _recreate():
                    time.sleep(2.0)
                    if self.running and not self._on_break and self.ws and not self.ws.closed and self.voice_connected and not self._user_left_vc:
                        try:
                            self.ws.send(json.dumps({
                                "op": 18,
                                "d": {
                                    "type": "guild",
                                    "guild_id": self.guild_id,
                                    "channel_id": self.channel_id,
                                    "preferred_region": None,
                                },
                            }))
                        except Exception:
                            pass

                threading.Thread(target=_recreate, daemon=True).start()
            else:
                C.err("stream", "stream stopped repeatedly by server — stopping session")
                self.running = False

    def _cleanup(self, guild_id: str = "") -> None:
        C = self.console
        self.running = False
        self._stop_event.set()
        target_guild = guild_id or self.guild_id

        if self.ws and not self.ws.closed and self.stream_key:
            try:
                self.ws.send(json.dumps({
                    "op": 19,
                    "d": {"stream_key": self.stream_key},
                }))
            except Exception:
                pass

        if self.ws and not self.ws.closed and not self._user_left_vc and not self._was_already_in_vc and target_guild:
            try:
                self.ws.send(json.dumps({
                    "op": 4,
                    "d": {
                        "guild_id": target_guild,
                        "channel_id": None,
                        "self_mute": False,
                        "self_deaf": False,
                        "self_video": False,
                    },
                }))
            except Exception:
                pass

        if self.viewer_engine:
            self.viewer_engine.stop()
            self.viewer_engine = None
        if self.stream_conn:
            self.stream_conn.close()
        if self.voice_conn:
            self.voice_conn.close()
        if self.ws:
            time.sleep(0.3)
            self.ws.close()

        self._save_unsaved_hours(count_session=True)

        if self.stream_connected or self.stream_ever_active:
            counted_hours = self.counted_stream_seconds / 3600.0
            elapsed_wall = time.time() - self.start_time if self.start_time > 0 else 0.0
            if self.counted_stream_seconds >= 10:
                C.ok("stream", f"ended · {format_timer(self.counted_stream_seconds)} ({counted_hours:.2f}h) counted ({format_timer(elapsed_wall)} wall time)")
                C.info("note: discord badge progression typically syncs within 24-48h")
            else:
                C.warn("stream", "ended with 0.00h counted (no viewers were present)")
        else:
            C.info("stream session ended")

        C.rule()
        input("  press enter to return to menu")


def inspect_profile(state: State, session: Session, console: Console) -> None:
    C = console
    if not state.has_token:
        C.err("auth", "no token saved")
        C.rule()
        input("  press enter to continue")
        return

    C.info("fetching profile...")
    uid = _user_id_from_token(state.token)
    if not uid:
        try:
            req_me = urllib.request.Request(
                ME_URL,
                headers={
                    "authorization": state.token,
                    "user-agent": USER_AGENT,
                    "x-super-properties": session.super_props,
                },
            )
            with urllib.request.urlopen(req_me, timeout=10) as resp:
                uid = json.loads(resp.read().decode("utf-8")).get("id", "")
        except Exception:
            pass

    if not uid:
        C.err("profile", "unable to resolve user id from token")
        C.rule()
        input("  press enter to continue")
        return

    url = f"{USERS_URL}/{uid}/profile?with_mutual_guilds=false&with_mutual_friends_count=false"
    req = urllib.request.Request(
        url,
        headers={
            "authorization": state.token,
            "user-agent": USER_AGENT,
            "x-super-properties": session.super_props,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        user = data.get("user", {})
        badges = data.get("badges", [])
        C.rule()
        username = user.get("username", "Unknown")
        global_name = user.get("global_name")
        display = f"{global_name} (@{username})" if global_name else f"@{username}"
        C.ok("account", f"{display} · ID: {uid}")

        if badges:
            C.info(f"badges ({len(badges)}):")
            for b in badges:
                C.info(f"  - {b.get('id', 'badge')}: {b.get('description', '')}")
        else:
            C.info("no public badges equipped")
    except Exception as exc:
        C.err("profile", f"failed to load: {exc}")

    C.rule()
    input("  press enter to continue")


def _discord_api_post(url: str, payload: dict, super_props: str, cookie: str = "") -> tuple[int, dict]:
    headers = {
        "content-type": "application/json",
        "user-agent": USER_AGENT,
        "x-super-properties": super_props,
    }
    if cookie:
        headers["cookie"] = f"cf_clearance={cookie}" if "cf_clearance=" not in cookie else cookie
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            err_data = json.loads(exc.read().decode("utf-8"))
        except Exception:
            err_data = {"message": str(exc.reason)}
        return exc.code, err_data
    except Exception as exc:
        return 0, {"message": str(exc)}


def _login_with_credentials(super_props: str, cookie: str, console: Console) -> str:
    """Log into Discord via /auth/login using matching Discord Client super_properties."""
    C = console
    email = input("  email or phone: ").strip()
    if not email:
        return ""
    password = getpass.getpass("  password (hidden): ")
    if not password:
        return ""

    C.info("auth", "logging into discord...")
    status, data = _discord_api_post(
        "https://discord.com/api/v9/auth/login",
        {"login": email, "password": password, "undelete": False},
        super_props,
        cookie,
    )

    if data.get("captcha_key") or data.get("captcha_sitekey"):
        C.err("auth", "discord requested a CAPTCHA — cannot complete automated login.")
        C.info("tip: log in via Discord app/browser and paste token instead.")
        return ""

    if data.get("mfa") and data.get("ticket"):
        code = input("  2FA code (6-digit): ").strip()
        if not code:
            return ""
        status, data = _discord_api_post(
            "https://discord.com/api/v9/auth/mfa/totp",
            {"code": code, "ticket": data["ticket"]},
            super_props,
            cookie,
        )

    tok = data.get("token", "")
    if tok:
        C.ok("auth", "login successful")
        return tok

    msg = data.get("message", f"HTTP {status}")
    C.err("auth", f"login failed: {msg}")
    return ""


class StreamFarmerApp:
    def __init__(self) -> None:
        self.console = Console()
        self.state = State.load()
        self.session: Session | None = None

    def start(self) -> None:
        _set_low_priority()
        C = self.console
        C.banner()
        self._new_session()

        if not self.state.has_token:
            self._prompt_token()
        else:
            C.ok("auth", "token loaded")
        if not self.state.has_token:
            C.err("token", "required to run")
            return

        if not self.state.has_cookie:
            self._prompt_cookie()
        else:
            C.ok("auth", "cf_clearance cookie loaded")
        if not self.state.has_cookie:
            C.err("cookie", "required to run")
            return

        if self.state.has_token and self.state.has_cookie:
            C.info("validating session...")
            try:
                ensure_token(self.state, self.session.super_props)
                C.ok("auth", "ready")
            except Exception as exc:
                C.warn("auth", f"main token check failed ({exc}) — update via Option 5 or use Option 7 (Alt-Only Watcher)")
        elif self.state.has_viewer_token:
            C.warn("auth", "no main token set — use Option 5 to add one, or Option 7 for Alt-Only Watcher")

        if not HAS_CRYPTO:
            C.err("crypto", "cryptography package missing! Run: pip install -r requirements.txt")
            return

        time.sleep(0.3)
        self.menu()

    def _new_session(self) -> None:
        self.session = Session.new()

    def _prompt_token(self) -> None:
        print("  1. Login with Email & Password")
        print("  2. Paste Token manually")
        mode = input("  > ").strip()
        if mode == "1":
            entered = _login_with_credentials(self.session.super_props, self.state.cookie, self.console)
        else:
            entered = input("  token: ").strip()
        if entered:
            self.state.token = entered
            self.state.fetched_at = 0
            self.state.save()
            self.console.ok("token", "saved")

    def _prompt_cookie(self) -> None:
        entered = input("  cf_clearance cookie: ").strip()
        if entered:
            self.state.cookie = entered
            self.state.save()
            self.console.ok("cookie", "saved")

    def _refresh(self) -> None:
        C = self.console
        tok = input("  new token (enter to keep current): ").strip()
        if tok:
            self.state.token = tok
            C.ok("token", "updated")

        ck = input("  new cf_clearance cookie (enter to keep current): ").strip()
        if ck:
            self.state.cookie = ck
            C.ok("cookie", "updated")

        C.info("refreshing analytics token...")
        try:
            self.state.fetched_at = 0
            ensure_token(self.state, self.session.super_props)
            self._new_session()
            self.state.save()
            C.ok("auth", "refreshed")
        except Exception as exc:
            C.err("auth", str(exc))
        time.sleep(0.8)

    def _choose_token_input(self, label: str) -> tuple[str, str]:
        print("  1. Login with Email & Password")
        print("  2. Paste new token")
        print("  3. Clear token")
        mode = input("  > ").strip()
        if mode == "1":
            return mode, _login_with_credentials(self.session.super_props, self.state.cookie, self.console)
        if mode == "2":
            return mode, input(f"  {label}: ").strip()
        return mode, ""

    def _prompt_viewer_token(self) -> None:
        C = self.console
        C.rule()
        C.info("Alt Viewer Token (Optional)")
        C.info("Discord requires >= 1 viewer in VC for stream hours to count.")
        curr = (
            self.state.viewer_token[:10] + "..." + self.state.viewer_token[-4:]
            if len(self.state.viewer_token) > 15
            else (self.state.viewer_token or "Not set")
        )
        C.info(f"current: {curr}")
        mode, entered = self._choose_token_input("alt token")
        if entered:
            self.state.viewer_token = entered
            self.state.save()
            C.ok("viewer", "alt token saved")
        elif mode == "3":
            self.state.viewer_token = ""
            self.state.save()
            C.warn("viewer", "alt token cleared")
        time.sleep(0.8)

    def run_stream_farmer(self) -> None:
        C = self.console
        C.rule()
        if not self.state.has_viewer_token:
            C.warn("note", "no alt viewer set — have an alt or friend in VC so hours count")
        C.info("auto-rollover: pauses 10m 15s every 9h 50m so sessions stay under Discord's 10h cap")
        GatewayStreamEngine(self.state, self.session, self.console).start_stream()

    def _reset_main_token(self) -> None:
        C = self.console
        C.rule()
        mode, entered = self._choose_token_input("new main token")

        if entered:
            self.state.token = entered
            self.state.fetched_at = 0
            self.state.save()
            try:
                ensure_token(self.state, self.session.super_props)
                self._new_session()
                self.state.save()
                C.ok("token", "updated and verified")
            except Exception as exc:
                C.warn("token", f"saved ({exc})")
        elif mode == "3":
            self.state.token = ""
            self.state.analytics_token = ""
            self.state.save()
            C.warn("token", "cleared")
        time.sleep(0.8)

    def _reset_alt_token(self) -> None:
        C = self.console
        C.rule()
        mode, entered = self._choose_token_input("new alt token")
        if entered:
            self.state.viewer_token = entered
            self.state.save()
            C.ok("viewer", "alt token updated")
        elif mode == "3":
            self.state.viewer_token = ""
            self.state.save()
            C.warn("viewer", "alt token cleared")
        time.sleep(0.8)

    def run_alt_watcher(self) -> None:
        C = self.console
        C.rule()
        if not self.state.has_viewer_token:
            C.err("viewer", "no alt token set — configure it via Option 3 first")
            input("  press enter to return to menu")
            return

        default_cid = self.state.last_channel_id
        prompt_str = (
            f"  voice channel id or link [default: {default_cid}]: "
            if default_cid
            else "  voice channel id or link: "
        )
        raw_in = input(prompt_str).strip() or default_cid
        if not raw_in or raw_in.lower() in ("q", "quit", "exit"):
            return

        cid = extract_channel_id(raw_in)
        me_status, _ = _discord_api_get("https://discord.com/api/v9/users/@me", self.state.viewer_token, self.session.super_props)
        if me_status == 401:
            C.err("viewer", "alt token is invalid or expired (HTTP 401) — update via Option 3 or 6")
            input("  press enter to return to menu")
            return
        gid = self.state.last_guild_id if cid == self.state.last_channel_id else ""
        if not gid:
            status, ch_data = _discord_api_get(
                f"https://discord.com/api/v9/channels/{cid}",
                self.state.viewer_token,
                self.session.super_props,
            )
            if status == 200 and isinstance(ch_data, dict):
                gid = str(ch_data.get("guild_id", ""))
                ch_name = ch_data.get("name", cid)
            else:
                C.err("channel", f"could not look up channel {cid} (HTTP {status})")
                input("  press enter to return to menu")
                return
        else:
            ch_name = cid

        if not gid:
            C.err("channel", "channel is not in a server")
            input("  press enter to return to menu")
            return

        self.state.last_guild_id = gid
        self.state.last_channel_id = cid
        self.state.save()

        C.info("viewer", f"starting alt watcher in #{ch_name} ({cid})...")
        C.info("stream from your Discord app on your main account; press enter here to stop")
        C.rule()

        viewer = ViewerEngine(self.state.viewer_token, C)
        viewer.start(gid, cid)
        try:
            import msvcrt
            while viewer.running:
                if msvcrt.kbhit():
                    if msvcrt.getch() in (b"\r", b"\n", b"\x03"):
                        break
                time.sleep(0.25)
        except Exception:
            while viewer.running:
                time.sleep(0.5)

        viewer.stop()
        C.info("viewer", "alt watcher stopped")
        C.rule()
        input("  press enter to return to menu")

    def menu(self) -> None:
        C = self.console
        while True:
            C.banner()
            viewer_status = "enabled" if self.state.has_viewer_token else "none (optional)"
            print(f"  Total: {self.state.total_stream_hours_claimed:,.1f}h ({self.state.total_stream_sessions} sessions) | Alt viewer: {viewer_status}")
            C.rule()
            print("  1. Start Stream Farmer")
            print("  2. Inspect Profile & Badges")
            print("  3. Configure Alt Viewer Token")
            print("  4. Refresh Auth (Token & Cookie)")
            print("  5. Reset Main Token")
            print("  6. Reset Alt Token")
            print("  7. Alt-Only Watcher (Use with Discord App)")
            print("  8. Exit")
            C.rule()

            choice = input("  > ").strip()
            print()
            if choice == "1":
                self.run_stream_farmer()
            elif choice == "2":
                inspect_profile(self.state, self.session, self.console)
            elif choice == "3":
                self._prompt_viewer_token()
            elif choice == "4":
                self._refresh()
            elif choice == "5":
                self._reset_main_token()
            elif choice == "6":
                self._reset_alt_token()
            elif choice == "7":
                self.run_alt_watcher()
            elif choice in ("8", "exit", "q"):
                break
            else:
                C.warn("input", "invalid option")
                time.sleep(0.6)


def main() -> None:
    try:
        StreamFarmerApp().start()
    except KeyboardInterrupt:
        print()
        Console().warn("exit", "interrupted by user")


if __name__ == "__main__":
    main()
