"""Commit-file contracts shared by services and storage.

These values describe bytes a command will install or remove. They do not
open project directories or choose where files live.
"""
from collections.abc import Iterable
import hashlib
from pathlib import Path
import struct
from typing import BinaryIO
from uuid import UUID
import zipfile

from pydantic import Field

from opendirector.domain.creation.base import Contract, Fingerprint
from opendirector.domain.projects import ProjectError

CHUNK_BYTES = 1024 * 1024
MAX_CREATION_TEXT_BYTES = 1024 * 1024


class AssetFileWrite(Contract):
    assetId: UUID = Field(description='Asset ID.')
    uploadHandle: UUID = Field(description='Server-issued staged upload ID.')
    fingerprint: Fingerprint = Field(description='Immutable content fingerprint.')
    size: int = Field(strict=True, ge=0, description='Content size in bytes.')


class AssetFileDelete(Contract):
    assetId: UUID = Field(description='Asset ID.')
    fingerprint: Fingerprint = Field(description='Immutable content fingerprint.')
    size: int = Field(strict=True, ge=0, description='Content size in bytes.')


def stream_identity(stream):
    digest, size = hashlib.sha256(), 0
    while chunk := stream.read(CHUNK_BYTES):
        digest.update(chunk)
        size += len(chunk)
    return 'sha256:' + digest.hexdigest(), size


def copy_verified_asset(
    source: Iterable[bytes] | BinaryIO,
    output: BinaryIO,
    *,
    size: int,
    fingerprint: str,
    mismatch_code: str = 'asset_download_integrity',
    mismatch_message: str = '下载内容与素材指纹或大小不一致。请检查来源并使用新文件名重试。',
) -> None:
    """Copy original bytes from an iterable or readable stream with a size bound and SHA-256 verification."""
    digest = hashlib.sha256()
    written = 0
    chunks = iter(lambda: source.read(CHUNK_BYTES), b'') if hasattr(source, 'read') else source
    for chunk in chunks:
        written += len(chunk)
        if written > size:
            break
        output.write(chunk)
        digest.update(chunk)
    if written != size or 'sha256:' + digest.hexdigest() != fingerprint:
        raise ProjectError(mismatch_message, 409, code=mismatch_code)


def read_bounded(stream, max_bytes: int, error_message: str, *, code: str | None = None) -> bytes:
    """Read stream up to max_bytes, raising ProjectError if exceeded."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(min(CHUNK_BYTES, max_bytes - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ProjectError(error_message, 413, code=code)
        chunks.append(chunk)
    return b''.join(chunks)


def validate_zip_directory(
    path: Path,
    *,
    max_entries: int,
    max_directory_bytes: int = 8 * 1024 * 1024,
    allow_zip64: bool = False,
) -> None:
    """Bound central-directory work before ZipFile allocates entry objects."""
    size = path.stat().st_size
    with path.open('rb') as stream:
        window_start = max(0, size - 65557)
        stream.seek(window_start)
        tail = stream.read(65557)
        offset = tail.rfind(b'PK\x05\x06')
        if offset < 0 or len(tail) - offset < 22:
            raise zipfile.BadZipFile('EOCD')
        end = window_start + offset
        disk, start_disk, on_disk, count, length, start, comment = struct.unpack_from('<4H2LH', tail, offset + 4)
        if disk or start_disk or on_disk != count or end + 22 + comment != size:
            raise zipfile.BadZipFile('EOCD')
        if allow_zip64:
            if end >= 20:
                stream.seek(end - 20)
                if stream.read(4) == b'PK\x06\x07':
                    z_disk, pointer, disks = struct.unpack('<LQL', stream.read(16))
                    if z_disk or disks != 1 or pointer + 76 != end:
                        raise zipfile.BadZipFile('ZIP64 locator')
                    stream.seek(pointer)
                    if stream.read(4) != b'PK\x06\x06':
                        raise zipfile.BadZipFile('ZIP64 EOCD')
                    stream.seek(pointer + 32)
                    count, length, start = struct.unpack('<3Q', stream.read(24))
                    end = pointer
        else:
            for distance, signature in ((20, b'PK\x06\x07'), (76, b'PK\x06\x06')):
                if end >= distance:
                    stream.seek(end - distance)
                    if stream.read(4) == signature:
                        raise zipfile.BadZipFile('ZIP64 unsupported')
        if count > max_entries or length > max_directory_bytes or start + length != end:
            raise zipfile.BadZipFile('central directory')
        stream.seek(start)
        remaining, seen = length, 0
        while remaining:
            header = stream.read(46)
            if len(header) != 46 or header[:4] != b'PK\x01\x02':
                raise zipfile.BadZipFile('central directory header')
            name_size, extra_size, entry_comment_size = struct.unpack_from('<3H', header, 28)
            record_size = 46 + name_size + extra_size + entry_comment_size
            seen += 1
            if record_size > remaining or seen > max_entries:
                raise zipfile.BadZipFile('central directory entry')
            stream.seek(record_size - 46, 1)
            remaining -= record_size
        if seen != count:
            raise zipfile.BadZipFile('central directory count')
