"""Shared ComfyUI portable distribution and weight descriptors."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from opendirector import local_hardware

COMFYUI_VERSION = '0.49.0'


@dataclass(frozen=True)
class Artifact:
    path: str
    size: int
    sha256: str

    @property
    def filename(self) -> str:
        return self.path.rsplit('/', 1)[-1]


@dataclass(frozen=True)
class Capability:
    id: str
    artifacts: tuple[Artifact, ...]


EXTRACTOR = Artifact('ip7z/7zip/releases/download/26.06/7zr.exe', 600064,
                     'e80db2dad715a6c5adabe292d31ed54e11f4e9b99ca349827b50573b175891bc')
PORTABLE_X64 = Artifact(
    f'Comfy-Org/ComfyUI/releases/download/v{COMFYUI_VERSION}/ComfyUI_windows_portable_nvidia.7z',
    2061674932, 'e9b0c0ca2cb171082f814489e106e377aaa20034aa3a9acb3ffd32667e95405d')
PORTABLE_ARM64 = Artifact(
    f'Comfy-Org/ComfyUI/releases/download/v{COMFYUI_VERSION}/ComfyUI_windows_portable_nvidia_arm64.7z',
    1895865453, '1776b6b8256b2dbb12a58c4614f486890953cf445297a827533ce22da7d5a726')
MSVC_X64 = Artifact(
    'c2/6e/7ba5696e9d8c1bcb01352f06e441497c308e84f75aba598400646ab31ca7/'
    'msvc_runtime-14.51.36231-cp313-cp313-win_amd64.whl',
    2052033, 'f3c3ac4f733a774f6ae209567e533bfde6f72dc1c10977733bfe09ce01e5b624')
MSVC_ARM64 = Artifact(
    '72/9e/41b6b4d354f4f4a0c95d0071513c7d9d2a01e6d8589ceef279fc1219627e/'
    'msvc_runtime-14.51.36231-cp314-cp314-win_arm64.whl',
    3571701, '5def206b61611097a03a64a3c2f8e0fa7e78e5e57ccd310fc1c83c8e2b75cafa')
MSVC_LIBRARIES = ('msvcp140.dll', 'msvcp140_atomic_wait.dll', 'vcruntime140_threads.dll')
HOST_REQUIREMENT = 'Windows x64 / ARM64 · NVIDIA CUDA'

EXTRA_BYTES = 12 * 1024 ** 3


def windows_arch(arch: str) -> str | None:
    key = arch.lower()
    if key in ('amd64', 'x86_64', 'x64'):
        return 'x64'
    if key in ('arm64', 'aarch64'):
        return 'arm64'
    return None


def runtime_artifacts(arch: str | None = None) -> tuple[Artifact, Artifact, Artifact]:
    resolved = windows_arch(local_hardware.host().arch if arch is None else arch)
    if resolved == 'arm64':
        return (PORTABLE_ARM64, EXTRACTOR, MSVC_ARM64)
    return (PORTABLE_X64, EXTRACTOR, MSVC_X64)


def portable_artifact(arch: str | None = None) -> Artifact:
    return runtime_artifacts(arch)[0]


def artifact_bytes(artifacts: Iterable[Artifact]) -> int:
    return sum(artifact.size for artifact in artifacts)


def supported_host(system: str, arch: str) -> bool:
    return system == 'Windows' and windows_arch(arch) is not None
