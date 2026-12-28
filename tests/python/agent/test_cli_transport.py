import os
from pathlib import Path
import subprocess
import sys

import pytest

from opendirector.agent import cli_transport

pytestmark = [pytest.mark.cpu, pytest.mark.ready]


def _shadow_typer(directory):
    package = directory / 'typer'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('__version__ = "0.25.1-shadow"\n', encoding='utf-8')


def _cli_imports_isolated():
    return subprocess.run(
        [sys.executable, '-I', '-B', '-c', 'import opendirector.cli'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def test_environment_writes_isolated_launchers(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    env = cli_transport.environment(work, 'socket')
    cli_bin = work / '.opendirector-bin'
    assert env['PATH'].split(os.pathsep)[0] == str(cli_bin)
    if os.name == 'nt':
        assert env['OPENDIRECTOR_CLI_PYTHON'] == sys.executable
        cmd = (cli_bin / 'opendirector.cmd').read_text(encoding='ascii')
        wrapper = (cli_bin / 'opendirector').read_text(encoding='utf-8')
        assert cmd == '@"%OPENDIRECTOR_CLI_PYTHON%" -I -B -X utf8 -m opendirector.cli %*\n'
        assert '-I -B -X utf8 -m opendirector.cli' in wrapper
    else:
        launcher = cli_bin / 'opendirector'
        text = launcher.read_text(encoding='utf-8')
        assert '-I -B -m opendirector.cli' in text
        assert launcher.stat().st_mode & 0o111


def test_windows_launchers_include_git_bash_wrapper(tmp_path):
    cli_bin = tmp_path / '.opendirector-bin'
    cli_bin.mkdir()
    cli_transport._write_launchers(
        cli_bin, windows=True, executable=r'C:\Program Files\OpenDirector\python.exe')
    cmd_bytes = (cli_bin / 'opendirector.cmd').read_bytes()
    assert cmd_bytes.isascii()
    assert (cli_bin / 'opendirector.cmd').read_text(encoding='ascii') == (
        '@"%OPENDIRECTOR_CLI_PYTHON%" -I -B -X utf8 -m opendirector.cli %*\n')
    wrapper = (cli_bin / 'opendirector').read_text(encoding='utf-8')
    assert wrapper.startswith('#!/bin/sh\nexec ')
    assert "'C:/Program Files/OpenDirector/python.exe' -I -B -X utf8 -m opendirector.cli \"$@\"\n" in wrapper
    assert b'\r' not in (cli_bin / 'opendirector').read_bytes()
    if os.name != 'nt':
        assert (cli_bin / 'opendirector').stat().st_mode & 0o111


@pytest.mark.parametrize('windows,executable,expected', [
    (True, r'C:\用户\OpenDirector\python.exe',
     "'C:/用户/OpenDirector/python.exe' -I -B -X utf8 -m opendirector.cli \"$@\"\n"),
    (False, '/opt/用户/OpenDirector/python',
     "'/opt/用户/OpenDirector/python' -I -B -m opendirector.cli \"$@\"\n"),
])
def test_launchers_write_non_ascii_executable_paths_as_utf8(tmp_path, windows, executable, expected):
    cli_bin = tmp_path / '.opendirector-bin'
    cli_bin.mkdir()
    cli_transport._write_launchers(cli_bin, windows=windows, executable=executable)
    wrapper_bytes = (cli_bin / 'opendirector').read_bytes()
    wrapper = wrapper_bytes.decode('utf-8')
    assert expected in wrapper
    assert b'\r' not in wrapper_bytes
    if windows:
        cmd = (cli_bin / 'opendirector.cmd').read_bytes()
        assert cmd.isascii()
        assert b'@"%OPENDIRECTOR_CLI_PYTHON%" -I -B -X utf8 -m opendirector.cli %*' in cmd


def test_generated_launcher_ignores_shadowing_typer(tmp_path):
    if not _cli_imports_isolated():
        pytest.skip('opendirector.cli is not installed for isolated Python startup')
    work = tmp_path / 'work'
    work.mkdir()
    env = cli_transport.environment(work, 'socket')
    shadow = tmp_path / 'shadow'
    _shadow_typer(shadow)
    userbase = tmp_path / 'userbase'
    user_site = Path(subprocess.run(
        [sys.executable, '-c', 'import site; print(site.getusersitepackages())'],
        env={**os.environ, 'PYTHONUSERBASE': str(userbase)},
        check=True, capture_output=True, text=True,
    ).stdout.strip())
    _shadow_typer(user_site)
    child_env = dict(env)
    child_env.pop('PYTHONNOUSERSITE', None)
    child_env['PYTHONUSERBASE'] = str(userbase)
    paths = [str(shadow)]
    if child_env.get('PYTHONPATH'):
        paths.append(child_env['PYTHONPATH'])
    child_env['PYTHONPATH'] = os.pathsep.join(paths)
    cli_bin = work / '.opendirector-bin'
    prefix = ([os.environ['COMSPEC'], '/d', '/c', str(cli_bin / 'opendirector.cmd')]
              if os.name == 'nt' else [str(cli_bin / 'opendirector')])
    result = subprocess.run(
        [*prefix, '--help'], cwd=work, env=child_env,
        capture_output=True, text=True, encoding='utf-8', timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert 'Usage:' in result.stdout
