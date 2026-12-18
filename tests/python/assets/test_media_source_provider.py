"""Unit tests for read-only MediaSourceProvider, ChangeTime identity, and MediaSourceGuard."""
from datetime import datetime, timezone
import os
from pathlib import Path
import threading
import time
from unittest.mock import patch

import pytest

from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.media_sources import LocalFsMediaSourceProvider, device_group_key
from opendirector.ports.media_sources import MediaSourceGuard, SourceRoot, SourceStat


def test_local_fs_provider_reads_and_stats_regular_file(tmp_path: Path):
    root_dir = tmp_path / 'media'
    root_dir.mkdir()
    clip = root_dir / 'sub' / 'clip.bin'
    clip.parent.mkdir()
    clip.write_bytes(b'hello-linked-media')

    provider = LocalFsMediaSourceProvider()
    root = SourceRoot(rootId='r1', providerId='local_fs', displayName='media', location=str(root_dir))
    provider.validate_root(root)
    st = provider.stat(root, 'sub/clip.bin')
    assert st.size == len(b'hello-linked-media')
    assert st.tokenStrength == 'strong'
    assert st.changeToken.startswith('win2:' if os.name == 'nt' else 'posix:')

    with provider.open(root, 'sub/clip.bin') as reader:
        assert reader.read(5) == b'hello'
        reader.seek(6)
        assert reader.read() == b'linked-media'


def test_local_fs_provider_rejects_traversal_and_broad_roots(tmp_path: Path):
    provider = LocalFsMediaSourceProvider()
    drive_root = str(Path(tmp_path.anchor))
    with pytest.raises(ProjectError):
        provider.validate_root(SourceRoot(rootId='bad', providerId='local_fs', displayName='bad', location=drive_root))
    if os.name == 'nt':
        with pytest.raises(ProjectError):
            provider.validate_root(SourceRoot(rootId='bad-unc', providerId='local_fs', displayName='bad', location='\\\\nas-server'))
        from opendirector.infrastructure.media_sources import _is_broad_or_invalid_root
        sys_drive = (os.environ.get('SystemDrive') or 'C:').rstrip('\\/').upper()
        assert _is_broad_or_invalid_root(f'{sys_drive}\\') is True
        alt_drive = 'Z:' if sys_drive != 'Z:' else 'Y:'
        assert _is_broad_or_invalid_root(f'{alt_drive}\\') is False

    root_dir = tmp_path / 'media'
    root_dir.mkdir()
    root = SourceRoot(rootId='r1', providerId='local_fs', displayName='media', location=str(root_dir))
    for bad_rel in ('../secret.mp4', '/abs/file.mp4', 'a/../b.mp4', ''):
        with pytest.raises(ProjectError):
            provider.open(root, bad_rel)


def test_local_fs_provider_classifies_permission_error_distinct_from_offline(tmp_path: Path):
    root_dir = tmp_path / 'media'
    root_dir.mkdir()
    clip = root_dir / 'clip.mp4'
    clip.write_bytes(b'abc')
    provider = LocalFsMediaSourceProvider()
    root = SourceRoot(rootId='r1', providerId='local_fs', displayName='media', location=str(root_dir))

    with pytest.raises(ProjectError) as missing_err:
        provider.open(root, 'missing.mp4')
    assert missing_err.value.code == 'source_offline'

    with patch(
        'opendirector.infrastructure.media_sources.open_confined_readonly',
        side_effect=PermissionError(13, 'Access is denied'),
    ):
        with pytest.raises(ProjectError) as denied_err:
            provider.open(root, 'clip.mp4')
        assert denied_err.value.code == 'source_access_denied'
        assert denied_err.value.status == 403


def test_local_fs_provider_rejects_symlinks_or_junctions(tmp_path: Path):
    from process_helpers import directory_link

    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.mp4').write_bytes(b'secret')
    root_dir = tmp_path / 'media'
    root_dir.mkdir()
    link_dir = root_dir / 'linked_dir'
    try:
        directory_link(link_dir, outside)
    except PermissionError:
        pytest.skip('Host does not permit creating directory links/junctions here.')

    provider = LocalFsMediaSourceProvider()
    root = SourceRoot(rootId='r1', providerId='local_fs', displayName='media', location=str(root_dir))
    with pytest.raises(ProjectError):
        provider.open(root, 'linked_dir/secret.mp4')


def test_windows_change_time_detects_same_size_same_mtime_overwrite(tmp_path: Path):
    if os.name != 'nt':
        pytest.skip('Windows ChangeTime specific test.')
    root_dir = tmp_path / 'media'
    root_dir.mkdir()
    clip = root_dir / 'clip.bin'
    clip.write_bytes(b'AAAA1111BBBB2222')
    st_orig = clip.stat()

    provider = LocalFsMediaSourceProvider()
    root = SourceRoot(rootId='r1', providerId='local_fs', displayName='media', location=str(root_dir))
    token_before = provider.stat(root, 'clip.bin').changeToken

    # Overwrite in place with exact same byte length and restore mtime/atime
    time.sleep(0.02)
    clip.write_bytes(b'CCCC3333DDDD4444')
    os.utime(clip, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))

    stat_after = provider.stat(root, 'clip.bin')
    assert stat_after.size == len(b'AAAA1111BBBB2222')
    assert stat_after.tokenStrength == 'strong'
    assert stat_after.changeToken != token_before


def test_device_group_key_normalizes_unc_shares_and_local_dirs(tmp_path: Path):
    a = tmp_path / 'dir_a'
    b = tmp_path / 'dir_b'
    a.mkdir()
    b.mkdir()
    assert device_group_key(str(a)) == device_group_key(str(b))
    assert device_group_key('\\\\NAS-01\\MediaShare\\Trips\\2026') == 'unc://nas-01/mediashare'
    assert device_group_key('//nas-01/mediashare/Drone') == 'unc://nas-01/mediashare'


class _BlockingProvider:
    id = 'mock_blocking'

    def __init__(self, release_event: threading.Event):
        self.release_event = release_event

    def validate_root(self, root: SourceRoot) -> None:
        return None

    def stat(self, root: SourceRoot, rel_path: str) -> SourceStat:
        if root.rootId == 'hung':
            self.release_event.wait(timeout=5.0)
        return SourceStat(size=4, changeToken='v1', tokenStrength='strong', modifiedAt=datetime.now(timezone.utc))

    def open(self, root: SourceRoot, rel_path: str):
        raise NotImplementedError


def test_media_source_guard_isolates_hung_root_and_trips_circuit():
    release = threading.Event()
    now = [100.0]
    guard = MediaSourceGuard(
        _BlockingProvider(release),
        max_concurrency_per_root=1,
        timeout_seconds=0.05,
        failure_threshold=2,
        cooldown_seconds=10.0,
        clock=lambda: now[0],
    )
    hung_root = SourceRoot(rootId='hung', providerId='mock_blocking', displayName='hung', location='\\\\nas\\hung')
    ok_root = SourceRoot(rootId='ok', providerId='mock_blocking', displayName='ok', location='\\\\nas\\ok')

    with pytest.raises(ProjectError) as err1:
        guard.stat(hung_root, 'a.mp4')
    assert err1.value.code == 'storage_unavailable'
    assert guard.active_slots('hung') == 1  # Hung call still holds its slot

    # Healthy root/project remains completely unaffected
    assert guard.stat(ok_root, 'b.mp4').size == 4

    # Second timeout trips circuit breaker
    with pytest.raises(ProjectError):
        guard.stat(hung_root, 'a.mp4')
    assert guard.circuit_state('hung') == 'open'

    release.set()
