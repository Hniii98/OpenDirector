import importlib.util
import json
import struct
import sys
import types
from pathlib import Path

import pytest

pytestmark = [pytest.mark.cpu, pytest.mark.ready]
ROOT = Path(__file__).resolve().parents[2]


def _pe(machine: int) -> bytes:
    buf = bytearray(0x80)
    buf[0:2] = b'MZ'
    struct.pack_into('<I', buf, 60, 0x40)
    buf[0x40:0x44] = b'PE\x00\x00'
    struct.pack_into('<H', buf, 0x44, machine)
    return bytes(buf)


def _load(name: str, rel: str, monkeypatch=None):
    if monkeypatch is not None and importlib.util.find_spec('setuptools') is None:
        meta = types.SimpleNamespace(
            build_wheel=None, build_editable=None, build_sdist=None,
            get_requires_for_build_wheel=None, get_requires_for_build_editable=None,
            get_requires_for_build_sdist=None, prepare_metadata_for_build_wheel=None,
            prepare_metadata_for_build_editable=None,
        )
        monkeypatch.setitem(sys.modules, 'setuptools', types.SimpleNamespace(build_meta=meta))
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_setup_runtime_dependencies_tracks_interpreter_abi(monkeypatch):
    pkg_setup = _load('od_setup', 'setup.py')
    monkeypatch.setattr(pkg_setup.sysconfig, 'get_platform', lambda: 'win-amd64')
    x64_deps = pkg_setup.runtime_dependencies()
    assert 'webrtcvad-wheels>=2.0.14.post1,<3' in x64_deps
    assert all('platform_machine' not in dep for dep in x64_deps)
    assert all('webrtcvad-wheels' not in dep for dep in pkg_setup.runtime_dependencies('win-arm64'))


@pytest.mark.parametrize(('plat', 'pkg', 'machine', 'mismatch'), [
    ('win-arm64', 'opencode-windows-arm64', 0xAA64, False),
    ('win-amd64', 'opencode-windows-x64-baseline', 0x8664, False),
    ('win-arm64', 'opencode-windows-arm64', 0x8664, True),
])
def test_build_backend_arch_and_release_wheel_pe_check(monkeypatch, tmp_path, plat, pkg, machine, mismatch):
    build_backend = _load('od_build_backend', 'build_backend.py', monkeypatch)
    monkeypatch.setattr(build_backend.platform, 'machine', lambda: 'ARM64')
    monkeypatch.setattr(build_backend.sysconfig, 'get_platform', lambda: plat)
    assert build_backend._windows_target_arch() == ('arm64' if plat == 'win-arm64' else 'x64')
    bad = tmp_path / 'bad.exe'
    bad.write_bytes(b'not-pe')
    with pytest.raises(RuntimeError, match='Invalid Windows executable header'):
        build_backend._windows_pe_machine(bad)

    (tmp_path / 'dist/assets/motion-templates').mkdir(parents=True)
    for name in ('three.min.js', 'LICENSE'):
        (tmp_path / 'dist/assets/motion-templates' / name).write_text('ok', encoding='utf-8')
    (tmp_path / 'packages/agent/skills').mkdir(parents=True)
    (tmp_path / 'packages/core/src/opendirector').mkdir(parents=True)
    (tmp_path / 'node_modules/opencode-ai').mkdir(parents=True)
    (tmp_path / 'node_modules/opencode-ai/package.json').write_text(json.dumps({'bin': {'opencode': 'bin/opencode'}}))
    exe = tmp_path / 'node_modules' / pkg / 'bin/opencode.exe'
    exe.parent.mkdir(parents=True)
    exe.write_bytes(_pe(machine))

    monkeypatch.setattr(build_backend, 'ROOT', tmp_path)
    monkeypatch.setattr(build_backend.os, 'name', 'nt')
    monkeypatch.setattr(build_backend.shutil, 'which', lambda _: 'npm')
    monkeypatch.setattr(build_backend.subprocess, 'run', lambda *a, **k: None)
    monkeypatch.setenv('OPENDIRECTOR_RELEASE_WHEEL', '1')
    monkeypatch.delenv('OPENDIRECTOR_DESKTOP_WHEEL', raising=False)
    if mismatch:
        with pytest.raises(RuntimeError, match='PE architecture mismatch'):
            build_backend.prepare_resources()
    else:
        build_backend.prepare_resources()
        assert build_backend._windows_pe_machine(tmp_path / 'packages/core/src/opendirector/_bundled/bin/opencode.exe') == machine


def test_ffmpeg_win_verify_abi_and_pe_targets(monkeypatch, tmp_path):
    verify = _load('ffmpeg_win_verify', 'apps/desktop/scripts/ffmpeg-win/verify.py')
    monkeypatch.setattr(verify.platform, 'machine', lambda: 'ARM64')
    monkeypatch.setattr(verify.sysconfig, 'get_platform', lambda: 'win-amd64')
    assert verify.expected_pe_machine() == 0x8664
    assert verify.expected_pe_machine('win-arm64') == 0xAA64

    app = tmp_path / 'OpenDirector'
    media, py_exe = app / 'resources/runtime/bin', app / 'resources/runtime/python/python.exe'
    media.mkdir(parents=True)
    py_exe.parent.mkdir(parents=True)
    for path in [*(media / n for n in verify.REQUIRED_BINARIES), py_exe, app / 'OpenDirector.exe']:
        path.write_bytes(_pe(0xAA64))
    assert len(verify.verify_pe_targets(media, py_exe, 0xAA64)) == len(verify.REQUIRED_BINARIES) + 2
    (media / 'avcodec-60.dll').write_bytes(_pe(0x8664))
    with pytest.raises(AssertionError, match='avcodec-60.dll: expected 0xaa64, got 0x8664'):
        verify.verify_pe_targets(media, py_exe, 0xAA64)
