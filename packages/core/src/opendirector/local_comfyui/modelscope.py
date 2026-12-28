"""ModelScope repository access with resumable parallel downloads.

ModelScope serves repository files through
``/models/{repo}/resolve/{revision}/{path}``. That endpoint redirects to a
signed CDN URL which honours byte ranges, so large safetensors files are
fetched over several connections and resumed after an interruption. Every
chunk is written into a sparse ``.part`` file tracked by a sidecar manifest,
and the finished file is checked against the pinned SHA-256.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable, Iterable

import httpx
from anyio.from_thread import start_blocking_portal

from opendirector.local_download_sources import ORIGINS
from opendirector.local_comfyui.errors import ComfyUIError

CHUNK_BYTES = 32 * 1024 ** 2
WORKERS = 6
RETRIES = 5


class DownloadClient(ExitStack):
    def __init__(self, cancel: threading.Event) -> None:
        super().__init__()
        self.cancel = cancel
        self._portal = self.enter_context(start_blocking_portal())
        try:
            client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(120, connect=20))
            self._client = self.enter_context(self._portal.wrap_async_context_manager(client))
        except BaseException:
            self.close()
            raise

    def _read(self, path: Path, operation):
        _check_cancelled(self.cancel, path)
        future = self._portal.start_task_soon(operation)
        while not future.done():
            wait([future], timeout=.1)
            if self.cancel.is_set():
                future.cancel()
                _check_cancelled(self.cancel, path)
        return future.result()

    @contextmanager
    def stream(self, method: str, url: str, *, headers: dict[str, str]):
        request = self._client.build_request(method, url, headers=headers)
        response = self._read(Path(request.url.path), partial(self._client.send, request, stream=True))
        try:
            yield response
        finally:
            self._portal.call(response.aclose)

    def blocks(self, response: httpx.Response):
        chunks = response.aiter_bytes()
        path = Path(response.url.path)
        receive = partial(anext, chunks, None)
        while (block := self._read(path, receive)) is not None:
            yield block


@dataclass(frozen=True)
class RemoteFile:
    path: str
    size: int
    sha256: str


def list_files(client: httpx.Client, repo: str, revision: str, root: str = '',
               endpoint: str = ORIGINS['modelscope']) -> list[RemoteFile]:
    response = client.get(f'{endpoint}/api/v1/models/{repo}/repo/files',
                          params={'Revision': revision, 'Root': root})
    response.raise_for_status()
    payload = response.json()
    data = payload.get('Data') or {}
    files = []
    for item in data.get('Files') or []:
        if item.get('Type') != 'blob':
            continue
        files.append(RemoteFile(item['Path'], int(item.get('Size') or 0), item.get('Sha256') or ''))
    return files


def resolve_url(repo: str, revision: str, path: str, endpoint: str = ORIGINS['modelscope']) -> str:
    return f'{endpoint}/models/{repo}/resolve/{revision}/{path}'


def _check_cancelled(cancel: threading.Event | None, path: Path) -> None:
    if cancel is not None and cancel.is_set():
        raise ComfyUIError('local_h3_download', path=path.name)


def sha256_file(path: Path, block: int = 8 * 1024 ** 2, *, cancel: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while chunk := handle.read(block):
            _check_cancelled(cancel, path)
            digest.update(chunk)
    return digest.hexdigest()


def verify(path: Path, size: int, sha256: str, *, cancel: threading.Event | None = None) -> bool:
    _check_cancelled(cancel, path)
    return (path.is_file() and path.stat().st_size == size
            and sha256_file(path, cancel=cancel) == sha256)


def _chunks(size: int, chunk_bytes: int) -> list[tuple[int, int, int]]:
    return [(index, start, min(start + chunk_bytes, size) - 1)
            for index, start in enumerate(range(0, size, chunk_bytes))]


def _load_meta(part: Path, size: int, sha256: str) -> list[list[int]]:
    meta = part.with_name(part.name + '.json')
    if not meta.is_file():
        return []
    try:
        value = json.loads(meta.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    if not isinstance(value, dict) or value.get('size') != size or value.get('sha256') != sha256:
        return []
    done = value.get('done')
    if not isinstance(done, list) or not all(
        isinstance(item, list) and len(item) == 3 and all(type(n) is int for n in item) for item in done
    ):
        return []
    return done


def remaining_bytes(destination: Path, size: int, sha256: str) -> int:
    part = destination.with_name(destination.name + '.part')
    if not part.is_file() or part.stat().st_size != size:
        return size
    done = _load_meta(part, size, sha256)
    expected = {index: (start, end) for index, start, end in _chunks(size, CHUNK_BYTES)}
    for index, start, end in done:
        if expected.get(index) == (start, end):
            del expected[index]
    return sum(end - start + 1 for start, end in expected.values())


def _write_meta(part: Path, size: int, sha256: str, done: list[list[int]]) -> None:
    meta = part.with_name(part.name + '.json')
    temporary = meta.with_name(meta.name + '.tmp')
    temporary.write_text(json.dumps({'size': size, 'sha256': sha256, 'done': done}), encoding='utf-8')
    os.replace(temporary, meta)


def _range_target(client: httpx.Client | DownloadClient, url: str, size: int) -> str:
    """Follow the ModelScope redirect once; the signed CDN URL serves ranges."""
    with client.stream('GET', url, headers={'Range': 'bytes=0-0'}) as response:
        if response.status_code != 206:
            raise ComfyUIError('local_h3_download', path=Path(url).name)
        content_range = response.headers.get('content-range', '')
        _, separator, total = content_range.rpartition('/')
        total = total.strip()
        if not separator or not total.isascii() or not total.isdigit() or int(total) != size:
            raise ComfyUIError('local_h3_download', path=Path(url).name)
        return str(response.url)


def _fetch_range(client: httpx.Client | DownloadClient, url: str, start: int, end: int, part: Path,
                 received: Callable[[int], None] | None, cancel: threading.Event | None) -> int:
    last_error: Exception | None = None
    expected = end - start + 1
    for attempt in range(RETRIES):
        _check_cancelled(cancel, part)
        try:
            with client.stream('GET', url, headers={'Range': f'bytes={start}-{end}'}) as response:
                if response.status_code != 206:
                    raise httpx.HTTPStatusError('range not satisfied',
                                                request=response.request, response=response)
                _check_cancelled(cancel, part)
                written = 0
                with part.open('r+b') as handle:
                    handle.seek(start)
                    blocks = client.blocks(response) if isinstance(client, DownloadClient) else response.iter_bytes(256 * 1024)
                    for block in blocks:
                        _check_cancelled(cancel, part)
                        handle.write(block)
                        written += len(block)
                        if received and written < expected:
                            received(written)
                if written != expected:
                    raise OSError(f'short range body: {written} != {expected}')
                return written
        except (httpx.HTTPError, OSError) as error:
            last_error = error
            delay = min(2 ** attempt, 10)
            if cancel is None:
                time.sleep(delay)
            elif cancel.wait(delay):
                break
    raise ComfyUIError('local_h3_download', path=part.name) from last_error


def download(client: httpx.Client | DownloadClient, url: str, destination: Path, *, size: int, sha256: str,
             workers: int = WORKERS, chunk_bytes: int = CHUNK_BYTES,
             progress: Callable[[int, int], None] | None = None,
             cancel: threading.Event | None = None) -> str:
    """Download one immutable artifact; returns 'reused' or 'downloaded'."""
    if verify(destination, size, sha256, cancel=cancel):
        if progress:
            progress(size, size)
        return 'reused'
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + '.part')
    try:
        final_url = url if url.startswith(ORIGINS['huggingface'] + '/') else _range_target(client, url, size)
    except httpx.HTTPError:
        _check_cancelled(cancel, destination)
        raise
    _check_cancelled(cancel, destination)
    done = _load_meta(part, size, sha256)
    if not part.is_file() or part.stat().st_size != size:
        done = []
        with part.open('wb') as handle:
            handle.truncate(size)
        _write_meta(part, size, sha256, done)
    done_indexes = {item[0] for item in done}
    pending = [item for item in _chunks(size, chunk_bytes) if item[0] not in done_indexes]
    transferred = sum(item[2] - item[1] + 1 for item in done)
    lock = threading.Lock()

    if progress:
        progress(transferred, size)

    inflight: dict[int, int] = {}
    last_sample = 0.0

    def work(chunk: tuple[int, int, int]) -> None:
        nonlocal transferred
        index, start, end = chunk

        def received(count: int) -> None:
            nonlocal last_sample
            with lock:
                inflight[index] = max(count, inflight.get(index, 0))
                now = time.monotonic()
                if progress and now - last_sample >= 0.5:
                    progress(transferred + sum(inflight.values()), size)
                    last_sample = now

        written = _fetch_range(client, final_url, start, end, part, received if progress else None, cancel)
        with lock:
            done.append([index, start, end])
            done.sort()
            _write_meta(part, size, sha256, done)
            inflight.pop(index, None)
            transferred += written
            if progress:
                progress(min(transferred + sum(inflight.values()), size), size)

    limit = max(1, workers)
    with ThreadPoolExecutor(max_workers=limit) as pool:
        queue = iter(pending)
        active: set[Future] = set()
        failure: BaseException | None = None

        def fill() -> None:
            while len(active) < limit:
                if cancel is not None and cancel.is_set():
                    return
                chunk = next(queue, None)
                if chunk is None:
                    return
                active.add(pool.submit(work, chunk))

        fill()
        while active:
            finished, active = wait(active, return_when=FIRST_COMPLETED)
            for future in finished:
                error = future.exception()
                if error is not None and failure is None:
                    failure = error
            if failure is None:
                fill()
        _check_cancelled(cancel, destination)
        if failure is not None:
            raise failure
    if progress:
        progress(size, size)
    digest = sha256_file(part, cancel=cancel)
    _check_cancelled(cancel, destination)
    if digest != sha256:
        part.unlink(missing_ok=True)
        part.with_name(part.name + '.json').unlink(missing_ok=True)
        raise ComfyUIError('local_h3_integrity', path=destination.name)
    os.replace(part, destination)
    part.with_name(part.name + '.json').unlink(missing_ok=True)
    return 'downloaded'


def download_all(client: httpx.Client | DownloadClient, base: Path, entries: Iterable[tuple[str, str, int, str]],
                 progress: Callable[[int, int], None] | None = None,
                 cancel: threading.Event | None = None) -> dict[str, str]:
    """entries: (relative path, url, size, sha256). Returns path -> status."""
    entries = list(entries)
    total = sum(size for _, _, size, _ in entries)
    finished = 0
    results = {}
    for relative, url, size, sha256 in entries:
        def report(done: int, _size: int, offset=finished) -> None:
            if progress:
                progress(offset + done, total)
        results[relative] = download(client, url, base / relative, size=size, sha256=sha256,
                                     progress=report, cancel=cancel)
        finished += size
    if progress:
        progress(total, total)
    return results
