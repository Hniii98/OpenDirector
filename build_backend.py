"""PEP 517/660 backend: build web and native resources for both pip install modes."""
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import sysconfig
from pathlib import Path

from setuptools import build_meta

ROOT = Path(__file__).resolve().parent
WINDOWS_PE_MACHINE = {'x64': 0x8664, 'arm64': 0xAA64}


def _windows_target_arch() -> str:
    plat = sysconfig.get_platform().lower()
    if plat == 'win-arm64':
        return 'arm64'
    if plat == 'win-amd64':
        return 'x64'
    return {'AMD64': 'x64', 'X86_64': 'x64', 'ARM64': 'arm64', 'AARCH64': 'arm64'}[platform.machine().upper()]


def _windows_pe_machine(path: Path) -> int:
    data = path.read_bytes()
    if len(data) < 64 or data[:2] != b'MZ':
        raise RuntimeError(f'Invalid Windows executable header: {path}')
    offset = struct.unpack_from('<I', data, 60)[0]
    if len(data) < offset + 6 or data[offset:offset + 4] != b'PE\x00\x00':
        raise RuntimeError(f'Missing PE signature: {path}')
    return struct.unpack_from('<H', data, offset + 4)[0]


def prepare_resources():
    npm = shutil.which('npm')
    if not npm:
        raise RuntimeError('Building OpenDirector from source requires Node.js 24.22.1+ and npm. '
                           'Install Node.js, then retry pip install -e . / 从源码安装需要 Node.js 和 npm。')
    for command in ([npm, 'ci'], [npm, 'run', 'build']):
        print('OpenDirector build: ' + ' '.join(command), flush=True)
        subprocess.run(command, cwd=ROOT, check=True)
    bundled = ROOT / 'packages/core/src/opendirector/_bundled'
    if bundled.exists():
        shutil.rmtree(bundled)
    shutil.copytree(ROOT / 'dist', bundled / 'web')
    for required_rel in ('assets/motion-templates/three.min.js', 'assets/motion-templates/LICENSE'):
        target = bundled / 'web' / required_rel
        if not target.is_file() or target.stat().st_size == 0:
            raise RuntimeError(f'Missing required bundled Motion Studio asset: {required_rel}')
    shutil.copytree(ROOT / 'packages/agent/skills', bundled / 'skills')
    motion_skills_dir = ROOT / 'packages/agent/motion-skills'
    if motion_skills_dir.is_dir():
        shutil.copytree(motion_skills_dir, bundled / 'motion-skills')
    if os.environ.get('OPENDIRECTOR_DESKTOP_WHEEL') == '1':
        return
    npm_package = ROOT / 'node_modules/opencode-ai'
    metadata = json.loads((npm_package / 'package.json').read_text())
    is_release = os.environ.get('OPENDIRECTOR_RELEASE_WHEEL') == '1'
    if os.name == 'nt':
        arch = _windows_target_arch()
        if is_release:
            package = 'opencode-windows-x64-baseline' if arch == 'x64' else 'opencode-windows-arm64'
            executable = npm_package.parent / package / 'bin/opencode.exe'
            expected_arch = arch
        else:
            preferred = npm_package.parent / f'opencode-windows-{arch}' / 'bin/opencode.exe'
            fallback_arch = 'arm64' if arch == 'x64' else 'x64'
            fallback = npm_package.parent / f'opencode-windows-{fallback_arch}' / 'bin/opencode.exe'
            if preferred.is_file() or not fallback.is_file():
                executable, expected_arch = preferred, arch
            else:
                executable, expected_arch = fallback, fallback_arch
        actual = _windows_pe_machine(executable.resolve())
        expected = WINDOWS_PE_MACHINE[expected_arch]
        if actual != expected:
            raise RuntimeError(
                f'Bundled OpenCode PE architecture mismatch for Windows {expected_arch}: '
                f'expected 0x{expected:04x}, got 0x{actual:04x} ({executable})'
            )
    elif is_release and platform.machine().lower() in {'amd64', 'x86_64'} and sys.platform == 'linux':
        executable = npm_package.parent / 'opencode-linux-x64-baseline/bin/opencode'
    else:
        executable = npm_package / metadata['bin']['opencode']
    subprocess.run([str(executable), '--version'], check=True, cwd=ROOT)
    (bundled / 'bin').mkdir()
    shutil.copy2(executable.resolve(), bundled / 'bin' / ('opencode.exe' if os.name == 'nt' else 'opencode'))
    license_file = ROOT / 'node_modules/opencode-ai/LICENSE'
    if license_file.is_file():
        shutil.copy2(license_file, bundled / 'bin/LICENSE.opencode')


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    prepare_resources()
    return build_meta.build_wheel(wheel_directory, config_settings, metadata_directory)


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    prepare_resources()
    return build_meta.build_editable(wheel_directory, config_settings, metadata_directory)


build_sdist = build_meta.build_sdist
get_requires_for_build_wheel = build_meta.get_requires_for_build_wheel
get_requires_for_build_editable = build_meta.get_requires_for_build_editable
get_requires_for_build_sdist = build_meta.get_requires_for_build_sdist
prepare_metadata_for_build_wheel = build_meta.prepare_metadata_for_build_wheel
prepare_metadata_for_build_editable = build_meta.prepare_metadata_for_build_editable
