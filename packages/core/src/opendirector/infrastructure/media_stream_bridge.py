"""In-process loopback HTTP Range bridge for streaming media to child tools like ffmpeg."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import secrets
import threading
from urllib.parse import urlparse

from opendirector.domain.projects import ProjectError
from opendirector.ports.files import CHUNK_BYTES

_RANGE_PATTERN = re.compile(r'^bytes=(\d*)-(\d*)$')
_STREAM_CHUNK_BYTES = min(CHUNK_BYTES, 256 * 1024)


def parse_byte_range(header: str, size: int, *, max_header_len: int = 128) -> tuple[int, int] | None:
    """Parse a single HTTP byte range against total size, or return None if invalid."""
    if len(header) > max_header_len or size <= 0:
        return None
    match = _RANGE_PATTERN.match(header.strip())
    if not match:
        return None
    raw_start, raw_end = match.groups()
    if not raw_start and not raw_end:
        return None
    if not raw_start:
        suffix = int(raw_end)
        if suffix <= 0:
            return None
        start = max(0, size - suffix)
        return start, size - 1
    start = int(raw_start)
    if start >= size:
        return None
    end = int(raw_end) if raw_end else size - 1
    if end < start:
        return None
    return start, min(end, size - 1)


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LoopbackStreamServer:
    """Serves a seekable read-only binary stream over loopback HTTP with byte-range support."""

    def __init__(self, stream, *, size: int, mime_type: str = 'application/octet-stream') -> None:
        self._stream = stream
        self._size = max(0, int(size))
        self._mime_type = mime_type or 'application/octet-stream'
        self._stream_lock = threading.Lock()
        self._closed = threading.Event()
        self._token_path = f'/{secrets.token_urlsafe(24)}'
        self._server: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError('LoopbackStreamServer is not started.')
        host, port = self._server.server_address[:2]
        return f'http://{host}:{port}{self._token_path}'

    def _read_slice(self, offset: int, count: int) -> bytes:
        with self._stream_lock:
            self._stream.seek(offset)
            return self._stream.read(count)

    def _make_handler(self):
        bridge = self

        class _RangeHandler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            timeout = 30.0

            def log_message(self, format: str, *args) -> None:
                return

            def _send_headers(self, status: int, length: int, extra: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header('Content-Type', bridge._mime_type)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(length))
                self.send_header('Connection', 'close')
                if extra:
                    for key, value in extra.items():
                        self.send_header(key, value)
                self.end_headers()

            def _serve(self, *, send_body: bool) -> None:
                if urlparse(self.path).path != bridge._token_path:
                    self._send_headers(404, 0)
                    return

                size = bridge._size
                range_header = self.headers.get('Range')
                if range_header is None:
                    status, start, end, length, extra = 200, 0, size - 1, size, None
                else:
                    parsed = parse_byte_range(range_header, size)
                    if parsed is None:
                        self._send_headers(416, 0, {'Content-Range': f'bytes */{size}'})
                        return
                    start, end = parsed
                    length = end - start + 1
                    status, extra = 206, {'Content-Range': f'bytes {start}-{end}/{size}'}

                first_chunk = b''
                if send_body and end >= start:
                    try:
                        first_chunk = bridge._read_slice(start, min(_STREAM_CHUNK_BYTES, length))
                    except (ProjectError, OSError):
                        self._send_headers(503, 0)
                        return

                self._send_headers(status, length, extra)
                if not send_body or end < start:
                    return

                cursor = start
                remaining = length
                try:
                    if first_chunk:
                        self.wfile.write(first_chunk)
                        self.wfile.flush()
                        read_len = len(first_chunk)
                        cursor += read_len
                        remaining -= read_len
                    while remaining > 0 and not bridge._closed.is_set():
                        chunk = bridge._read_slice(cursor, min(_STREAM_CHUNK_BYTES, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        read_len = len(chunk)
                        cursor += read_len
                        remaining -= read_len
                except (ProjectError, BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def do_HEAD(self) -> None:  # noqa: N802
                self._serve(send_body=False)

            def do_GET(self) -> None:  # noqa: N802
                self._serve(send_body=True)

        return _RangeHandler

    def start(self) -> LoopbackStreamServer:
        if self._server is not None:
            return self
        self._closed.clear()
        self._server = _QuietThreadingHTTPServer(('127.0.0.1', 0), self._make_handler())
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name='media-preview-bridge',
            daemon=True,
        )
        self._thread.start()
        return self

    def close(self) -> None:
        self._closed.set()
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)

    def __enter__(self) -> LoopbackStreamServer:
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> bool | None:
        self.close()
        return None
