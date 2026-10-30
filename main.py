import base64
import gc
import html
import http.client
import io
import json
import os
import re
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
from urllib.parse import urlencode, urljoin, urlparse

try:
    # Reduce default per-thread virtual stack size on Linux to keep thread
    # overhead minimal for the gateway heartbeat thread.
    threading.stack_size(128 * 1024)
except (ValueError, RuntimeError):
    pass

STREAM_CHUNK_SIZE = 64 * 1024
USER_AGENT = "DiscordBot (https://github.com/RitzyCash/MedalArchBot, 1.0)"
DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_DEFAULT_GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"


# --- STREAMING TEMP VIDEO BUFFER ---
class _TempVideoBuffer:
    """Disk-backed temporary buffer for downloaded video clips.

    Keeping the clip in an unlinked temporary file instead of a large ``bytes``
    object prevents multi-megabyte video downloads and multipart upload copies
    from bloating the Python heap.
    """

    __slots__ = ("_file", "_size", "_closed")

    def __init__(self):
        self._file = tempfile.TemporaryFile()
        self._size = 0
        self._closed = False

    def write(self, data):
        if not data:
            return 0
        written = self._file.write(data)
        self._size += written
        return written

    def read(self, size=-1):
        if self._closed:
            return b""
        return self._file.read(size)

    def seek(self, offset, whence=io.SEEK_SET):
        if self._closed:
            return 0
        return self._file.seek(offset, whence)

    def tell(self):
        if self._closed:
            return 0
        return self._file.tell()

    def drop_page_cache(self):
        """Advise the OS kernel not to retain this temporary file in RAM cache."""
        if self._closed:
            return
        try:
            self._file.flush()
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                os.posix_fadvise(self._file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass

    def close(self):
        if not self._closed:
            self.drop_page_cache()
            self._closed = True
            try:
                self._file.close()
            except OSError:
                pass

    def __len__(self):
        return self._size

    def __bool__(self):
        return self._size > 0

    def __eq__(self, other):
        if other is self:
            return True
        if isinstance(other, (bytes, bytearray, memoryview)):
            if len(other) != self._size or self._closed:
                return False
            pos = self._file.tell()
            try:
                self._file.seek(0)
                view = memoryview(other)
                offset = 0
                while True:
                    chunk = self._file.read(STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    end = offset + len(chunk)
                    if view[offset:end] != chunk:
                        return False
                    offset = end
                return offset == self._size
            finally:
                self._file.seek(pos)
        return False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def __del__(self):
        self.close()


def _as_binary_stream(video_bytes):
    """Return a readable stream for ``video_bytes`` without copying disk-backed buffers."""
    if isinstance(video_bytes, (bytes, bytearray, memoryview)):
        return io.BytesIO(video_bytes)
    if hasattr(video_bytes, "seek"):
        video_bytes.seek(0)
    return video_bytes


# --- LIGHTWEIGHT HTTP CLIENT (REQUESTS-COMPATIBLE SHIM) ---
class _CaseInsensitiveDict(dict):
    """Minimal case-insensitive header mapping."""

    def __init__(self, initial=None):
        super().__init__()
        self._lower_map = {}
        if initial:
            items = initial.items() if isinstance(initial, dict) else initial
            for k, v in items:
                self[k] = v

    def __setitem__(self, key, value):
        lower = key.lower()
        if lower in self._lower_map:
            super().__delitem__(self._lower_map[lower])
        self._lower_map[lower] = key
        super().__setitem__(key, value)

    def __getitem__(self, key):
        actual = self._lower_map.get(key.lower(), key)
        return super().__getitem__(actual)

    def __contains__(self, key):
        return isinstance(key, str) and key.lower() in self._lower_map

    def get(self, key, default=None):
        actual = self._lower_map.get(key.lower())
        if actual is None:
            return default
        return super().get(actual, default)


class _HTTPResponse:
    """Lightweight HTTP response supporting streaming and lazy body reads."""

    __slots__ = ("status_code", "headers", "url", "_raw", "_conn", "_content")

    def __init__(self, status_code, headers, url, raw=None, conn=None, content=None):
        self.status_code = int(status_code)
        self.headers = _CaseInsensitiveDict(headers)
        self.url = url
        self._raw = raw
        self._conn = conn
        self._content = content

    def iter_content(self, chunk_size=STREAM_CHUNK_SIZE):
        chunk_size = max(1, int(chunk_size or STREAM_CHUNK_SIZE))
        if self._content is not None:
            view = memoryview(self._content)
            for offset in range(0, len(view), chunk_size):
                yield bytes(view[offset : offset + chunk_size])
            return

        if self._raw is None:
            return

        try:
            while True:
                chunk = self._raw.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        except (http.client.HTTPException, OSError) as exc:
            raise requests.RequestException(str(exc)) from exc
        finally:
            self.close()

    @property
    def content(self):
        if self._content is None:
            if self._raw is None:
                self._content = b""
            else:
                try:
                    self._content = self._raw.read()
                except (http.client.HTTPException, OSError) as exc:
                    raise requests.RequestException(str(exc)) from exc
                finally:
                    self.close()
        return self._content

    @property
    def text(self):
        raw_bytes = self.content
        if not raw_bytes:
            return ""
        content_type = self.headers.get("Content-Type") or ""
        charset = "utf-8"
        match = re.search(r"charset=([^\s;]+)", content_type, re.IGNORECASE)
        if match:
            charset = match.group(1).strip("\"'") or "utf-8"
        try:
            return raw_bytes.decode(charset, errors="replace")
        except LookupError:
            return raw_bytes.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if 400 <= self.status_code < 600:
            self.close()
            raise requests.HTTPError(f"{self.status_code} HTTP Error for url: {self.url}")

    def close(self):
        raw, self._raw = self._raw, None
        conn, self._conn = self._conn, None
        if raw is not None:
            try:
                raw.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def __del__(self):
        self.close()


def _split_timeout(timeout):
    if isinstance(timeout, (tuple, list)):
        if len(timeout) >= 2:
            return float(timeout[0]), float(timeout[1])
        if len(timeout) == 1:
            return float(timeout[0]), float(timeout[0])
    if isinstance(timeout, (int, float)):
        return float(timeout), float(timeout)
    return 10.0, 60.0


def _stream_length_and_reset(fileobj):
    if isinstance(fileobj, (bytes, bytearray, memoryview)):
        return len(fileobj), io.BytesIO(fileobj)
    if isinstance(fileobj, str):
        encoded = fileobj.encode("utf-8")
        return len(encoded), io.BytesIO(encoded)
    if hasattr(fileobj, "__len__"):
        if hasattr(fileobj, "seek"):
            fileobj.seek(0)
        return len(fileobj), fileobj
    if hasattr(fileobj, "seek") and hasattr(fileobj, "tell"):
        pos = fileobj.tell()
        fileobj.seek(0, io.SEEK_END)
        end = fileobj.tell()
        fileobj.seek(pos, io.SEEK_SET)
        return max(0, end - pos), fileobj
    raw = fileobj.read()
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return len(raw), io.BytesIO(raw)


def _prepare_multipart_plan(data, files):
    """Build a streaming multipart plan without reading file contents into RAM."""
    boundary = f"----MedalArchBotBoundary{os.urandom(12).hex()}"
    segments = []
    total_length = 0

    if isinstance(data, dict):
        data_items = list(data.items())
    elif data:
        data_items = list(data)
    else:
        data_items = []

    for field_name, value in data_items:
        if value is None:
            continue
        val_bytes = value if isinstance(value, bytes) else str(value).encode("utf-8")
        part = (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
        ).encode("utf-8") + val_bytes + b"\r\n"
        segments.append(("bytes", part))
        total_length += len(part)

    if isinstance(files, dict):
        file_items = list(files.items())
    elif files:
        file_items = list(files)
    else:
        file_items = []

    for field_name, file_spec in file_items:
        custom_headers = None
        content_type = "application/octet-stream"
        if isinstance(file_spec, (tuple, list)):
            if len(file_spec) == 2:
                filename, fileobj = file_spec
            elif len(file_spec) == 3:
                filename, fileobj, content_type = file_spec
            else:
                filename, fileobj, content_type, custom_headers = file_spec[:4]
        else:
            filename = field_name
            fileobj = file_spec

        header_lines = [
            f"--{boundary}",
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"',
        ]
        if content_type:
            header_lines.append(f"Content-Type: {content_type}")
        if isinstance(custom_headers, dict):
            for hk, hv in custom_headers.items():
                header_lines.append(f"{hk}: {hv}")
        header_bytes = ("\r\n".join(header_lines) + "\r\n\r\n").encode("utf-8")
        file_size, stream = _stream_length_and_reset(fileobj)
        trailer_bytes = b"\r\n"

        segments.append(("bytes", header_bytes))
        segments.append(("stream", (stream, file_size)))
        segments.append(("bytes", trailer_bytes))
        total_length += len(header_bytes) + file_size + len(trailer_bytes)

    closing = f"--{boundary}--\r\n".encode("utf-8")
    segments.append(("bytes", closing))
    total_length += len(closing)
    content_type_header = f"multipart/form-data; boundary={boundary}"
    return content_type_header, total_length, segments


class _RequestsShim:
    """Drop-in subset of ``requests`` backed by ``http.client`` with streaming I/O."""

    class RequestException(OSError):
        pass

    class HTTPError(RequestException):
        pass

    _ssl_context = None

    @classmethod
    def _get_ssl_context(cls):
        if cls._ssl_context is None:
            cls._ssl_context = ssl.create_default_context()
        return cls._ssl_context

    @classmethod
    def request(
        cls,
        method,
        url,
        *,
        headers=None,
        data=None,
        json_data=None,
        files=None,
        timeout=None,
        stream=False,
        max_redirects=10,
    ):
        connect_timeout, read_timeout = _split_timeout(timeout)
        current_url = url
        current_method = method.upper()

        for _ in range(max_redirects + 1):
            parsed = urlparse(current_url)
            scheme = (parsed.scheme or "").lower()
            if scheme not in ("http", "https") or not parsed.hostname:
                raise cls.RequestException(f"Invalid URL: {current_url}")

            port = parsed.port or (443 if scheme == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            req_headers = {
                "Host": parsed.netloc,
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
                "Connection": "close",
            }
            if headers:
                for hk, hv in headers.items():
                    req_headers[hk] = hv

            body_bytes = None
            multipart_plan = None

            if current_method in ("POST", "PUT", "PATCH"):
                if files:
                    ct_header, total_len, segments = _prepare_multipart_plan(data, files)
                    req_headers["Content-Type"] = ct_header
                    req_headers["Content-Length"] = str(total_len)
                    multipart_plan = segments
                elif json_data is not None:
                    body_bytes = json.dumps(json_data).encode("utf-8")
                    req_headers.setdefault("Content-Type", "application/json")
                    req_headers["Content-Length"] = str(len(body_bytes))
                elif data is not None:
                    if isinstance(data, bytes):
                        body_bytes = data
                    elif isinstance(data, str):
                        body_bytes = data.encode("utf-8")
                    else:
                        body_bytes = urlencode(data, doseq=True).encode("utf-8")
                        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
                    req_headers["Content-Length"] = str(len(body_bytes))
                else:
                    req_headers["Content-Length"] = "0"

            conn = None
            try:
                if scheme == "https":
                    conn = http.client.HTTPSConnection(
                        parsed.hostname,
                        port,
                        timeout=connect_timeout,
                        context=cls._get_ssl_context(),
                    )
                else:
                    conn = http.client.HTTPConnection(
                        parsed.hostname,
                        port,
                        timeout=connect_timeout,
                    )

                conn.connect()
                if conn.sock is not None:
                    conn.sock.settimeout(read_timeout)

                conn.putrequest(
                    current_method,
                    path,
                    skip_host=True,
                    skip_accept_encoding=True,
                )
                for hk, hv in req_headers.items():
                    conn.putheader(hk, str(hv))
                conn.endheaders()

                if multipart_plan is not None:
                    for seg_kind, seg_payload in multipart_plan:
                        if seg_kind == "bytes":
                            conn.send(seg_payload)
                        else:
                            file_stream, remaining = seg_payload
                            while remaining > 0:
                                chunk = file_stream.read(min(STREAM_CHUNK_SIZE, remaining))
                                if not chunk:
                                    break
                                if isinstance(chunk, str):
                                    chunk = chunk.encode("utf-8")
                                conn.send(chunk)
                                remaining -= len(chunk)
                            drop_cache = getattr(file_stream, "drop_page_cache", None)
                            if callable(drop_cache):
                                drop_cache()
                elif body_bytes:
                    conn.send(body_bytes)

                raw_res = conn.getresponse()
                status = raw_res.status
                res_headers = raw_res.getheaders()

                if status in (301, 302, 303, 307, 308):
                    location = dict((k.lower(), v) for k, v in res_headers).get("location")
                    if location:
                        raw_res.close()
                        conn.close()
                        current_url = urljoin(current_url, location)
                        if status in (301, 302, 303) and current_method == "POST":
                            current_method = "GET"
                            data = None
                            json_data = None
                            files = None
                        continue

                return _HTTPResponse(
                    status_code=status,
                    headers=res_headers,
                    url=current_url,
                    raw=raw_res,
                    conn=conn,
                )
            except cls.RequestException:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                raise
            except (http.client.HTTPException, OSError, socket.error) as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                raise cls.RequestException(str(exc)) from exc

        raise cls.RequestException(f"Exceeded maximum redirects ({max_redirects}) for {url}")

    @classmethod
    def get(cls, url, headers=None, timeout=None, stream=False):
        return cls.request("GET", url, headers=headers, timeout=timeout, stream=stream)

    @classmethod
    def post(cls, url, data=None, json=None, files=None, headers=None, timeout=None):
        return cls.request(
            "POST",
            url,
            headers=headers,
            data=data,
            json_data=json,
            files=files,
            timeout=timeout,
        )


requests = _RequestsShim


# --- LIGHTWEIGHT DISCORD GATEWAY & REST CLIENT ---
def _run_coroutine(coro):
    """Drive a coroutine to completion without importing ``asyncio`` unless needed."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    import asyncio
    return asyncio.run(coro)


class _DiscordUser:
    __slots__ = ("id", "name", "discriminator", "bot")

    def __init__(self, user_id, name="", discriminator="0", bot=False):
        self.id = int(user_id)
        self.name = str(name or "")
        self.discriminator = str(discriminator or "0")
        self.bot = bool(bot)

    def __str__(self):
        if self.discriminator and self.discriminator != "0":
            return f"{self.name}#{self.discriminator}"
        return self.name

    def __eq__(self, other):
        return isinstance(other, _DiscordUser) and self.id == other.id


class _DiscordMessage:
    __slots__ = ("id", "content", "author", "channel")

    def __init__(self, msg_id, content, author, channel):
        self.id = int(msg_id)
        self.content = str(content or "")
        self.author = author
        self.channel = channel

    async def delete(self):
        """Delete this message using the bot's Discord REST credentials."""
        self.channel._client._api_delete_message(self.channel.id, self.id)


class _ChannelHistoryIterator:
    """Async iterator fetching channel message history in batches without caching."""

    __slots__ = ("_channel", "_limit", "_oldest_first", "_after_id", "_before_id", "_buffer", "_done")

    def __init__(self, channel, limit=200, oldest_first=True):
        self._channel = channel
        self._limit = limit
        self._oldest_first = bool(oldest_first)
        self._after_id = "0" if self._oldest_first else None
        self._before_id = None
        self._buffer = []
        self._done = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        while not self._buffer and not self._done:
            if self._limit is not None and self._limit <= 0:
                self._done = True
                break

            retrieve = 100 if self._limit is None else min(100, self._limit)
            params = {"limit": str(retrieve)}
            if self._oldest_first:
                params["after"] = self._after_id
            elif self._before_id is not None:
                params["before"] = self._before_id

            data = self._channel._client._api_get(
                f"/channels/{self._channel.id}/messages?{urlencode(params)}"
            )
            if not isinstance(data, list) or not data:
                self._done = True
                break

            if self._limit is not None:
                self._limit -= len(data)
            if len(data) < retrieve:
                self._done = True

            if self._oldest_first:
                # Discord returns messages newest-first even with ?after=, so
                # data[0] has the highest ID and reversing yields oldest-first.
                self._after_id = str(data[0]["id"])
                batch = reversed(data)
            else:
                self._before_id = str(data[-1]["id"])
                batch = data

            self._buffer = [
                self._channel._client._build_message(raw_msg, self._channel)
                for raw_msg in batch
            ]

        if not self._buffer:
            raise StopAsyncIteration
        return self._buffer.pop(0)


class _DiscordChannel:
    __slots__ = ("id", "_client")

    def __init__(self, channel_id, client_instance):
        self.id = int(channel_id)
        self._client = client_instance

    def history(self, *, limit=100, oldest_first=False):
        return _ChannelHistoryIterator(self, limit=limit, oldest_first=oldest_first)


class _GatewayReconnect(Exception):
    def __init__(self, code=1000, resumable=True):
        super().__init__(f"Gateway closed with code {code}")
        self.code = code
        self.resumable = resumable


class _MinimalWebSocket:
    """RFC 6455 WebSocket client over stdlib ``ssl`` for Discord Gateway v10."""

    __slots__ = ("_sock", "_buffer", "_send_lock", "_closed")

    def __init__(self, sock, initial_buffer=b""):
        self._sock = sock
        self._buffer = bytearray(initial_buffer)
        self._send_lock = threading.Lock()
        self._closed = False

    @classmethod
    def connect(cls, ws_url, timeout=30.0):
        parsed = urlparse(ws_url)
        host = parsed.hostname
        if not host:
            raise OSError(f"Invalid WebSocket URL: {ws_url}")
        use_tls = (parsed.scheme or "wss").lower() == "wss"
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        if use_tls:
            sock = _RequestsShim._get_ssl_context().wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.netloc}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: {USER_AGENT}\r\n\r\n"
        ).encode("ascii")
        sock.sendall(handshake)

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise OSError("WebSocket handshake closed unexpectedly")
            buf.extend(chunk)

        header_end = buf.index(b"\r\n\r\n") + 4
        header_block = bytes(buf[:header_end]).decode("latin-1", errors="replace")
        status_line = header_block.split("\r\n", 1)[0]
        if " 101 " not in status_line:
            sock.close()
            raise OSError(f"WebSocket upgrade failed: {status_line}")

        leftover = bytes(buf[header_end:])
        return cls(sock, leftover)

    def _recv_exact(self, num_bytes):
        while len(self._buffer) < num_bytes:
            chunk = self._sock.recv(max(4096, num_bytes - len(self._buffer)))
            if not chunk:
                raise _GatewayReconnect(1006, resumable=True)
            self._buffer.extend(chunk)
        out = bytes(self._buffer[:num_bytes])
        del self._buffer[:num_bytes]
        return out

    def send_frame(self, opcode, payload=b""):
        if self._closed:
            return
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked_payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(header + masked_payload)

    def send_json(self, data):
        self.send_frame(0x1, json.dumps(data, separators=(",", ":")))

    def recv_text(self):
        fragments = []
        while True:
            b0, b1 = self._recv_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length) if length else b""
            if mask_key:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # CLOSE
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1000
                try:
                    self.send_frame(0x8, struct.pack("!H", code))
                except Exception:
                    pass
                self.close()
                resumable = code not in (4004, 4010, 4011, 4012, 4013, 4014)
                raise _GatewayReconnect(code=code, resumable=resumable)
            if opcode == 0x9:  # PING
                self.send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # PONG
                continue
            if opcode in (0x1, 0x2, 0x0):
                if fin and not fragments:
                    return payload.decode("utf-8", errors="replace")
                fragments.append(payload)
                if fin:
                    joined = b"".join(fragments)
                    fragments.clear()
                    return joined.decode("utf-8", errors="replace")

    def close(self):
        self._closed = True
        try:
            self._sock.close()
        except Exception:
            pass


class _DiscordIntents:
    """Lightweight Intents configuration requesting only message events."""

    __slots__ = ("guilds", "guild_messages", "dm_messages", "message_content")

    def __init__(self):
        self.guilds = False
        self.guild_messages = True
        self.dm_messages = True
        self.message_content = False

    @classmethod
    def default(cls):
        return cls()

    @classmethod
    def none(cls):
        inst = cls()
        inst.guild_messages = False
        inst.dm_messages = False
        return inst

    @property
    def value(self):
        bits = 0
        if self.guilds:
            bits |= 1 << 0
        if self.guild_messages:
            bits |= 1 << 9
        if self.dm_messages:
            bits |= 1 << 12
        if self.message_content:
            bits |= 1 << 15
        return bits


class _DiscordClient:
    """Minimal Discord bot client with zero guild, member, or message caching."""

    def __init__(self, *, intents=None, **_kwargs):
        self.intents = intents or _DiscordIntents.default()
        self.user = None
        self._token = None
        self._sequence = None
        self._session_id = None
        self._resume_gateway_url = None
        self._events = {}

    def event(self, coro_func):
        self._events[coro_func.__name__] = coro_func
        return coro_func

    def _api_get(self, path):
        if not self._token:
            return None
        headers = {"Authorization": f"Bot {self._token}"}
        url = f"{DISCORD_API_BASE}{path}"
        for _ in range(3):
            try:
                res = _RequestsShim.get(url, headers=headers, timeout=(10, 30))
                try:
                    if res.status_code == 429:
                        retry_after = 1.0
                        try:
                            retry_after = float(res.json().get("retry_after", 1.0))
                        except Exception:
                            pass
                        time.sleep(min(retry_after, 10.0))
                        continue
                    if res.status_code == 200:
                        return res.json()
                    return None
                finally:
                    res.close()
            except Exception as exc:
                print(f"[WARNING] Discord REST request failed for {path}: {exc}")
                return None
        return None

    def _api_delete_message(self, channel_id, message_id):
        """Delete a message, retrying short Discord rate limits when necessary."""
        if not self._token:
            raise RuntimeError("Discord bot is not logged in")

        path = f"/channels/{int(channel_id)}/messages/{int(message_id)}"
        headers = {"Authorization": f"Bot {self._token}"}
        for attempt in range(3):
            res = _RequestsShim.request(
                "DELETE", f"{DISCORD_API_BASE}{path}", headers=headers,
                timeout=(10, 30), max_redirects=0,
            )
            try:
                if res.status_code in (200, 204):
                    return
                if res.status_code == 404:
                    try:
                        if str(res.json().get("code")) == "10008":  # Unknown Message
                            return  # The user or a moderator already deleted it.
                    except (ValueError, TypeError, AttributeError):
                        pass
                if res.status_code != 429 or attempt == 2:
                    raise RuntimeError(f"Discord returned HTTP {res.status_code}: {res.text[:300]}")
                try:
                    retry_after = float(res.json().get("retry_after", 1))
                except (ValueError, TypeError, AttributeError):
                    retry_after = 1.0
                if not 0 <= retry_after <= 30:
                    raise RuntimeError(f"Discord rate limit requires waiting {retry_after} seconds")
            finally:
                res.close()
            time.sleep(retry_after)

    def get_channel(self, channel_id):
        data = self._api_get(f"/channels/{int(channel_id)}")
        if isinstance(data, dict) and "id" in data:
            return _DiscordChannel(int(data["id"]), self)
        return None

    def _build_message(self, raw_msg, channel=None):
        author_data = raw_msg.get("author") or {}
        author = _DiscordUser(
            user_id=int(author_data.get("id") or 0),
            name=author_data.get("username") or "",
            discriminator=author_data.get("discriminator") or "0",
            bot=bool(author_data.get("bot", False)),
        )
        if channel is None:
            channel = _DiscordChannel(int(raw_msg.get("channel_id") or 0), self)
        return _DiscordMessage(
            msg_id=int(raw_msg.get("id") or 0),
            content=raw_msg.get("content") or "",
            author=author,
            channel=channel,
        )

    def _dispatch(self, event_name, *args):
        handler = self._events.get(event_name)
        if handler is None:
            return
        try:
            _run_coroutine(handler(*args))
        except Exception as exc:
            print(f"[ERROR] Exception in {event_name}: {exc}")

    def run(self, token):
        self._token = token.strip()
        gateway_info = self._api_get("/gateway")
        base_gateway_url = (
            gateway_info.get("url")
            if isinstance(gateway_info, dict) and gateway_info.get("url")
            else "wss://gateway.discord.gg"
        )

        while True:
            target_url = self._resume_gateway_url or base_gateway_url
            if "?" not in target_url:
                target_url = target_url.rstrip("/") + "/?v=10&encoding=json"

            ws = None
            hb_stop = threading.Event()
            try:
                ws = _MinimalWebSocket.connect(target_url, timeout=30.0)
                hello = json.loads(ws.recv_text())
                if hello.get("op") != 10:
                    raise _GatewayReconnect(1002, resumable=False)

                heartbeat_interval = float(hello["d"]["heartbeat_interval"]) / 1000.0
                ack_received = [True]

                def heartbeat_loop():
                    while not hb_stop.wait(heartbeat_interval):
                        if not ack_received[0]:
                            ws.close()
                            return
                        ack_received[0] = False
                        try:
                            ws.send_json({"op": 1, "d": self._sequence})
                        except Exception:
                            ws.close()
                            return

                hb_thread = threading.Thread(target=heartbeat_loop, daemon=True)
                hb_thread.start()

                if self._session_id and self._sequence is not None:
                    ws.send_json(
                        {
                            "op": 6,
                            "d": {
                                "token": self._token,
                                "session_id": self._session_id,
                                "seq": self._sequence,
                            },
                        }
                    )
                else:
                    ws.send_json(
                        {
                            "op": 2,
                            "d": {
                                "token": self._token,
                                "intents": self.intents.value,
                                "properties": {
                                    "os": sys.platform,
                                    "browser": "MedalArchBot",
                                    "device": "MedalArchBot",
                                },
                            },
                        }
                    )

                while True:
                    packet = json.loads(ws.recv_text())
                    op = packet.get("op")
                    seq = packet.get("s")
                    if seq is not None:
                        self._sequence = seq

                    if op == 11:  # HEARTBEAT_ACK
                        ack_received[0] = True
                    elif op == 1:  # Server requested immediate heartbeat
                        ws.send_json({"op": 1, "d": self._sequence})
                    elif op == 7:  # RECONNECT
                        raise _GatewayReconnect(1012, resumable=True)
                    elif op == 9:  # INVALID_SESSION
                        resumable = bool(packet.get("d"))
                        if not resumable:
                            self._session_id = None
                            self._sequence = None
                            self._resume_gateway_url = None
                        time.sleep(2.0)
                        raise _GatewayReconnect(4000, resumable=resumable)
                    elif op == 0:  # DISPATCH
                        event_type = packet.get("t")
                        data = packet.get("d") or {}
                        if event_type == "READY":
                            user_data = data.get("user") or {}
                            self.user = _DiscordUser(
                                user_id=int(user_data.get("id") or 0),
                                name=user_data.get("username") or "",
                                discriminator=user_data.get("discriminator") or "0",
                                bot=bool(user_data.get("bot", True)),
                            )
                            self._session_id = data.get("session_id")
                            self._resume_gateway_url = data.get("resume_gateway_url")
                            self._dispatch("on_ready")
                            gc.collect()
                        elif event_type == "MESSAGE_CREATE":
                            msg = self._build_message(data)
                            self._dispatch("on_message", msg)
            except KeyboardInterrupt:
                return
            except _GatewayReconnect as rec:
                if not rec.resumable:
                    if rec.code in (4004, 4013, 4014):
                        raise RuntimeError(f"Discord gateway rejected connection (code {rec.code}).")
                    self._session_id = None
                    self._sequence = None
                    self._resume_gateway_url = None
                time.sleep(2.0)
            except Exception as exc:
                print(f"[WARNING] Gateway connection error ({exc}); reconnecting in 5s...")
                time.sleep(5.0)
            finally:
                hb_stop.set()
                if ws is not None:
                    ws.close()


class _DiscordShim:
    Intents = _DiscordIntents
    Client = _DiscordClient


discord = _DiscordShim


class _YtDlpProxy:
    """Placeholder so ``yt_dlp`` is never imported into the bot process unless mocked."""

    YoutubeDL = None


yt_dlp = _YtDlpProxy()

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# Configuration. Keep credentials in the environment rather than in source control.
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
TARGET_CHANNEL_ID = int(os.getenv("DISCORD_TARGET_CHANNEL_ID", "1494836456982708425"))
ARCH_COMMAND_CHANNEL_ID = 1544744961281491014
DB_FILE = "processed_clips.json"

# Discord's current default upload limit is 20 MiB for bots and webhooks. The
# effective limit can vary by context, so allow an override. Set to 0 to always
# post external links instead of attaching video files to Discord.
DISCORD_MAX_UPLOAD_BYTES = int(os.getenv("DISCORD_MAX_UPLOAD_BYTES", str(20 * 1024 * 1024)))

PONE_RS_UPLOAD_URL = "https://pone.rs/upload"
PONE_RS_ROOT_URL = "https://pone.rs/"
UPLOADBAY_UPLOAD_URL = "https://uploadbay.net/upload.php"
UPLOADBAY_ROOT_URL = "https://uploadbay.net/"
UPLOAD_TIMEOUT = (10, 300)
DOWNLOAD_TIMEOUT = (10, 180)

# Which archive copy plays in the message when a clip is too large to attach to
# Discord. Discord only renders its own video player for a direct file link
# placed in the message body, so the bot resolves one of these share links to a
# playable URL. "uploadbay" (default) plays the Uploadbay copy, "poners" plays
# the pone.rs copy, and "none" posts plain links with no player.
VIDEO_EMBED_SOURCE = os.getenv("DISCORD_VIDEO_EMBED_SOURCE", "uploadbay").strip().lower()
VIDEO_EMBED_INTRO = "Too large to attach to Discord | The clip is archived externally and plays from the message above."
VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v")
VIDEO_PROBE_TIMEOUT = (10, 30)


# --- DATABASE HELPERS ---
def load_processed_clips():
    if not os.path.exists(DB_FILE):
        return set()
    try:
        with open(DB_FILE, "r") as f:
            return set(json.load(f))
    except Exception as e:
        print(f"[ERROR] Failed to load database: {e}")
        return set()


def save_processed_clip(medal_url):
    processed = load_processed_clips()
    processed.add(medal_url)
    try:
        with open(DB_FILE, "w") as f:
            json.dump(list(processed), f, indent=4)
    except Exception as e:
        print(f"[ERROR] Failed to save to database: {e}")


# --- EXTERNAL ARCHIVE UPLOADERS ---
def _normalize_poners_url(candidate):
    """Accept only share URLs hosted by pone.rs, not its upload form URL."""
    if not isinstance(candidate, str):
        return None

    candidate = html.unescape(candidate.strip()).rstrip(".,;)]}")
    if not candidate:
        return None

    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif candidate.startswith("/"):
        candidate = urljoin(PONE_RS_ROOT_URL, candidate)
    elif re.match(r"^(?:[\w-]+\.)*pone\.rs(?:/|$)", candidate, re.IGNORECASE):
        candidate = "https://" + candidate

    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        return None
    if host != "pone.rs" and not host.endswith(".pone.rs"):
        return None
    if parsed.path.rstrip("/").lower() in ("", "/upload"):
        return None
    return candidate


def _extract_poners_url(response):
    """Extract the archive URL from pone.rs' JSON, plain-text, or redirect response."""
    try:
        response_data = response.json()
    except (ValueError, TypeError, AttributeError):
        response_data = None

    if isinstance(response_data, dict):
        # pone.rs reports failures with HTTP 200 and a success flag, so a
        # rejected upload must be surfaced instead of silently discarded.
        if response_data.get("success") is False:
            reason = (
                response_data.get("description")
                or response_data.get("error")
                or response_data.get("errorcode")
                or "unknown error"
            )
            print(f"[ERROR] pone.rs rejected the upload: {reason}")

    for candidate in _iter_upload_url_candidates(response_data):
        upload_url = _normalize_poners_url(candidate)
        if upload_url:
            return upload_url

    response_text = getattr(response, "text", "") or ""
    text_urls = re.findall(
        r'''https?://(?:[\w-]+\.)*pone\.rs[^\s<>"']*''',
        response_text,
        re.IGNORECASE,
    )
    for candidate in text_urls:
        upload_url = _normalize_poners_url(candidate)
        if upload_url:
            return upload_url

    # Some upload handlers redirect to the share page after saving the file.
    upload_url = _normalize_poners_url(getattr(response, "url", "") or "")
    if upload_url:
        return upload_url
    return None


def upload_to_poners(video_bytes, filename="clip.mp4", content_type="video/mp4"):
    try:
        if hasattr(video_bytes, "seek"):
            video_bytes.seek(0)
        files = {"files[]": (filename, video_bytes, content_type)}
        res = requests.post(PONE_RS_UPLOAD_URL, files=files, timeout=UPLOAD_TIMEOUT)
        try:
            res.raise_for_status()
            upload_url = _extract_poners_url(res)
        finally:
            close = getattr(res, "close", None)
            if callable(close):
                close()
        if upload_url:
            return upload_url
        print("[ERROR] pone.rs accepted the request, but no archive URL was found in its response.")
    except Exception as e:
        print(f"[ERROR] pone.rs upload failed: {e}")
    return None


def _normalize_uploadbay_url(candidate):
    """Accept only share URLs hosted by Uploadbay, not its upload form URL."""
    if not isinstance(candidate, str):
        return None

    candidate = html.unescape(candidate.strip()).rstrip(".,;)]}")
    if not candidate:
        return None

    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif candidate.startswith("/"):
        candidate = urljoin(UPLOADBAY_ROOT_URL, candidate)
    elif re.match(r"^(?:www\.)?uploadbay\.net(?:/|$)", candidate, re.IGNORECASE):
        candidate = "https://" + candidate

    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        return None
    if host != "uploadbay.net" and not host.endswith(".uploadbay.net"):
        return None
    if parsed.path.rstrip("/").lower() in ("", "/upload.php"):
        return None
    return candidate


def _iter_upload_url_candidates(value):
    """Walk common JSON response shapes and yield possible upload URLs."""
    if isinstance(value, dict):
        preferred_keys = ("url", "share_url", "download_url", "file_url", "link", "files", "data")
        seen_keys = set()
        for key in preferred_keys:
            if key in value:
                seen_keys.add(key)
                yield from _iter_upload_url_candidates(value[key])
        for key, nested_value in value.items():
            if key not in seen_keys:
                yield from _iter_upload_url_candidates(nested_value)
    elif isinstance(value, (list, tuple)):
        for nested_value in value:
            yield from _iter_upload_url_candidates(nested_value)
    elif isinstance(value, str):
        yield value


def _extract_uploadbay_url(response):
    """Extract the public share link from JSON, plain text, or HTML responses."""
    try:
        response_data = response.json()
    except (ValueError, TypeError, AttributeError):
        response_data = None

    for candidate in _iter_upload_url_candidates(response_data):
        upload_url = _normalize_uploadbay_url(candidate)
        if upload_url:
            return upload_url

    response_text = getattr(response, "text", "") or ""
    # PHP upload handlers commonly return a URL in plain text or an anchor.
    html_candidates = re.findall(
        r'''(?:href|data-url)\s*=\s*["']([^"']+)["']''',
        response_text,
        re.IGNORECASE,
    )
    for candidate in html_candidates:
        upload_url = _normalize_uploadbay_url(candidate)
        if upload_url:
            return upload_url

    text_urls = re.findall(
        r'''https?://(?:[\w-]+\.)*uploadbay\.net[^\s<>"']*''',
        response_text,
        re.IGNORECASE,
    )
    for candidate in text_urls:
        upload_url = _normalize_uploadbay_url(candidate)
        if upload_url:
            return upload_url

    # Some upload handlers redirect to the share page after saving the file.
    upload_url = _normalize_uploadbay_url(getattr(response, "url", ""))
    if upload_url:
        return upload_url
    return None


def upload_to_uploadbay(video_bytes, filename="clip.mp4", content_type="video/mp4"):
    """Upload using Uploadbay's fileToUpload multipart field without a hard-coded browser cookie."""
    headers = {
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://uploadbay.net",
        "Referer": UPLOADBAY_ROOT_URL,
    }
    try:
        files = {"fileToUpload": (filename, _as_binary_stream(video_bytes), content_type)}
        res = requests.post(
            UPLOADBAY_UPLOAD_URL,
            files=files,
            headers=headers,
            timeout=UPLOAD_TIMEOUT,
        )
        try:
            res.raise_for_status()
            upload_url = _extract_uploadbay_url(res)
        finally:
            close = getattr(res, "close", None)
            if callable(close):
                close()
        if upload_url:
            print(f"[SUCCESS] Uploadbay URL: {upload_url}")
            return upload_url
        print("[ERROR] Uploadbay accepted the request, but no share URL was found in its response.")
    except Exception as e:
        print(f"[ERROR] Uploadbay upload failed: {e}")
    return None


# --- VIDEO EMBED (DISCORD NATIVE PLAYER) ---
def _looks_like_video_url(url):
    return urlparse(url).path.lower().endswith(VIDEO_EXTENSIONS)


def _direct_video_candidates(share_url, filename=""):
    """Build the direct-file URLs that could hold the archived video.

    Discord's media proxy only plays a URL that points straight at a video
    file. Uploadbay hands out direct links of the form
    https://uploadbay.net/uploads/<id>.mp4, so the extension is normally
    already there; if the response ever drops it, it can be restored from
    the clip's own file name.
    """
    if not share_url:
        return []

    if _looks_like_video_url(share_url):
        return [share_url]

    parsed = urlparse(share_url)
    extension = os.path.splitext(filename or "")[1].lower()
    if extension and re.search(r"/uploads/[^/]+$", parsed.path, re.IGNORECASE):
        return [share_url + extension]
    return []


def _probe_video_url(url):
    """Check that a URL really serves a video, so Discord can play it."""
    try:
        res = requests.get(
            url,
            headers={"Range": "bytes=0-0", "Accept": "video/*"},
            timeout=VIDEO_PROBE_TIMEOUT,
            stream=True,
        )
    except requests.RequestException as e:
        print(f"[WARNING] Video embed probe failed for {url}: {e}")
        return False

    try:
        headers = getattr(res, "headers", None) or {}
        content_type = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
        status_code = getattr(res, "status_code", 0)
        playable = status_code in (200, 206) and content_type.startswith("video/")
        if not playable:
            print(
                f"[WARNING] {url} did not serve a video "
                f"(status {status_code}, type {content_type or 'unknown'})."
            )
        return playable
    except Exception as e:
        print(f"[WARNING] Video embed probe failed for {url}: {e}")
        return False
    finally:
        close = getattr(res, "close", None)
        if callable(close):
            close()


def resolve_video_embed_url(share_url, filename=""):
    """Return a direct, playable video URL for a share link, or None."""
    for candidate in _direct_video_candidates(share_url, filename):
        if _probe_video_url(candidate):
            return candidate
    return None


# --- DISCORD WEBHOOK HELPERS ---
def make_discord_payload(
    clip_data,
    medal_url,
    poners_url=None,
    uploadbay_url=None,
    external_only=False,
    archive_notes=None,
):
    title = str(clip_data.get("title") or "Untitled Clip")[:256]
    creator = str(clip_data.get("creator") or "Unknown User")[:1024]
    fields = [
        {"name": "Creator", "value": creator, "inline": True},
        {"name": "Uploaded On", "value": str(clip_data.get("upload_date") or "Unknown Date")[:1024], "inline": True},
        {"name": "Source Link", "value": f"[Original Clip]({medal_url})", "inline": True},
    ]
    # Both archive copies live inside the embed. A bare URL in the message body
    # makes Discord render an unfurl preview card, whereas a link inside an
    # embed field stays a clean, clickable link with no preview underneath.
    if poners_url:
        fields.append({"name": "pone.rs Archive", "value": f"[Open archived clip]({poners_url})", "inline": False})
    if uploadbay_url:
        fields.append({"name": "Uploadbay Archive", "value": f"[Open archived clip]({uploadbay_url})", "inline": False})
    for note in archive_notes or []:
        fields.append({"name": "Archive Notice", "value": str(note)[:1024], "inline": False})

    embed = {
        "title": title,
        "color": 16711680,
        "fields": fields,
    }
    if external_only:
        embed["description"] = "This clip is too large to attach to Discord. It was uploaded outside of Discord."

    payload = {"embeds": [embed]}
    if uploadbay_url or external_only:
        # Plain text only, and deliberately no URL: Discord does not render its
        # own media embed for a message that already carries an embed, so the
        # video player is posted as a separate message (see post_video_to_discord).
        payload["content"] = VIDEO_EMBED_INTRO
    return payload


def post_video_to_discord(video_url):
    """Post the archived clip on its own message so Discord plays it.

    Discord only renders its own media embed for a message that contains
    nothing but the link. A message that already carries an embed gets the
    embed only, so the player has to be posted separately.
    """
    if not WEBHOOK_URL:
        print("[ERROR] DISCORD_WEBHOOK_URL is not configured.")
        return None

    try:
        return requests.post(WEBHOOK_URL, json={"content": video_url}, timeout=DOWNLOAD_TIMEOUT)
    except requests.RequestException as e:
        print(f"[ERROR] Discord video post failed: {e}")
        return None


def post_to_discord(payload, video_bytes=None, filename="clip.mp4", content_type="video/mp4"):
    if not WEBHOOK_URL:
        print("[ERROR] DISCORD_WEBHOOK_URL is not configured.")
        return None

    try:
        if video_bytes is None:
            return requests.post(WEBHOOK_URL, json=payload, timeout=DOWNLOAD_TIMEOUT)

        files = {"file": (filename, _as_binary_stream(video_bytes), content_type)}
        data = {"payload_json": json.dumps(payload)}
        return requests.post(
            WEBHOOK_URL,
            data=data,
            files=files,
            timeout=UPLOAD_TIMEOUT,
        )
    except requests.RequestException as e:
        print(f"[ERROR] Discord webhook request failed: {e}")
        return None


def is_discord_upload_too_large(response):
    """Recognize Discord's standard 413/40005 errors and equivalent messages."""
    if response is None:
        return False
    if getattr(response, "status_code", None) == 413:
        return True

    try:
        error_data = response.json()
    except (ValueError, TypeError, AttributeError):
        error_data = {}

    if isinstance(error_data, dict) and str(error_data.get("code")) == "40005":
        return True

    error_text = " ".join(
        str(part)
        for part in (
            getattr(response, "text", ""),
            error_data.get("message", "") if isinstance(error_data, dict) else "",
            error_data.get("error", "") if isinstance(error_data, dict) else "",
        )
    ).lower()
    return bool(
        re.search(
            r"request entity too large|payload too large|file.{0,40}too large|"
            r"too large.{0,40}file|maximum.{0,40}(?:file|upload|size)|"
            r"exceeds?.{0,40}(?:limit|maximum|size)",
            error_text,
        )
    )


def discord_post_succeeded(response):
    return response is not None and getattr(response, "status_code", None) in (200, 204)


# --- MEDAL EXTRACTOR ---
def _format_medal_info(info):
    if not isinstance(info, dict) or not info.get("url"):
        return None

    raw_date = str(info.get("upload_date") or "")
    formatted_date = "Unknown Date"
    if len(raw_date) == 8 and raw_date.isdigit():
        formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"

    extension = re.sub(r"[^a-zA-Z0-9]", "", str(info.get("ext") or "mp4")).lower() or "mp4"
    content_type = {
        "mp4": "video/mp4",
        "mov": "video/quicktime",
        "qt": "video/quicktime",
        "webm": "video/webm",
    }.get(extension, "application/octet-stream")

    return {
        "title": info.get("title") or "Untitled Clip",
        "creator": info.get("uploader") or "Unknown User",
        "upload_date": formatted_date,
        "video_url": info.get("url"),
        "filename": f"clip.{extension}",
        "content_type": content_type,
    }


def _extract_medal_via_api(medal_url):
    """Extract clip metadata directly from Medal's JSON API without loading yt-dlp."""
    match = re.search(
        r"medal\.tv/(?:games/[^/?#&]+/)?clips?/(?P<id>[^/?#&]+)",
        medal_url,
        re.IGNORECASE,
    )
    if not match:
        return None

    video_id = match.group("id")
    api_url = f"https://medal.tv/api/content/{video_id}"
    res = _RequestsShim.get(api_url, headers={"Accept": "application/json"}, timeout=(10, 30))
    try:
        if res.status_code != 200:
            return None
        content_data = res.json()
    finally:
        res.close()

    if not isinstance(content_data, dict):
        return None

    video_url = None
    for key in ("contentUrl", "unwatermarkedVideoUrl", "contentUrl1080p", "contentUrl720p", "contentUrl480p"):
        candidate = content_data.get(key)
        if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
            if "video/privacy-protected-guest" not in candidate:
                video_url = candidate
                break

    if not video_url:
        social_url = f"https://medal.tv/api/content/{video_id}/socialVideoUrl"
        social_res = _RequestsShim.get(
            social_url,
            headers={"Range": "bytes=0-0"},
            timeout=(10, 30),
            stream=True,
        )
        try:
            if social_res.status_code in (200, 206) and social_res.url:
                if "video/privacy-protected-guest" not in social_res.url:
                    video_url = social_res.url
        finally:
            social_res.close()

    if not video_url:
        return None

    upload_date = None
    created = content_data.get("created")
    if isinstance(created, (int, float)) and created > 0:
        ts = created / 1000.0 if created > 1e11 else float(created)
        upload_date = time.strftime("%Y%m%d", time.gmtime(ts))

    poster = content_data.get("poster")
    uploader = poster.get("displayName") if isinstance(poster, dict) else None
    ext = os.path.splitext(urlparse(video_url).path)[1].lstrip(".").lower() or "mp4"

    return _format_medal_info(
        {
            "title": content_data.get("contentTitle") or "Untitled Clip",
            "uploader": uploader or "Unknown User",
            "upload_date": upload_date,
            "url": video_url,
            "ext": ext,
        }
    )


def _extract_medal_via_subprocess(medal_url):
    """Run yt-dlp in a short-lived child process so its ~35 MB footprint is freed immediately."""
    import subprocess

    script = (
        "import json, sys, yt_dlp\n"
        "opts = {'quiet': True, 'no_warnings': True, 'format': 'best'}\n"
        "with yt_dlp.YoutubeDL(opts) as ydl:\n"
        "    info = ydl.extract_info(sys.argv[1], download=False)\n"
        "print(json.dumps({\n"
        "    'title': info.get('title', 'Untitled Clip'),\n"
        "    'uploader': info.get('uploader', 'Unknown User'),\n"
        "    'upload_date': info.get('upload_date'),\n"
        "    'url': info.get('url'),\n"
        "    'ext': info.get('ext', 'mp4'),\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, medal_url],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "yt-dlp subprocess failed").strip()
        raise RuntimeError(err)

    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return None
    return _format_medal_info(json.loads(lines[-1]))


def get_medal_clip_data(medal_url):
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "best",
    }
    try:
        # If a test patched main.yt_dlp.YoutubeDL, use the injected mock directly.
        if getattr(yt_dlp, "YoutubeDL", None) is not None:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(medal_url, download=False)
                return _format_medal_info(info)

        try:
            clip_data = _extract_medal_via_api(medal_url)
            if clip_data and clip_data.get("video_url"):
                return clip_data
        except Exception:
            pass

        return _extract_medal_via_subprocess(medal_url)
    except Exception as e:
        print(f"[ERROR] yt-dlp failed to extract clip: {e}")
        return None


def _download_clip_to_buffer(video_res):
    """Stream the clip into an unlinked temp file on disk when ``iter_content`` is available."""
    iter_content = getattr(video_res, "iter_content", None)
    if not callable(iter_content):
        return video_res.content

    buf = _TempVideoBuffer()
    try:
        for chunk in iter_content(chunk_size=STREAM_CHUNK_SIZE):
            if chunk:
                buf.write(chunk)
        buf.seek(0)
        buf.drop_page_cache()
        return buf
    except Exception:
        buf.close()
        raise
    finally:
        close = getattr(video_res, "close", None)
        if callable(close):
            close()


def _close_response(res):
    close = getattr(res, "close", None)
    if callable(close):
        close()


# --- PROCESS AND UPLOAD ---
async def process_medal_url(medal_url, *, force=False):
    # Automatic channel monitoring skips duplicates. An explicit !arch command
    # can also archive an older clip that was previously marked as processed.
    if not force and medal_url in load_processed_clips():
        return False

    print(f"[INFO] Processing new clip: {medal_url}")
    clip_data = get_medal_clip_data(medal_url)

    if not clip_data or not clip_data.get("video_url"):
        print("[ERROR] Could not extract direct video URL.")
        return False

    print(f"[INFO] Extract successful! Downloading clip: {clip_data['title']}")
    video_bytes = None
    try:
        try:
            video_res = requests.get(clip_data["video_url"], timeout=DOWNLOAD_TIMEOUT)
            video_res.raise_for_status()
            video_bytes = _download_clip_to_buffer(video_res)
        except requests.RequestException as e:
            print(f"[ERROR] Failed to download clip: {e}")
            return False

        filename = clip_data.get("filename", "clip.mp4")
        content_type = clip_data.get("content_type", "video/mp4")

        print("[INFO] Uploading backup copy to pone.rs...")
        poners_url = upload_to_poners(video_bytes, filename, content_type)
        archive_notes = []
        if poners_url:
            print(f"[SUCCESS] pone.rs Backup URL: {poners_url}")
        else:
            print("[WARNING] pone.rs archive failed; falling back to Uploadbay for this clip.")
            archive_notes.append("pone.rs failed to upload, only UploadBay worked. Tell Swift about this!")

        exceeds_configured_limit = len(video_bytes) > DISCORD_MAX_UPLOAD_BYTES
        uploadbay_url = None
        if exceeds_configured_limit:
            print(
                f"[INFO] Clip is {len(video_bytes)} bytes, over the Discord attachment limit "
                f"({DISCORD_MAX_UPLOAD_BYTES} bytes); skipping the Discord file upload."
            )
        if exceeds_configured_limit or not poners_url:
            # Uploadbay is a second archive copy for oversized clips, and the
            # fallback archive whenever the pone.rs upload did not produce a link.
            if exceeds_configured_limit:
                print("[INFO] Uploading a second archive copy to Uploadbay...")
            else:
                print("[INFO] Uploading a fallback archive copy to Uploadbay...")
            uploadbay_url = upload_to_uploadbay(video_bytes, filename, content_type)

            if not poners_url and not uploadbay_url:
                print("[ERROR] No external archive upload succeeded; leaving the clip unprocessed for retry.")
                return False

        # Resolved lazily: only a clip that is not attached to Discord gets a video
        # player, and the source is probed at most once per clip.
        video_embed_url = None
        video_embed_resolved = False

        def resolve_video_embed():
            nonlocal video_embed_url, video_embed_resolved
            if video_embed_resolved:
                return video_embed_url
            video_embed_resolved = True

            source = VIDEO_EMBED_SOURCE
            if source not in ("uploadbay", "poners"):
                if source not in ("none", ""):
                    print(f"[WARNING] Unknown DISCORD_VIDEO_EMBED_SOURCE '{source}'; posting links only.")
                return None

            share_url = uploadbay_url if source == "uploadbay" else poners_url
            if not share_url:
                print(f"[WARNING] No {source} archive link is available for the video player.")
                return None

            video_embed_url = resolve_video_embed_url(share_url, filename)
            if video_embed_url:
                print(f"[SUCCESS] Video player URL: {video_embed_url}")
            else:
                print("[WARNING] No playable direct video URL was found; posting archive links only.")
            return video_embed_url

        def post_video_message(video_url):
            """Post the clip on its own message so Discord renders a video player.

            This is a separate webhook call on purpose: Discord does not render
            its media embed for a message that already carries an embed. It is
            sent before the archive embed, so the clip plays above the details.
            """
            if not video_url:
                return
            print("[INFO] Posting the clip as a separate message so Discord plays it...")
            res = post_video_to_discord(video_url)
            try:
                if discord_post_succeeded(res):
                    print("[SUCCESS] Posted the video message to Discord.")
                else:
                    status = getattr(res, "status_code", None)
                    print(
                        f"[WARNING] The video message could not be posted (status {status}); "
                        "the archive links in the embed below are unaffected."
                    )
            finally:
                _close_response(res)

        payload = make_discord_payload(
            clip_data,
            medal_url,
            poners_url=poners_url,
            uploadbay_url=uploadbay_url,
            external_only=exceeds_configured_limit,
            archive_notes=archive_notes,
        )
        if exceeds_configured_limit:
            # The player goes out first so the clip plays above the archive embed.
            post_video_message(resolve_video_embed())
        post_res = post_to_discord(
            payload,
            video_bytes=None if exceeds_configured_limit else video_bytes,
            filename=filename,
            content_type=content_type,
        )

        try:
            if discord_post_succeeded(post_res):
                print("[SUCCESS] Posted clip archive to Discord successfully!")
                save_processed_clip(medal_url)
                return True

            # The actual webhook limit can be lower than the configured threshold. If
            # Discord rejects an attachment for its size, retry as a link-only embed.
            if not exceeds_configured_limit and is_discord_upload_too_large(post_res):
                print("[INFO] Discord rejected the attachment as too large; retrying with archive links only.")
                if not uploadbay_url:
                    print("[INFO] Uploading an archive copy to Uploadbay for the link-only post...")
                    uploadbay_url = upload_to_uploadbay(video_bytes, filename, content_type)
                if not poners_url and not uploadbay_url:
                    print("[ERROR] No external archive upload succeeded; leaving the clip unprocessed for retry.")
                    return False

                link_payload = make_discord_payload(
                    clip_data,
                    medal_url,
                    poners_url=poners_url,
                    uploadbay_url=uploadbay_url,
                    external_only=True,
                    archive_notes=archive_notes,
                )
                # The player goes out first so the clip plays above the archive embed.
                post_video_message(resolve_video_embed())
                link_post_res = post_to_discord(link_payload)
                try:
                    if discord_post_succeeded(link_post_res):
                        print("[SUCCESS] Posted link-only archive to Discord successfully!")
                        save_processed_clip(medal_url)
                        return True
                    if link_post_res is not None:
                        print(
                            f"[ERROR] Link-only webhook post failed with status "
                            f"{link_post_res.status_code}: {link_post_res.text}"
                        )
                    return False
                finally:
                    _close_response(link_post_res)

            if post_res is not None:
                print(f"[ERROR] Webhook upload failed with status {post_res.status_code}: {post_res.text}")
            return False
        finally:
            _close_response(post_res)
    finally:
        close_buf = getattr(video_bytes, "close", None)
        if callable(close_buf):
            close_buf()
        video_bytes = None
        gc.collect()


# --- DISCORD BOT EVENTS ---
def _is_arch_command(content):
    parts = (content or "").strip().split(maxsplit=1)
    return bool(parts and parts[0].lower() == "!arch")


def _arch_command_url(content):
    """Return the single Medal clip URL from an !arch command, if valid."""
    parts = (content or "").strip().split()
    if len(parts) != 2 or parts[0].lower() != "!arch":
        return None

    candidate = parts[1]
    if candidate.startswith("<") and candidate.endswith(">"):
        candidate = candidate[1:-1]
    if re.match(r"^(?:www\.)?medal\.tv/", candidate, re.IGNORECASE):
        candidate = "https://" + candidate

    try:
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None

    if (
        parsed.scheme.lower() not in ("http", "https")
        or host not in ("medal.tv", "www.medal.tv")
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 80, 443)
        or not re.search(r"(?:^|/)clips?/[^/]+", parsed.path, re.IGNORECASE)
    ):
        return None
    return candidate


@client.event
async def on_ready():
    print(f"[READY] Logged in as {client.user} (ID: {client.user.id})")

    channel = client.get_channel(TARGET_CHANNEL_ID)
    if not channel:
        print("[ERROR] Target channel not found. Check DISCORD_TARGET_CHANNEL_ID.")
        return

    processed_clips = load_processed_clips()
    first_run = not os.path.exists(DB_FILE)

    if first_run:
        print("[INITIALIZATION] First run detected! Scanning channel history to log existing clips...")
    else:
        print("[CATCH-UP] Scanning channel history for missed clips while offline...")

    found_count = 0
    async for msg in channel.history(limit=200, oldest_first=True):
        # Commands are handled only as live messages in their dedicated channel,
        # never as ordinary links during the automatic channel's history scan.
        if _is_arch_command(msg.content):
            continue
        if "medal.tv/" in msg.content and "/clips/" in msg.content:
            urls = re.findall(r"https?://[^\s]+", msg.content)
            medal_url = next((u for u in urls if "medal.tv" in u), None)

            if medal_url:
                if first_run:
                    if medal_url not in processed_clips:
                        processed_clips.add(medal_url)
                        save_processed_clip(medal_url)
                    found_count += 1
                elif medal_url not in processed_clips:
                    if await process_medal_url(medal_url):
                        processed_clips.add(medal_url)

    if first_run:
        print(
            f"[INITIALIZATION COMPLETE] Marked {found_count} existing clips as archived. "
            "Future clips will now auto-upload."
        )
    else:
        print("[CATCH-UP COMPLETE] Finished catching up on offline messages.")


@client.event
async def on_message(message):
    if message.author == client.user:
        return

    if _is_arch_command(message.content):
        # Do not let !arch trigger the automatic watcher in any other channel.
        if message.channel.id != ARCH_COMMAND_CHANNEL_ID or getattr(message.author, "bot", False):
            return
        medal_url = _arch_command_url(message.content)
        if not medal_url:
            print("[WARNING] Invalid !arch command; expected !arch followed by one Medal clip URL.")
            return

        try:
            archived = await process_medal_url(medal_url, force=True)
        except Exception as exc:
            print(f"[ERROR] !arch failed; keeping the command message: {exc}")
            return
        if not archived:
            print("[WARNING] !arch did not finish archiving; keeping the command message.")
            return

        try:
            await message.delete()
        except Exception as exc:
            print(
                f"[WARNING] Clip was archived, but the !arch message could not be deleted: {exc}. "
                "Check the bot's Manage Messages permission."
            )
        return

    if message.channel.id != TARGET_CHANNEL_ID:
        return

    if "medal.tv/" in message.content and "/clips/" in message.content:
        urls = re.findall(r"https?://[^\s]+", message.content)
        medal_url = next((u for u in urls if "medal.tv" in u), None)

        if medal_url:
            await process_medal_url(medal_url)


def run_bot():
    if not DISCORD_BOT_TOKEN:
        raise RuntimeError("Set the DISCORD_BOT_TOKEN environment variable before starting the bot.")
    if not WEBHOOK_URL:
        raise RuntimeError("Set the DISCORD_WEBHOOK_URL environment variable before starting the bot.")
    if DISCORD_MAX_UPLOAD_BYTES < 0:
        raise RuntimeError("DISCORD_MAX_UPLOAD_BYTES must be zero or greater.")
    client.run(DISCORD_BOT_TOKEN)


if __name__ == "__main__":
    run_bot()
