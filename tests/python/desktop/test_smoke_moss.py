import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from opendirector import local_download_sources

pytestmark = pytest.mark.cpu

SCRIPT = Path(__file__).resolve().parents[3] / 'apps/desktop/scripts/smoke_moss.py'


def load_smoke_moss():
    spec = importlib.util.spec_from_file_location('smoke_moss', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_deploy_writes_official_only_download_policy_before_startup(tmp_path, monkeypatch):
    module = load_smoke_moss()
    workspace = tmp_path / '工程 data'
    observed = []

    def exercise(captured, weights, received, expected_arch, browser_env):
        assert expected_arch == 'x64'
        assert os.environ['HOME'] == str(tmp_path)
        assert os.environ['OPENDIRECTOR_ROOT'] == str(captured)
        assert isinstance(browser_env, dict)
        policy_path = captured / '.opendirector' / 'local-inference' / 'download-sources.toml'
        assert policy_path.read_text(encoding='utf-8') == '[policy]\nmode = "official-only"\n'
        config_dir = local_download_sources.config_root()
        assert config_dir == (captured / '.opendirector' / 'local-inference').resolve()
        policy = local_download_sources.policy_for(config_dir)
        assert policy.mode == 'official-only'
        assert set(policy.mirrors) == set(local_download_sources.ORIGINS)
        assert all(mirrors == [] for mirrors in policy.mirrors.values())

        async def fail_probe(*args, **kwargs):
            raise AssertionError('mirror probe should not run')

        monkeypatch.setattr(local_download_sources, 'endpoint_probe', fail_probe)
        portable = local_download_sources.SourceRoute(
            config_dir, 'comfyui-portable', '/fixture', policy)
        assert asyncio.run(portable.select()) == local_download_sources.ORIGINS['comfyui-portable']
        huggingface = local_download_sources.SourceRoute(config_dir, 'huggingface', '/fixture', policy)
        assert huggingface.override == os.environ['HF_ENDPOINT']
        assert asyncio.run(huggingface.select()) == os.environ['HF_ENDPOINT']
        observed.append(policy_path)

    monkeypatch.setattr(module, 'exercise', exercise)
    module.deploy(tmp_path, tmp_path / 'OpenDirector.exe', 'x64')
    assert observed == [workspace / '.opendirector' / 'local-inference' / 'download-sources.toml']


def test_cleanup_permission_error_does_not_mask_deploy_timeout(tmp_path, monkeypatch):
    module = load_smoke_moss()
    modes = []
    steps = []

    class FailingCleanup:
        def __init__(self, *, ignore_cleanup_errors=False):
            modes.append(ignore_cleanup_errors)

        def __enter__(self):
            return str(tmp_path)

        def __exit__(self, exc_type, exc, tb):
            if not modes[-1]:
                raise PermissionError(32, 'The process cannot access the file')

    def quit_install(root):
        steps.append('quit')

    def timeout_deploy(root, desktop, expected_arch):
        assert expected_arch == 'x64'
        steps.append('deploy')
        raise subprocess.TimeoutExpired(['node', 'smoke-moss.mjs'], 960)

    monkeypatch.setattr(module, 'TemporaryDirectory', FailingCleanup)
    monkeypatch.setattr(module, 'quit_during_install', quit_install)
    monkeypatch.setattr(module, 'deploy', timeout_deploy)
    with pytest.raises(subprocess.TimeoutExpired):
        module.main(Path('/desktop'), 'x64')
    assert modes == [True, True]
    assert steps == ['quit', 'deploy']


def test_exercise_timeout_prints_download_diagnostics(tmp_path, monkeypatch, capsys):
    module = load_smoke_moss()
    workspace = tmp_path / '工程 data'
    workspace.mkdir()
    layout = SimpleNamespace(
        root=workspace.resolve() / '.opendirector' / 'local-inference' / 'local-moss-sft',
        source=tmp_path / 'missing-source',
        python=tmp_path / 'missing-python',
        state=tmp_path / 'state.json',
        models=(workspace.parent / 'weights' / 'hub').resolve(),
        portable=tmp_path / 'runtime' / 'portable-test',
        logs=tmp_path / 'logs',
    )
    transfer = SimpleNamespace(snapshot={
        'step': 'package',
        'phase': 'downloading_package',
        'artifact': 'ComfyUI_windows_portable_nvidia.7z',
        'sourceHost': 'gh-proxy.com',
        'completedBytes': 1_900_000_000,
        'totalBytes': 2_000_000_000,
        'sampledAt': 1_766_590_000_123,
    })
    installer = SimpleNamespace(layout=layout, transfer=transfer, source_host='')
    supervisor = SimpleNamespace(log_tail=lambda: 'supervisor log tail')
    manager = SimpleNamespace(installer=installer, supervisor=supervisor, start_timeout=120)
    engine = SimpleNamespace(manager=manager)
    app = SimpleNamespace(state=SimpleNamespace(
        local_engines=SimpleNamespace(resolve=lambda recipe_id: (engine, None))))

    def timeout(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs.get('timeout'))

    server = SimpleNamespace(should_exit=False, run=lambda **kwargs: None)
    monkeypatch.setenv('HF_ENDPOINT', 'http://127.0.0.1:9')
    monkeypatch.setattr(module, 'create_app', lambda: app)
    monkeypatch.setattr(module.uvicorn, 'Config', lambda app, **kwargs: app)
    monkeypatch.setattr(module.uvicorn, 'Server', lambda config: server)
    monkeypatch.setattr(module.subprocess, 'run', timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        module.exercise(workspace, (), [], 'x64', {})
    output = capsys.readouterr().out
    assert 'source=gh-proxy.com' in output
    assert 'artifact=ComfyUI_windows_portable_nvidia.7z' in output
    assert 'completed=1900000000' in output
    assert 'total=2000000000' in output
    assert 'lastProgressAt=1766590000123' in output
    assert 'supervisor log tail' in output


def test_failure_diagnostics_recovers_part_and_source_after_transfer_clear(tmp_path):
    module = load_smoke_moss()
    workspace = tmp_path / '工程 data'
    workspace.mkdir()
    root = workspace.resolve() / '.opendirector' / 'local-inference' / 'local-moss-sft'
    runtime = root / 'runtime'
    logs = root / 'logs'
    runtime.mkdir(parents=True)
    logs.mkdir(parents=True)
    part = runtime / 'ComfyUI_windows_portable_nvidia.7z.part'
    total = 4096
    with part.open('wb') as handle:
        handle.truncate(total)
    sidecar = part.with_name(part.name + '.json')
    sidecar.write_text(json.dumps({
        'size': total,
        'sha256': '0' * 64,
        'done': [[0, 0, 1023], [1, 1024, 2047], [2, 2048, 3071]],
    }), encoding='utf-8')
    stamp = 1_766_590_123
    os.utime(part, (stamp, stamp))
    os.utime(sidecar, (stamp, stamp))
    (logs / 'runtime.log').write_text('comfyui-portable · github.com\n', encoding='utf-8')
    state = root / 'state.json'
    state.write_text(json.dumps({'step': 'source'}), encoding='utf-8')
    layout = SimpleNamespace(
        root=root,
        source=root / 'runtime' / 'portable-test' / 'ComfyUI',
        python=root / 'runtime' / 'portable-test' / 'python_embeded' / 'python.exe',
        state=state,
        portable=runtime / 'portable-test',
        logs=logs,
    )
    installer = SimpleNamespace(layout=layout, transfer=None, source_host='')
    diagnostics = module.failure_diagnostics(installer)
    assert 'source=github.com' in diagnostics
    assert 'artifact=ComfyUI_windows_portable_nvidia.7z' in diagnostics
    assert 'completed=3072' in diagnostics
    assert f'total={total}' in diagnostics
    assert f'lastProgressAt={stamp * 1000}' in diagnostics


@pytest.mark.parametrize('state_text', ['[]', 'null'])
def test_failure_diagnostics_ignores_non_object_state(tmp_path, state_text):
    module = load_smoke_moss()
    workspace = tmp_path / '工程 data'
    workspace.mkdir()
    root = workspace.resolve() / '.opendirector' / 'local-inference' / 'local-moss-sft'
    state = root / 'state.json'
    state.parent.mkdir(parents=True)
    state.write_text(state_text, encoding='utf-8')
    layout = SimpleNamespace(
        root=root,
        source=root / 'runtime' / 'portable-test' / 'ComfyUI',
        python=root / 'runtime' / 'portable-test' / 'python_embeded' / 'python.exe',
        state=state,
        portable=root / 'runtime' / 'portable-test',
        logs=root / 'logs',
    )
    installer = SimpleNamespace(layout=layout, transfer=None, source_host='')
    diagnostics = module.failure_diagnostics(installer)
    assert diagnostics.startswith('Download diagnostics:')
    assert 'source= artifact= completed=None total=None lastProgressAt=None' in diagnostics


def test_exercise_timeout_preserves_original_error_when_diagnostics_fail(tmp_path, monkeypatch, capsys):
    module = load_smoke_moss()
    workspace = tmp_path / '工程 data'
    workspace.mkdir()
    layout = SimpleNamespace(
        root=workspace.resolve() / '.opendirector' / 'local-inference' / 'local-moss-sft',
        source=tmp_path / 'missing-source',
        python=tmp_path / 'missing-python',
        state=tmp_path / 'state.json',
        models=(workspace.parent / 'weights' / 'hub').resolve(),
        portable=tmp_path / 'runtime' / 'portable-test',
        logs=tmp_path / 'logs',
    )
    installer = SimpleNamespace(layout=layout, transfer=None, source_host='')
    supervisor = SimpleNamespace(log_tail=lambda: 'supervisor log tail')
    manager = SimpleNamespace(installer=installer, supervisor=supervisor, start_timeout=120)
    engine = SimpleNamespace(manager=manager)
    app = SimpleNamespace(state=SimpleNamespace(
        local_engines=SimpleNamespace(resolve=lambda recipe_id: (engine, None))))

    def timeout(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs.get('timeout'))

    def broken_diagnostics(installer):
        raise RuntimeError('diagnostics failed')

    server = SimpleNamespace(should_exit=False, run=lambda **kwargs: None)
    monkeypatch.setenv('HF_ENDPOINT', 'http://127.0.0.1:9')
    monkeypatch.setattr(module, 'create_app', lambda: app)
    monkeypatch.setattr(module.uvicorn, 'Config', lambda app, **kwargs: app)
    monkeypatch.setattr(module.uvicorn, 'Server', lambda config: server)
    monkeypatch.setattr(module.subprocess, 'run', timeout)
    monkeypatch.setattr(module, 'failure_diagnostics', broken_diagnostics)
    with pytest.raises(subprocess.TimeoutExpired):
        module.exercise(workspace, (), [], 'x64', {})
    output = capsys.readouterr().out
    assert 'Download diagnostics unavailable' in output
    assert 'supervisor log tail' in output


def test_exercise_preserves_official_only_download_policy(tmp_path, monkeypatch):
    module = load_smoke_moss()
    workspace = tmp_path / '工程 data'
    workspace.mkdir()
    policy_path = workspace / '.opendirector' / 'local-inference' / 'download-sources.toml'
    policy_path.parent.mkdir(parents=True)
    policy_path.write_text('[policy]\nmode = "official-only"\n', encoding='utf-8')
    layout = SimpleNamespace(
        root=workspace.resolve() / '.opendirector' / 'local-inference' / 'local-moss-sft',
        source=tmp_path / 'missing-source',
        python=tmp_path / 'missing-python',
        state=tmp_path / 'state.json',
        models=(workspace.parent / 'weights' / 'hub').resolve(),
        portable=tmp_path / 'runtime' / 'portable-test',
        logs=tmp_path / 'logs',
    )
    installer = SimpleNamespace(layout=layout, transfer=None, source_host='')
    supervisor = SimpleNamespace(log_tail=lambda: 'supervisor log tail')
    manager = SimpleNamespace(installer=installer, supervisor=supervisor, start_timeout=120)
    engine = SimpleNamespace(manager=manager)
    app = SimpleNamespace(state=SimpleNamespace(
        local_engines=SimpleNamespace(resolve=lambda recipe_id: (engine, None))))

    def timeout(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs.get('timeout'))

    server = SimpleNamespace(should_exit=False, run=lambda **kwargs: None)
    monkeypatch.setenv('HF_ENDPOINT', 'http://127.0.0.1:9')
    monkeypatch.setattr(module, 'create_app', lambda: app)
    monkeypatch.setattr(module.uvicorn, 'Config', lambda app, **kwargs: app)
    monkeypatch.setattr(module.uvicorn, 'Server', lambda config: server)
    monkeypatch.setattr(module.subprocess, 'run', timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        module.exercise(workspace, (), [], 'x64', {})
    assert policy_path.read_text(encoding='utf-8') == '[policy]\nmode = "official-only"\n'
    policy = local_download_sources.policy_for(layout.root.parent)
    assert policy.mode == 'official-only'
    assert all(mirrors == [] for mirrors in policy.mirrors.values())
