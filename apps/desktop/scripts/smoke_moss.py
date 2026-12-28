"""Exercise the installed deployment API with miniature weights and simulated GPU and real CPU ComfyUI."""
from contextlib import suppress
import hashlib
import json
import os
import sys
import time
from tempfile import TemporaryDirectory
import socket
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread, Timer
from unittest.mock import patch

import httpx
import uvicorn
from fastapi.testclient import TestClient
from filelock import FileLock, Timeout

from opendirector import installation, local_hardware
from opendirector.local_comfyui import catalog
from opendirector.local_comfyui.errors import ComfyUIError
from opendirector.local_comfyui.models import moss
from opendirector.local_comfyui.image_runtime import MossManager
from opendirector.workspace_directories import ensure_private
from opendirector_api.main import create_app


def configure_download_sources(workspace: Path) -> Path:
    directory = ensure_private(workspace / '.opendirector' / 'local-inference')
    path = directory / 'download-sources.toml'
    path.write_text('[policy]\nmode = "official-only"\n', encoding='utf-8')
    return path


def _part_diagnostics(directory: Path) -> dict:
    try:
        parts = [path for path in directory.glob('*.part') if path.is_file()]
    except OSError:
        return {}
    if not parts:
        return {}
    try:
        part = max(parts, key=lambda path: path.stat().st_mtime_ns)
    except OSError:
        return {}
    sidecar = part.with_name(part.name + '.json')
    meta = {}
    try:
        meta = json.loads(sidecar.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        meta = {}
    completed = 0
    done = meta.get('done') if isinstance(meta, dict) else None
    if isinstance(done, list):
        for item in done:
            if (isinstance(item, list) and len(item) == 3
                    and all(type(value) is int for value in item) and item[2] >= item[1]):
                completed += item[2] - item[1] + 1
    size = meta.get('size') if isinstance(meta, dict) else None
    try:
        total = size if type(size) is int else part.stat().st_size
        mtime = part.stat().st_mtime
        if sidecar.exists():
            mtime = max(mtime, sidecar.stat().st_mtime)
    except OSError:
        total, mtime = size if type(size) is int else None, None
    return {'artifact': part.name.removesuffix('.part'), 'completed': completed,
            'total': total, 'sampledAt': round(mtime * 1000) if mtime is not None else None}


def _runtime_source(directory: Path) -> str:
    try:
        with (directory / 'runtime.log').open('rb') as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 65536))
            text = stream.read().decode('utf-8', errors='replace')
    except OSError:
        return ''
    source = ''
    for line in text.splitlines():
        _, separator, host = line.rpartition(' · ')
        host = host.strip()
        if separator and host and all(char.isalnum() or char in '.:-' for char in host):
            source = host
    return source


def failure_diagnostics(installer) -> str:
    try:
        layout = installer.layout
        transfer = installer.transfer
        snapshot = (transfer.snapshot if transfer else None) or {}
        part = _part_diagnostics(layout.portable.parent)
        try:
            state = json.loads(layout.state.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        source = (snapshot.get('sourceHost') or installer.source_host
                  or _runtime_source(layout.logs) or state.get('sourceHost') or '')
        artifact = snapshot.get('artifact') or part.get('artifact') or state.get('artifact') or ''
        completed = snapshot.get('completedBytes')
        if completed is None:
            completed = part.get('completed')
        if completed is None:
            completed = state.get('downloaded')
        total = snapshot.get('totalBytes')
        if total is None:
            total = part.get('total')
        if total is None:
            total = state.get('total')
        sampled = snapshot.get('sampledAt')
        if sampled is None:
            sampled = part.get('sampledAt')
        if sampled is None:
            sampled = state.get('sampledAt') or state.get('lastProgressAt')
        return (f'Download diagnostics: source={source} artifact={artifact} '
                f'completed={completed} total={total} lastProgressAt={sampled}')
    except Exception as error:
        return f'Download diagnostics unavailable: {type(error).__name__}'


def _isolated_env(root: Path, workspace: Path) -> dict[str, str]:
    return {
        'HOME': str(root),
        'USERPROFILE': str(root),
        'LOCALAPPDATA': str(root / 'localappdata'),
        'APPDATA': str(root / 'appdata'),
        'XDG_CONFIG_HOME': str(root / 'xdg-config'),
        'XDG_CACHE_HOME': str(root / 'xdg-cache'),
        'OPENDIRECTOR_DESKTOP_DATA': str(root),
        'OPENDIRECTOR_ROOT': str(workspace),
        'HF_HOME': str(root / 'weights'),
        'HF_HUB_CACHE': str(root / 'weights' / 'hub'),
    }


def deploy(root: Path, desktop: Path, expected_arch: str):
    files = {item.path: item.path.encode() for item in moss.ARTIFACTS}
    artifacts = tuple(catalog.Artifact(name, len(data), hashlib.sha256(data).hexdigest())
                      for name, data in files.items())
    received = []

    class FixtureServer(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/v1/models':
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"object":"list","data":[{"id":"smoke-chat","object":"model"}]}')
                return
            path = self.path.partition('/resolve/' + moss.REVISION + '/')[2]
            if self.path.startswith('/lvladikov/MOSS-SFT-Distill-4step-LoRA/resolve/') and self.path.endswith('/' + moss.LORA.filename):
                path = moss.LORA.path
            data = files.get(path)
            probe = self.headers.get('Range') == 'bytes=0-0'
            if not data or not probe and self.headers.get('Range') != f'bytes=0-{len(data)-1}':
                self.send_error(404)
                return
            size = len(data)
            if probe:
                data = data[:1]
            self.send_response(206)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Content-Range', f'bytes 0-{len(data)-1}/{size}')
            self.end_headers()
            if not probe:
                received.append(path)
            self.wfile.write(data)

    gpu = local_hardware.NvidiaGpu(uuid='GPU-smoke', name='NVIDIA', vram_mb=24576, driver='580.0')
    workspace = root / '工程 data'
    configure_download_sources(workspace)
    browser_env = os.environ.copy()
    with ThreadingHTTPServer(('127.0.0.1', 0), FixtureServer) as server, patch.dict(
        os.environ,
        {
            **_isolated_env(root, workspace),
            'OPENDIRECTOR_DESKTOP_EXECUTABLE': str(desktop),
            'OPENDIRECTOR_LOCAL_MOSS_ARGS': '--cpu',
            'HF_ENDPOINT': f'http://127.0.0.1:{server.server_port}',
        },
    ), patch.object(installation, '_host_folders', None), patch.object(MossManager, 'check_cuda'), patch.object(local_hardware, 'nvidia_gpus', return_value=(gpu,)), patch.multiple(moss, ARTIFACTS=artifacts, LORA=artifacts[-1]):
        for key in ('OPENDIRECTOR_LOCAL_MODELS_ROOT', 'OPENDIRECTOR_LOCAL_H3_ROOT', 'OPENDIRECTOR_PROJECT_HOME'):
            os.environ.pop(key, None)
        installation.startup_choice.cache_clear()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            exercise(workspace, artifacts, received, expected_arch, browser_env)
        finally:
            installation.startup_choice.cache_clear()
            server.shutdown()
            thread.join()


def exercise(workspace, weights, received, expected_arch, browser_env):
    url = '/api/local-models/recipes/' + moss.RECIPE_ID
    headers = {'X-OpenDirector-Request': '1'}
    app = create_app()
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        base = f'http://127.0.0.1:{listener.getsockname()[1]}'
        engine, _ = app.state.local_engines.resolve(moss.RECIPE_ID)
        installer = engine.manager.installer
        layout = installer.layout
        assert layout.root == workspace.resolve() / '.opendirector/local-inference/local-moss-sft'
        expected_models = (workspace.parent / 'weights' / 'hub').resolve()
        assert layout.models.resolve() == expected_models, (layout.models, expected_models)
        assert not layout.source.exists() and not layout.python.exists()
        server = uvicorn.Server(uvicorn.Config(app, log_level='warning', timeout_graceful_shutdown=15))
        thread = Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            setup_seconds = 900
            launch_seconds = engine.manager.start_timeout + 30
            print(f'MOSS smoke: portable from GitHub, setup {setup_seconds}s, launch {launch_seconds}s', flush=True)
            subprocess.run(['node', Path(__file__).with_name('smoke-moss.mjs'), base,
                            os.environ['HF_ENDPOINT'] + '/v1', str(setup_seconds), str(launch_seconds)],
                           env=browser_env, check=True, timeout=setup_seconds + launch_seconds + 60)
            record = httpx.get(base + url, headers=headers).raise_for_status().json()['deployment']
            supervisor = engine.manager.supervisor
            port = supervisor.running().port
            nodes = httpx.get(f'http://127.0.0.1:{port}/object_info', timeout=60).raise_for_status().json()
            for family in ('moss_image', 'minimax_h3'):
                assert any(family in node.get('python_module', '') for node in nodes.values()), family
            stopped = httpx.post(base + url + '/actions', headers=headers, timeout=60,
                                 json={'deploymentId': moss.RECIPE_ID, 'action': 'stop'}).raise_for_status()
            assert stopped.json()['deployment']['state'] == 'stopped'
            supervisor.require_stopped()
        except Exception:
            try:
                print(failure_diagnostics(installer))
            except Exception:
                print('Download diagnostics unavailable')
            try:
                print(engine.manager.supervisor.log_tail())
            except Exception:
                pass
            raise
        finally:
            server.should_exit = True
            thread.join(60)
            if thread.is_alive():
                raise RuntimeError('The first desktop API did not shut down before the restart test')
        assert record['state'] == 'ready' and record['configId'] and record['accelerated'], record
        assert catalog.windows_arch(local_hardware.host().arch) == expected_arch, (local_hardware.host(), expected_arch)
        subprocess.run([layout.python, '-s', '-X', 'utf8', '-c', '''
import ctypes, struct, sys, torch, torchvision, torchaudio
from pathlib import Path
def pe_machine(path):
    data = Path(path).read_bytes()
    offset = struct.unpack_from('<I', data, 0x3C)[0]
    return struct.unpack_from('<H', data, offset + 4)[0]
is_arm64 = sys.argv[1] == 'arm64'
expected_machine = 0xAA64 if is_arm64 else 0x8664
assert pe_machine(sys.executable) == expected_machine, hex(pe_machine(sys.executable))
libraries = ('msvcp140.dll', 'msvcp140_atomic_wait.dll', 'vcruntime140_threads.dll')
if is_arm64:
    libraries += ('vcomp140.dll',)
for dll in libraries:
    name = ctypes.create_unicode_buffer(32768)
    handle = ctypes.c_void_p(ctypes.WinDLL(dll)._handle)
    assert ctypes.windll.kernel32.GetModuleFileNameW(handle, name, len(name))
    loaded = Path(name.value)
    assert loaded.samefile(Path(sys.executable).with_name(dll)), name.value
    assert pe_machine(loaded) == expected_machine, (dll, hex(pe_machine(loaded)))
    print('App-local runtime:', dll)
print(sys.version, torch.__version__, torch.version.cuda)
expected_python, expected_cuda = ((3, 14), '13.4') if is_arm64 else ((3, 13), '13.0')
assert sys.version_info[:2] == expected_python and torch.version.cuda == expected_cuda
''', expected_arch], check=True)
        assert sorted(received) == sorted(item.path for item in weights), received
        assert all((layout.models / item.path).read_bytes() == item.path.encode() for item in weights)
        print('MOSS fresh deployment reached ready with installed packages and verified fixture weights')

    with TestClient(create_app(), headers=headers) as client:
        command = {'action': 'start', 'deploymentId': moss.RECIPE_ID, 'accelerated': True}
        restarted = client.post(url + '/actions', json=command).raise_for_status().json()['deployment']
        assert restarted['state'] == 'ready' and restarted['configId'] == record['configId'], restarted
        assert len(received) == len(weights)
        stopped = client.post(url + '/actions', json={'deploymentId': moss.RECIPE_ID, 'action': 'stop'}).raise_for_status()
        assert stopped.json()['deployment']['state'] == 'stopped'
        supervisor.require_stopped()
        print('MOSS restart retained the connection and reused weights')


def stalled_app(**kwargs):
    app = create_app(**kwargs)
    engine, _ = app.state.local_engines.resolve(moss.RECIPE_ID)
    installer = engine.manager.installer
    opened = Event()
    installer.on_output = lambda line: opened.set() if line == 'holding' else None

    def stall(**kwargs):
        child = "import time; f = open('probe.part', 'x'); print('holding', flush=True); time.sleep(60)"
        try:
            installer._run([sys.executable, '-I', '-B', '-c', child])
        except ComfyUIError:
            if not installer.cancel.is_set():
                raise
            Path('probe.part').rename('released.part')

    installer.ensure_runtime = stall
    engine.install_framework(engine.framework_id)
    assert opened.wait(15)
    return app


def quit_during_install(root: Path):
    workspace = root / 'workspace'
    env = {k: v for k, v in os.environ.items() if not k.startswith('OPENDIRECTOR_')}
    env.update(_isolated_env(root, workspace))
    lock = FileLock(workspace / '.opendirector/local-inference/manager.lock', timeout=0)
    for mode in ('stall', 'relaunch'):
        command = [sys.executable, '-I', '-B', '-X', 'utf8', __file__, '--host', mode]
        with subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, encoding='utf-8') as host:
            timeout = Timer(120, host.kill)
            timeout.start()
            try:
                host.stdin.write('{"type":"initialize","version":1,"port":0}\n')
                host.stdin.flush()
                assert json.loads(host.stdout.readline())['type'] == 'starting'
                ready = json.loads(host.stdout.readline())
                assert ready['type'] == 'ready' and Path(ready['workspace']) == workspace, ready
                with suppress(Timeout), lock:
                    raise AssertionError('Desktop Host did not acquire manager.lock')
                if mode == 'stall':
                    assert (root / 'probe.part').is_file()
            finally:
                timeout.cancel()
                start = time.monotonic()
                try:
                    output, _ = host.communicate('{"type":"shutdown","requestId":1}\n', timeout=20)
                except subprocess.TimeoutExpired:
                    host.kill()
                    raise
                elapsed = time.monotonic() - start
        assert host.returncode == 0 and json.loads(output) == {'type': 'shutdown-complete'}, output
        assert elapsed < 20 and (root / 'released.part').is_file(), elapsed
        with lock:
            print(f'MOSS Host {mode} shutdown-complete in {elapsed:.3f}s, file and manager.lock released', flush=True)


def main(desktop: Path, expected_arch: str) -> None:
    with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        quit_during_install(Path(directory).resolve())
    with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        deploy(Path(directory).resolve(strict=True), desktop, expected_arch)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    if sys.argv[1] == '--host':
        from opendirector_api import desktop

        app_factory = stalled_app if sys.argv[2] == 'stall' else create_app
        with patch.object(desktop, 'runtime_check', return_value={}), patch.object(desktop, 'create_app', app_factory):
            desktop.main()
        sys.exit(0)
    expected_arch = sys.argv[2] if len(sys.argv) > 2 else catalog.windows_arch(local_hardware.host().arch)
    assert expected_arch in ('x64', 'arm64'), expected_arch
    assert catalog.windows_arch(local_hardware.host().arch) == expected_arch, (local_hardware.host(), expected_arch)
    main(Path(sys.argv[1]).resolve(strict=True), expected_arch)
