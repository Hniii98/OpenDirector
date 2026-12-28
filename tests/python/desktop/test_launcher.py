import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import sysconfig
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from opendirector import installation
from opendirector import launcher as launcher_module
from opendirector.agent import cli_transport
from opendirector.infrastructure.local_inference import LocalInferenceBackend

pytestmark = pytest.mark.cpu


# Launcher

# Verify launcher startup and port diagnostics.


def launcher():
    return launcher_module


def bound_port():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    return listener, listener.getsockname()[1]


def test_port_in_use_detects_a_bound_socket_and_its_release():
    check_port_in_use_detects_a_bound_socket_and_its_release()
    check_bound_port_names_the_switch_and_a_free_alternative()
    check_free_port_passes_without_raising()


def check_port_in_use_detects_a_bound_socket_and_its_release():
    module = launcher()
    listener, port = bound_port()
    try:
        assert module.port_in_use(port) is True
    finally:
        listener.close()
    assert module.port_in_use(port) is False


def check_bound_port_names_the_switch_and_a_free_alternative():
    module = launcher()
    listener, port = bound_port()
    try:
        try:
            module.require_free_port(port, "--port")
        except RuntimeError as error:
            message = str(error)
        else:
            raise AssertionError("a bound port must fail before spawning anything")
    finally:
        listener.close()
    assert f"端口 {port} 已被占用" in message
    assert "--port" in message
    assert str(module.suggested_port(port)) in message


def check_free_port_passes_without_raising():
    module = launcher()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    free = probe.getsockname()[1]
    probe.close()
    module.require_free_port(free, "--port")


def test_serve_keeps_running_after_reporting_ready(tmp_path_factory):
    for encoding, hint in [('cp1252', 'Ctrl+C to stop'), ('utf-8', 'Ctrl+C 退出')]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            check_serve_keeps_running_after_reporting_ready(tmp_path, monkeypatch, encoding, hint)


def check_serve_keeps_running_after_reporting_ready(tmp_path, monkeypatch, encoding, hint):
    module = launcher()
    (tmp_path / 'index.html').touch()
    process = Mock()
    process.poll.return_value = None
    healthy = MagicMock()
    healthy.__enter__.return_value = SimpleNamespace(status=200)
    opener = SimpleNamespace(open=Mock(return_value=healthy))
    wait = Mock(side_effect=KeyboardInterrupt)
    output = io.BytesIO()
    with io.TextIOWrapper(output, encoding=encoding) as stdout:
        monkeypatch.setattr(sys, 'stdout', stdout)
        monkeypatch.setattr(module, 'web_root', lambda: tmp_path)
        monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
        monkeypatch.setattr(module, 'require_free_port', lambda *_: None)
        monkeypatch.setattr(module.subprocess, 'Popen', Mock(return_value=process))
        monkeypatch.setattr(module.urllib.request, 'build_opener', lambda *_: opener)
        monkeypatch.setattr(module.time, 'sleep', wait)

        assert module.start() == 0
        assert f'OpenDirector: http://127.0.0.1:8000  ({hint})' in output.getvalue().decode(encoding)
        wait.assert_called_once()
        process.terminate.assert_called_once()


def test_api_starts_with_parent_pipe_open(tmp_path):
    env = {**os.environ, 'OPENDIRECTOR_ROOT': str(tmp_path),
           'OPENDIRECTOR_LOCAL_MODELS_ROOT': str(tmp_path / 'inference'),
           'OPENDIRECTOR_LOCAL_H3_ROOT': str(tmp_path / 'h3')}
    process = subprocess.Popen(
        [sys.executable, '-m', 'opendirector_api.server', '--port', '0', '--parent-control'],
        env=env, stdin=subprocess.PIPE,
    )
    try:
        discovery = tmp_path / '.opendirector' / 'server.json'
        deadline = time.monotonic() + 30
        while not discovery.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert discovery.is_file(), 'API must become ready while the parent pipe is open'
        url = json.loads(discovery.read_text(encoding='utf-8'))['url']
        request = urllib.request.Request(url + '/api/health', headers={'X-OpenDirector-Request': '1'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
            assert response.status == 200
        process.stdin.close()
        assert process.wait(timeout=25) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdin.close()


@pytest.mark.skipif(os.name != 'nt', reason='Windows console entry point')
def test_windows_serve_command(tmp_path):
    listener, port = bound_port()
    listener.close()
    url = f'http://127.0.0.1:{port}'
    cli = Path(sysconfig.get_path('scripts')) / 'opendirector.exe'
    env = {**os.environ, 'OPENDIRECTOR_ROOT': str(tmp_path / 'data'),
           'OPENDIRECTOR_LOCAL_MODELS_ROOT': str(tmp_path / 'inference'),
           'OPENDIRECTOR_LOCAL_H3_ROOT': str(tmp_path / 'h3')}
    log = tmp_path / 'serve.log'
    with log.open('wb') as output:
        process = subprocess.Popen([cli, 'serve', '--port', str(port)], env=env,
                                   stdout=output, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and process.poll() is None:
            if f'OpenDirector: {url}'.encode() in log.read_bytes():
                break
            time.sleep(.1)
        else:
            pytest.fail(log.read_bytes().decode(errors='replace') or 'CLI did not report readiness')
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for path in ('/api/health', '/'):
            request = urllib.request.Request(url + path, headers={'X-OpenDirector-Request': '1'})
            with opener.open(request, timeout=5) as response:
                assert response.status == 200
    finally:
        if process.poll() is None:
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], check=True)
        process.wait(timeout=10)


def _git_bash():
    candidates = []
    for variable in ('ProgramFiles', 'ProgramFiles(x86)'):
        root = os.environ.get(variable)
        if root:
            candidates.extend((Path(root) / 'Git/bin/bash.exe', Path(root) / 'Git/usr/bin/bash.exe'))
    local = os.environ.get('LOCALAPPDATA')
    if local:
        candidates.extend((Path(local) / 'Programs/Git/bin/bash.exe',
                           Path(local) / 'Programs/Git/usr/bin/bash.exe'))
    git = shutil.which('git')
    if git:
        root = Path(git).resolve().parent.parent
        candidates.extend((root / 'bin/bash.exe', root / 'usr/bin/bash.exe'))
    bash = shutil.which('bash')
    if bash and 'git' in str(bash).lower():
        candidates.append(Path(bash))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    pytest.fail('Git Bash executable was not found')


@pytest.mark.skipif(os.name != 'nt', reason='Windows turn launcher and Git Bash integration')
def test_windows_turn_launchers_use_non_ascii_python_under_normal_code_page(tmp_path, monkeypatch):
    venv = tmp_path / '用户 目录' / 'venv'
    subprocess.run(
        [sys.executable, '-m', 'venv', '--system-site-packages', '--without-pip', str(venv)],
        check=True, timeout=120,
    )
    python = venv / 'Scripts/python.exe'
    assert python.is_file()
    assert not str(python).isascii()
    work = tmp_path / '工作 目录'
    work.mkdir()
    monkeypatch.setattr(cli_transport.sys, 'executable', str(python))
    env = cli_transport.environment(work, 'socket')
    cli_bin = work / '.opendirector-bin'
    assert env['OPENDIRECTOR_CLI_PYTHON'] == str(python)
    assert env['PATH'].split(os.pathsep)[0] == str(cli_bin)
    cmd = cli_bin / 'opendirector.cmd'
    assert cmd.read_bytes().isascii()
    result = subprocess.run(
        [os.environ['COMSPEC'], '/d', '/c',
         str(Path('.opendirector-bin') / 'opendirector.cmd'), '--help'],
        cwd=work, env=env, capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert 'Usage:' in result.stdout
    result = subprocess.run(
        [str(_git_bash()), '-c', 'opendirector --help'],
        cwd=work, env=env, capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert 'Usage:' in result.stdout


@pytest.mark.skipif(os.name != 'posix', reason='POSIX CLI lifecycle and signal propagation')
@pytest.mark.parametrize('stop_signal', [signal.SIGINT, signal.SIGTERM, signal.SIGKILL] if os.name == 'posix' else [])
def test_cli_exit_and_abrupt_parent_death_release_api_port_and_runtime_lock(tmp_path, stop_signal):
    listener, port = bound_port()
    listener.close()
    runtime = tmp_path / 'inference'
    env = {**os.environ, 'OPENDIRECTOR_ROOT': str(tmp_path / 'data'),
           'OPENDIRECTOR_LOCAL_MODELS_ROOT': str(runtime),
           'OPENDIRECTOR_LOCAL_H3_ROOT': str(tmp_path / 'h3')}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    api_pid = None
    sentinel = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'], start_new_session=True)
    with (tmp_path / 'cli.log').open('w+') as log:
        process = subprocess.Popen([sys.executable, '-m', 'opendirector.cli', 'serve', '--port', str(port)],
                                   env=env, stdout=log, stderr=log, start_new_session=True)
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                assert process.poll() is None
                try:
                    request = urllib.request.Request(f'http://127.0.0.1:{port}/api/health', headers={'X-OpenDirector-Request': '1'})
                    with opener.open(request, timeout=.5) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(.05)
            else:
                raise AssertionError('CLI did not become ready')
            discovery = tmp_path / 'data' / '.opendirector' / 'server.json'
            server = json.loads(discovery.read_text())
            assert server['port'] == port
            child = server['pid']
            parent = subprocess.check_output(['ps', '-o', 'ppid=', '-p', str(child)], text=True)
            assert int(parent) == process.pid
            api_pid = child
            os.kill(process.pid, stop_signal)
            if stop_signal == signal.SIGINT:
                time.sleep(.05)
                try:
                    os.kill(process.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
            assert process.wait(timeout=15) == (-signal.SIGKILL if stop_signal == signal.SIGKILL else 0)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                observed = subprocess.run(['ps', '-o', 'stat=', '-p', str(api_pid)], capture_output=True, text=True).stdout.strip()
                if not observed or observed.startswith('Z'):
                    break
                time.sleep(.05)
            assert not observed or observed.startswith('Z'), observed
            assert not launcher_module.port_in_use(port)
            assert not discovery.exists()
            backend = LocalInferenceBackend(tmp_path)
            backend.root = runtime
            backend.state_file = runtime / 'local-models.json'
            backend.open()
            backend.lock.release()
            assert sentinel.poll() is None
        except BaseException:
            log.seek(0)
            print(log.read())
            raise
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if api_pid:
                try:
                    os.kill(api_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            sentinel.terminate()
            sentinel.wait()


# Installation

# Installed resources and writable project storage have distinct roots.


def test_desktop_workspace_preference_is_shared_and_pinned_until_restart(tmp_path, monkeypatch):
    monkeypatch.delenv('OPENDIRECTOR_ROOT', raising=False)
    monkeypatch.delenv('OPENDIRECTOR_DESKTOP_DATA', raising=False)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('APPDATA', str(tmp_path))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    from opendirector.local_download_sources import config_root
    monkeypatch.delenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', raising=False)
    custom = tmp_path / 'my videos'
    custom.mkdir()
    preference = installation.preference_directory() / 'project-location.json'
    preference.parent.mkdir(parents=True, exist_ok=True)
    preference.write_text(json.dumps({'initialize': str(custom)}), encoding='utf-8')
    assert installation.folders().active.workspace.path == custom.resolve()
    assert installation.data_root() == tmp_path.resolve() / '.opendirector'
    assert config_root() == custom.resolve() / '.opendirector' / 'local-inference'
    assert installation.legacy_workspace() is None
    preference.unlink()
    assert installation.folders().active.workspace.path == custom.resolve()
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path / 'isolated'))
    assert installation.data_root() == tmp_path.resolve() / 'isolated' / 'workspace'
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path))
    assert installation.data_root() == tmp_path.resolve()


def test_wheel_defaults_to_user_workspace_not_package(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_wheel_defaults_to_user_workspace_not_package(monkeypatch, tmp_path)
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_explicit_workspace_does_not_replace_application_resources(monkeypatch, tmp_path)


def check_wheel_defaults_to_user_workspace_not_package(monkeypatch, tmp_path):
    monkeypatch.delenv('OPENDIRECTOR_ROOT', raising=False)
    monkeypatch.setattr(installation, 'SOURCE_ROOT', None)
    monkeypatch.setattr(installation.Path, 'home', lambda: tmp_path)
    assert installation.data_root() == tmp_path / '.opendirector'
    assert installation.web_root() == installation.BUNDLED / 'web'
    assert installation.builtin_skills() == installation.BUNDLED / 'skills'


def check_explicit_workspace_does_not_replace_application_resources(monkeypatch, tmp_path):
    source = tmp_path / 'source'
    monkeypatch.setattr(installation, 'SOURCE_ROOT', source)
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'data'))
    assert installation.data_root() == tmp_path / 'data'
    assert installation.web_root() == source / 'dist'
    assert installation.builtin_skills() == source / 'packages/agent/skills'


def test_default_timeline_font_is_readonly_installation_resource(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_default_timeline_font_is_readonly_installation_resource(monkeypatch, tmp_path)
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_default_timeline_font_uses_wheel_web_resources(monkeypatch, tmp_path)


def check_default_timeline_font_is_readonly_installation_resource(monkeypatch, tmp_path):
    import json
    from hashlib import sha256

    from opendirector.media.fonts import inspect_font, require_font_characters
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    path = installation.default_timeline_font()
    resources = (installation.SOURCE_ROOT / 'apps/web/public' if installation.SOURCE_ROOT is not None
                 else installation.BUNDLED / 'web')
    assert path.parent == resources / 'fonts'
    manifest = json.loads((path.parent / 'manifest.json').read_text(encoding='utf-8'))
    fingerprint = 'sha256:' + sha256(path.read_bytes()).hexdigest()
    assert manifest['fingerprint'] == fingerprint
    assert manifest['version'] == '2.004'
    assert inspect_font(path).mimeType == 'font/otf'
    require_font_characters(path, fingerprint, '中文 English 123，。\n字幕')
    assert not (tmp_path / 'workspace').exists()


def check_default_timeline_font_uses_wheel_web_resources(monkeypatch, tmp_path):
    import shutil
    from pathlib import Path
    source = Path(__file__).resolve().parents[3] / 'apps/web/public/fonts'
    shutil.copytree(source, tmp_path / 'web/fonts')
    monkeypatch.setattr(installation, 'SOURCE_ROOT', None)
    monkeypatch.setattr(installation, 'BUNDLED', tmp_path)
    path = installation.default_timeline_font()
    assert path == tmp_path / 'web/fonts/NotoSansCJKsc-Regular.otf'
    assert path.is_file()
    assert (path.parent / 'LICENSE.txt').is_file()


def test_production_server_serves_packaged_fonts_without_exposing_other_files(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_production_server_serves_packaged_fonts_without_exposing_other_files(monkeypatch, tmp_path)
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_packaged_web_and_motion_render_routes_serve_upstream_threejs_license(monkeypatch, tmp_path)


def check_production_server_serves_packaged_fonts_without_exposing_other_files(monkeypatch, tmp_path):
    """Missing /fonts mount broke default text only after an installed build."""
    import os
    import shutil
    from hashlib import sha256
    from pathlib import Path

    from fastapi.testclient import TestClient
    from opendirector.infrastructure.local_projects import LocalProjects
    from opendirector_api.main import create_app
    from process_helpers import directory_link
    bundled = tmp_path / '_bundled'
    web = bundled / 'web'
    shutil.copytree(Path(__file__).resolve().parents[3] / 'apps/web/public/fonts', web / 'fonts')
    (web / 'assets').mkdir()
    (web / 'assets/app.js').write_text('export {};', encoding='utf-8')
    (web / 'index.html').write_text('<html>App</html>', encoding='utf-8')
    (web / 'private.txt').write_text('not public', encoding='utf-8')
    if os.name == 'nt':
        directory_link(web / 'fonts/escape', web)
        escape_path = '/fonts/escape/private.txt'
    else:
        (web / 'fonts/escape.txt').symlink_to(web / 'private.txt')
        escape_path = '/fonts/escape.txt'
    monkeypatch.setattr(installation, 'SOURCE_ROOT', None)
    monkeypatch.setattr(installation, 'BUNDLED', bundled)
    client = TestClient(create_app(LocalProjects(tmp_path / 'data')))
    manifest = client.get('/fonts/manifest.json')
    assert manifest.status_code == 200
    font = client.get('/fonts/NotoSansCJKsc-Regular.otf')
    assert font.status_code == 200
    assert 'sha256:' + sha256(font.content).hexdigest() == manifest.json()['fingerprint']
    assert 'SIL OPEN FONT LICENSE' in client.get('/fonts/LICENSE.txt').text
    for path in ('/fonts/%2e%2e/private.txt', escape_path, '/private.txt', '/fonts/missing.otf'):
        assert client.get(path).status_code == 404
    assert client.post('/fonts/manifest.json').status_code == 405
    assert client.get('/assets/app.js').status_code == 200
    assert client.get('/ai-canvas/test').text == '<html>App</html>'
    assert client.get('/api/creation/projects', headers={'X-OpenDirector-Request': '1'}).status_code == 200


def check_packaged_web_and_motion_render_routes_serve_upstream_threejs_license(monkeypatch, tmp_path):
    import shutil
    from pathlib import Path

    from fastapi.testclient import TestClient
    from opendirector.infrastructure.local_projects import LocalProjects
    from opendirector_api.main import create_app

    repo_root = Path(__file__).resolve().parents[3]
    upstream_license = repo_root / 'node_modules/three/LICENSE'
    assert upstream_license.is_file()
    upstream_text = upstream_license.read_text(encoding='utf-8')
    assert 'three.js authors' in upstream_text

    bundled = tmp_path / '_bundled'
    web = bundled / 'web'
    shutil.copytree(repo_root / 'apps/web/public/fonts', web / 'fonts')
    motion_dir = web / 'assets/motion-templates'
    motion_dir.mkdir(parents=True)
    (motion_dir / 'three.min.js').write_text('/*! For license information please see LICENSE */\nwindow.THREE={};', encoding='utf-8')
    shutil.copy2(upstream_license, motion_dir / 'LICENSE')
    (web / 'index.html').write_text('<html>App</html>', encoding='utf-8')

    monkeypatch.setattr(installation, 'SOURCE_ROOT', None)
    monkeypatch.setattr(installation, 'BUNDLED', bundled)
    client = TestClient(create_app(LocalProjects(tmp_path / 'data')))

    web_bundle = client.get('/assets/motion-templates/three.min.js')
    assert web_bundle.status_code == 200
    assert 'For license information please see LICENSE' in web_bundle.text

    web_license = client.get('/assets/motion-templates/LICENSE')
    assert web_license.status_code == 200
    assert web_license.text == upstream_text

    render_license = client.get('/api/creation/motion/render-assets/LICENSE', headers={'X-OpenDirector-Request': '1'})
    assert render_license.status_code == 200
    assert render_license.text == upstream_text


def test_child_inherits_resolved_folders_even_if_preferences_change(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', 'data')
    monkeypatch.setenv('HF_HOME', 'models')
    monkeypatch.delenv('HF_HUB_CACHE', raising=False)
    startup = installation.folders()
    workspace = tmp_path.resolve() / 'data'
    workspace.mkdir()
    startup.file('HF_HOME').write_text(json.dumps({'root': str(workspace)}))
    result = subprocess.check_output([sys.executable, '-c', """
import json, sys
from opendirector.installation import initialize_folders, data_root
from opendirector.local_model_paths import huggingface_paths
s = initialize_folders(sys.argv[1])
print(json.dumps([str(data_root()), str(huggingface_paths()[1]), s.active.home.source, str(s.pending().home.path)]))
""", startup.serialize()], cwd=workspace, text=True,
        env={**os.environ, 'PYTHONPATH': str(Path(installation.__file__).parents[1])})
    assert json.loads(result) == [str(workspace), str(tmp_path.resolve() / 'models/hub'), 'HF_HOME', str(workspace)]
