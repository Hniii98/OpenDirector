"""One distribution, retaining the core/API source boundaries."""
import os
from pathlib import Path
import shutil
import sysconfig

BASE_DEPENDENCIES = (
    'PyYAML>=6,<7', 'filelock>=3.30,<4', 'httpx[socks]>=0.27,<1', 'anyio>=4,<5',
    'pydantic>=2.12,<3', 'typer>=0.27.3,<0.28', 'Pillow>=12,<14', 'pillow-heif>=1.8.1,<2',
    'fonttools==4.68.0', 'fastapi>=0.115,<1', 'opentelemetry-api<1.46', 'uvicorn>=0.30,<1', 'numpy>=2,<3',
    'starlette>=1.8,<2', 'python-multipart>=0.0.33,<1', 'yt-dlp>=2026.11.23',
    'mcp>=1.26,<2', 'markdown-it-py>=4.2,<5',
    "distlib>=0.4,<1; sys_platform == 'win32'", 'uv==0.11.16',
)


def runtime_dependencies(plat: str | None = None) -> list[str]:
    target = (plat or sysconfig.get_platform()).lower()
    deps = list(BASE_DEPENDENCIES)
    if target != 'win-arm64':
        deps.append('webrtcvad-wheels>=2.0.14.post1,<3')
    return deps


if __name__ == '__main__':
    from setuptools import Distribution, find_packages, setup
    from setuptools.command.bdist_wheel import bdist_wheel
    from setuptools.command.build_py import build_py

    class DesktopBuild(build_py):
        def run(self):
            super().run()
            desktop = Path('apps/desktop')
            modules = desktop / 'node_modules'
            pi = modules / '@earendil-works/pi-coding-agent'
            target = Path(self.build_lib) / 'opendirector/_bundled/pi'
            shutil.copytree(pi / 'dist/bundle', target / 'dist/bundle')
            shutil.copy2(pi / 'package.json', target)
            shutil.copy2(desktop / 'installer/LICENSE.pi', target)
            for dependency in ('@silvia-odwyer/photon-node', 'jiti'):
                shutil.copytree(modules / dependency, target / 'node_modules' / dependency)

    class BundledDistribution(Distribution):
        def has_ext_modules(self):
            return True

    class PlatformWheel(bdist_wheel):
        def get_tag(self):
            return 'py3', 'none', super().get_tag()[2]

    desktop_wheel = os.environ.get('OPENDIRECTOR_DESKTOP_WHEEL') == '1'
    setup(
        install_requires=runtime_dependencies(),
        packages=find_packages('packages/core/src') + find_packages('apps/api/src'),
        package_dir={'opendirector': 'packages/core/src/opendirector',
                     'opendirector_api': 'apps/api/src/opendirector_api'},
        package_data={'opendirector': ['_bundled/**/*', 'agent/pi_compaction.js', 'application/motion/motion_runtime/*', 'domain/local-model-recipes.json', 'domain/download-sources.toml', 'domain/local-omni-runtime/*.toml', 'domain/local-omni-runtime/*.lock', 'domain/local-omni-runtime/*.yaml',
                                      'domain/local-cuda-runtime/pyproject.toml', 'domain/local-cuda-runtime/uv.lock',
                                      'domain/local-cuda-runtime/runtime.json'], 'opendirector_api': ['example-canvases.json']},
        include_package_data=True,
        distclass=BundledDistribution,
        cmdclass={'bdist_wheel': PlatformWheel, 'build_py': DesktopBuild if desktop_wheel else build_py},
        options={'build': {'build_base': 'build/desktop-wheel/staging'}} if desktop_wheel else {},
    )
