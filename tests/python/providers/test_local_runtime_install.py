import asyncio
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sys
import tomllib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from opendirector.domain.providers.local_models import load_catalog
from opendirector.domain.projects import ProjectError
from opendirector import local_download_sources as sources
from opendirector.infrastructure import download_sources as uv_sources, local_inference, local_model_worker
from opendirector.infrastructure.cuda_inference import CATALOG, CUDA_PROJECT


pytestmark = pytest.mark.cpu


@pytest.fixture(autouse=True)
def isolated_localappdata(tmp_path, isolate_host_runtime_env):
    isolate_host_runtime_env(tmp_path, models_root=tmp_path / 'models-root')


def test_runtime_lock_matches_manifest_and_pins_upstream_omni_with_matching_metal_artifacts():
    spec = load_catalog()['runtime']
    project = local_inference.RUNTIME_PROJECT
    for filename, field in [('pyproject.toml', 'projectSha256'), ('uv.lock', 'lockSha256')]:
        assert hashlib.sha256((project / filename).read_bytes()).hexdigest() == spec[field]
    lock = tomllib.loads((project / 'uv.lock').read_text())
    packages = {item['name']: item for item in lock['package']}
    for name, version in spec['versions'].items():
        assert packages[name]['version'] == version
    assert packages['vllm-omni']['source']['url'] == (
        'https://github.com/vllm-project/vllm-omni/archive/'
        'bd7b9d822abb74bca2c407d983368967762521e7.zip')
    assert packages['torch']['version'] == '2.16.0.dev20261130'
    assert packages['mlx']['version'] == '0.32.5'
    for name in ['torch', 'torchvision', 'torchaudio']:
        assert packages[name]['source']['url'].startswith('https://download-r2.pytorch.org/whl/nightly/cpu/')
        assert packages[name]['wheels'][0]['hash'].startswith('sha256:')
    assert all('git' not in item['source'] for item in lock['package'])
    for item in lock['package']:
        if item['source'].get('virtual') is not None:
            continue
        assert any(artifact.get('hash', '').startswith('sha256:')
                   for artifact in ([item['sdist']] if item.get('sdist') else []) + item.get('wheels', [])), item['name']


def backend_at(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    backend = local_inference.LocalInferenceBackend(tmp_path)
    monkeypatch.setattr(backend, 'device', lambda: {'supported': True})
    monkeypatch.setattr(backend, 'disk_space', lambda: {
        'runtimeFreeBytes': 20 * local_inference.GIB, 'weightsFreeBytes': 20 * local_inference.GIB})
    return backend


def test_existing_manifest_does_not_skip_frozen_sync_and_repairs_drift(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_existing_manifest_does_not_skip_frozen_sync_and_repairs_drift(tmp_path, monkeypatch)
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_failed_sync_never_writes_a_ready_manifest(tmp_path, monkeypatch)


def check_existing_manifest_does_not_skip_frozen_sync_and_repairs_drift(tmp_path, monkeypatch):
    backend = backend_at(tmp_path, monkeypatch)
    spec = load_catalog()['runtime']
    backend.runtime.mkdir()
    (backend.runtime / 'bin').mkdir()
    (backend.runtime / 'bin/python').touch()
    marker = backend.runtime / 'manifest.json'
    marker.write_text(json.dumps(spec))
    commands = []

    async def run(arguments, **options):
        commands.append((list(map(str, arguments)), options))

    monkeypatch.setattr(backend, '_run', run)
    asyncio.run(backend.prepare(spec))
    command, options = commands[0]
    assert command[1:6] == ['-I', '-B', '-m', 'uv', 'sync']
    assert '--frozen' in command and '--no-managed-python' in command
    assert options['env']['UV_PROJECT_ENVIRONMENT'] == str(backend.runtime)
    assert options['env']['UV_PYTHON_DOWNLOADS'] == 'never'
    assert options['env']['UV_CACHE_DIR'] == str(tmp_path / 'cache/uv')
    assert commands[-1][0][0] == str(backend.runtime / 'bin/python')
    assert json.loads(marker.read_text()) == spec


def test_corrupt_lock_is_rejected_before_any_installer_runs(tmp_path, monkeypatch):
    backend = backend_at(tmp_path / 'root', monkeypatch)
    project = tmp_path / 'tampered-project'
    project.mkdir()
    (project / 'pyproject.toml').write_bytes((local_inference.RUNTIME_PROJECT / 'pyproject.toml').read_bytes())
    (project / 'uv.lock').write_text('tampered')
    monkeypatch.setattr(local_inference, 'RUNTIME_PROJECT', project)

    async def forbidden(*_, **__):
        pytest.fail('Installer ran with a corrupt lock')

    monkeypatch.setattr(backend, '_run', forbidden)
    with pytest.raises(ProjectError) as failure:
        asyncio.run(backend.prepare(load_catalog()['runtime']))
    assert failure.value.code == 'local_model_runtime'


def check_failed_sync_never_writes_a_ready_manifest(tmp_path, monkeypatch):
    backend = backend_at(tmp_path, monkeypatch)

    async def failed(*_, **__):
        backend.runtime.mkdir()
        raise RuntimeError('Package artifact unavailable')

    monkeypatch.setattr(backend, '_run', failed)
    with pytest.raises(RuntimeError, match='artifact unavailable'):
        asyncio.run(backend.prepare(load_catalog()['runtime']))
    assert not (backend.runtime / 'manifest.json').exists()


def test_native_metal_abi_is_checked_before_readiness(tmp_path_factory):
    for package, built in [
        ('torch', '2.14.0'), ('torch', '2.16.0.dev20261130'),
        ('mlx', '0.32.4'), ('mlx', '0.32.5'),
    ]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            check_native_metal_abi_is_checked_before_readiness(tmp_path, monkeypatch, package, built)


def check_native_metal_abi_is_checked_before_readiness(tmp_path, monkeypatch, package, built):

    expected = {'torch': '2.16.0.dev20261130', 'mlx': '0.32.5'}
    paths = {'vllm_metal/pytorch_backend/_mps_ops.torch-version': 'torch',
             'vllm_metal/metal/_paged_ops.mlx-version': 'mlx'}
    for name, required in expected.items():
        (tmp_path / name).write_text((built if name == package else required) + '\n')
    monkeypatch.setattr(importlib.metadata, 'version', expected.__getitem__)
    class Metadata:
        def locate_file(self, name):
            return tmp_path / paths[name]
    monkeypatch.setattr(importlib.metadata, 'distribution', lambda _: Metadata())
    if built == expected[package]:
        local_model_worker.verify_runtime(expected)
    else:
        with pytest.raises(RuntimeError, match='native (MPS|MLX) extension'):
            local_model_worker.verify_runtime(expected)


def test_cuda_lock_matches_packaged_manifest() -> None:
    spec = CATALOG['runtime']
    for filename, field in [('pyproject.toml', 'projectSha256'), ('uv.lock', 'lockSha256')]:
        assert hashlib.sha256((CUDA_PROJECT / filename).read_bytes()).hexdigest() == spec[field]
    lock = tomllib.loads((CUDA_PROJECT / 'uv.lock').read_text())
    versions = {item['name']: item['version'] for item in lock['package']}
    assert 'vllm-metal' not in versions
    assert {'vllm', 'vllm-omni', 'torch', 'huggingface-hub'} <= spec['versions'].keys()
    for package, required in spec['versions'].items():
        assert versions[package] == required


def test_cuda_verification_rejects_unusable_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, 'version', lambda name: '1')
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False)))
    with pytest.raises(RuntimeError, match='CUDA'):
        local_model_worker.verify_runtime({'vllm': '1', 'torch': '1'})


def test_cold_breeze_cuda_warmup_budget():
    for recipe_id, override, seconds in [
        ('breeze-tts-2-cuda', None, 1800),
        ('breeze-tts-2-cuda', 5, 5),
        ('breeze-tts-2', None, 600),
        ('moss-image-sft-cuda-4step', None, 600),
    ]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            recipe = next(x for x in CATALOG['models'] + load_catalog()['models'] if x['id'] == recipe_id)
            deadline = Mock(wraps=asyncio.timeout)
            monkeypatch.setattr(asyncio, 'timeout', deadline)
            options = {} if override is None else {'timeout': override}
            with pytest.raises(ProjectError):
                asyncio.run(local_inference.LocalInferenceBackend.ready(None, SimpleNamespace(alive=False), recipe, **options))
            deadline.assert_called_once_with(seconds)


@pytest.mark.parametrize('failure', ['Failed to fetch', 'HTTP 404'])
def test_frozen_sync_only_reselects_after_explicit_retry(tmp_path, monkeypatch, failure):

    backend = backend_at(tmp_path, monkeypatch)
    (tmp_path / 'logs').mkdir()
    backend.runtime.mkdir()
    log = tmp_path / 'logs/runtime.log'
    config = tmp_path / 'download-sources.toml'
    config.write_text('[policy]\nmode="custom"\n[sources.pypi]\nmirrors=["https://mirror.test/packages/"]')
    project = local_inference.RUNTIME_PROJECT
    original = (project / 'uv.lock').read_text()
    attempts = []

    async def probe(client, url, timeout):
        assert url.startswith('https://mirror.test/packages/') and url.endswith('.whl')
        return 0.1

    async def run(args, **options):
        if 'sync' not in args:
            return
        directory = args[args.index('--project') + 1]
        assert '--frozen' in args
        attempts.append(directory)
        if '--offline' in args:
            with log.open('a') as output:
                output.write('Network connectivity is disabled')
            raise RuntimeError
        if directory != project:
            routed = (directory / 'uv.lock').read_text()
            assert routed != original
            assert routed.replace('https://mirror.test/packages/', sources.ORIGINS['pypi']) == original
            with log.open('a') as output:
                output.write(f'{failure} https://mirror.test/packages/missing.whl')
            raise RuntimeError

    monkeypatch.setattr(sources, 'probe', probe)
    monkeypatch.setattr(backend, '_run', run)
    with pytest.raises(RuntimeError):
        asyncio.run(backend.prepare(load_catalog()['runtime']))
    assert len(attempts) == 2 and attempts[0] == project
    assert not attempts[1].exists()
    assert (project / 'uv.lock').read_text() == original
    assert 'https://mirror.test/packages/' in sources.read_health(tmp_path / 'source-health.json')[0]
    attempts.clear()
    asyncio.run(backend.prepare(load_catalog()['runtime']))
    assert attempts == [project, project]


def test_official_or_invalid_config_never_probes(tmp_path_factory):
    for config in [
        '[policy]\nmode="official-only"', 'invalid', '[policy]\nmode="unknown"',
        '[sources.pypi]\nmirrors=["http://mirror.test/"]',
        '[sources.pypi]\nmirrors=["https://secret@mirror.test/"]',
        '[sources.pypi]\nmirrors=["https://mirror.test/../"]',
    ]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            check_official_or_invalid_config_never_probes(tmp_path, monkeypatch, config)


def check_official_or_invalid_config_never_probes(tmp_path, monkeypatch, config):

    (tmp_path / 'download-sources.toml').write_text(config)
    (tmp_path / 'logs').mkdir()
    calls = []

    async def run(directory, offline):
        calls.append(offline)
        assert directory == CUDA_PROJECT
        if offline:
            with (tmp_path / 'logs/runtime.log').open('a') as log:
                log.write('uv is set to offline mode')
            raise RuntimeError

    monkeypatch.setattr(sources, 'probe', lambda *_: pytest.fail('unexpected probe'))
    asyncio.run(uv_sources.sync_runtime(tmp_path, CUDA_PROJECT, run))
    assert calls == [True, False]
    assert 'secret' not in (tmp_path / 'logs/runtime.log').read_text()


def test_auto_selects_one_verified_wheel_mirror(tmp_path, monkeypatch):

    policy = sources.policy_for(tmp_path)
    origin = sources.ORIGINS['pypi']
    a, b, c = policy.mirrors['pypi']

    async def probe(client, url, timeout):
        assert timeout == 6
        return {a: None, b: .2, c: .1, origin: .15}[url.removesuffix('test.whl')]

    monkeypatch.setattr(sources, 'probe', probe)
    assert asyncio.run(sources.select_source('pypi', origin + 'test.whl', policy, {})) == c


def test_probe_rejects_redirect_and_html():
    import httpx

    def respond(request):
        assert request.headers['Range'] == 'bytes=0-3'
        assert 'Authorization' not in request.headers
        return {'/redirect': httpx.Response(302, headers={'Location': 'https://other.test/file'}),
                '/html': httpx.Response(200, content=b'<html>'),
                '/wheel': httpx.Response(206, content=b'PK\x03\x04')}[request.url.path]

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for path in ('redirect', 'html', 'wheel'):
                delay = await sources.probe(client, 'https://mirror.test/' + path, 1)
                assert (delay is not None) == (path == 'wheel')

    asyncio.run(check())


def test_torch_route_reused_offline_only_when_configured(tmp_path, monkeypatch):

    project = local_inference.RUNTIME_PROJECT
    mirror = sources.policy_for(tmp_path).mirrors['torch-mac'][0]
    path = tmp_path / 'source-health.json'
    seen = []

    async def run(directory, offline):
        assert offline
        seen.append(mirror in (directory / 'uv.lock').read_text())

    for last in [mirror, 'https://not-configured.test/']:
        sources.record_health(path, {}, {"torch-mac": last})
        asyncio.run(uv_sources.sync_runtime(tmp_path, project, run))
    assert seen == [True, False]


def test_github_archives_and_wheels_preserve_locked_hashes():

    content = (local_inference.RUNTIME_PROJECT / 'uv.lock').read_text()
    files = uv_sources.locked_files(content)
    assert len(files['github']) == 4
    assert sum(url.endswith('.zip') for url in files['github']) == 2
    prefix = 'https://proxy.example/github/'
    routed = uv_sources.routed_lock(content, files, {'github': prefix})
    assert all(url not in routed for url in files['github'])
    assert 'https://github.com/triton-lang/' in routed
    assert routed.replace(prefix, 'https://github.com/') == content


def test_explicit_hub_stays_selected_on_error(tmp_path_factory):
    for adapter in [True, False]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            check_explicit_hub_stays_selected_on_error(tmp_path, monkeypatch, adapter)


def check_explicit_hub_stays_selected_on_error(tmp_path, monkeypatch, adapter):
    monkeypatch.delenv('HF_HUB_OFFLINE', raising=False)
    backend = backend_at(tmp_path, monkeypatch)
    backend.python = Path(sys.executable)
    monkeypatch.setenv('HF_ENDPOINT', 'https://preferred.test/')
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'cache'))
    monkeypatch.setenv('HF_TOKEN', 'fixture')
    monkeypatch.setenv('HF_HUB_DISABLE_IMPLICIT_TOKEN', '0')
    monkeypatch.setattr(backend, 'cache', tmp_path / 'cache')
    (tmp_path / 'download-sources.toml').write_text(
        '[policy]\nmode="custom"\n[sources.huggingface]\nmirrors=["https://preferred.test","https://backup.test/"]')
    calls = []
    recipe = load_catalog()['models'][0]

    async def probe(client, name, endpoint, sample, timeout):
        pytest.fail('explicit endpoint must not trigger probing')

    async def worker(args, *, env, on_progress, log_id):
        endpoint = env['HF_ENDPOINT']
        calls.append(endpoint)
        if endpoint != 'https://huggingface.co':
            assert env['HF_HUB_DISABLE_IMPLICIT_TOKEN'] == '1' and 'HF_TOKEN' not in env
            on_progress({'sourceFailure': 503})
            raise RuntimeError
        assert env['HF_TOKEN'] == 'fixture'
        if not adapter:
            on_progress(dict(artifact=recipe['modelId'], snapshot='snapshot', revision=recipe['revision']))

    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    monkeypatch.setattr(backend, '_run', worker)
    events = []
    with pytest.raises(RuntimeError):
        if adapter:
            asyncio.run(backend.download_adapter(recipe, events.append))
        else:
            asyncio.run(backend.download(recipe, None, events.append))
    assert not any('sourceFailure' in event for event in events)
    assert calls == ['https://preferred.test']
    assert not sources.read_health(tmp_path / 'source-health.json')[0]


def test_hub_local_failure_does_not_trigger_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'cache'))
    backend = backend_at(tmp_path, monkeypatch)
    backend.python = Path(sys.executable)
    monkeypatch.setenv('HF_ENDPOINT', 'https://preferred.test')
    calls = []

    async def worker(args, *, env, on_progress, log_id):
        calls.append(env['HF_ENDPOINT'])
        on_progress({'errorCode': 'local_model_disk'})
        raise RuntimeError

    monkeypatch.setattr(backend, '_run', worker)
    with pytest.raises(RuntimeError):
        asyncio.run(backend.download_adapter(load_catalog()['models'][0], lambda _: None))
    assert calls == ['https://preferred.test']


@pytest.mark.parametrize(('name', 'mirror'), [
    ('python', 'https://cdn.npmmirror.com/binaries/python-build-standalone'),
    ('huggingface', 'https://hf-mirror.com'),
])
def test_default_runtime_mirror_stays_selected(tmp_path, monkeypatch, name, mirror):
    monkeypatch.delenv('HF_ENDPOINT', raising=False)
    monkeypatch.delenv('HF_HUB_OFFLINE', raising=False)

    async def probe(client, family, endpoint, sample, timeout):
        assert endpoint == mirror
        return .1

    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    route = sources.SourceRoute(tmp_path, name, '/file')
    assert asyncio.run(route.select()) == mirror
    route.failed()
    assert asyncio.run(route.select()) == mirror


def test_model_and_adapter_share_one_selection_per_session(tmp_path, monkeypatch):
    monkeypatch.delenv('HF_ENDPOINT', raising=False)
    monkeypatch.delenv('HF_HUB_OFFLINE', raising=False)
    probes = []

    async def probe(client, name, endpoint, sample, timeout):
        probes.append(sample)
        return .1

    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    for _ in range(2):
        with sources.download_session():
            for sample in ('/model', '/adapter'):
                route = sources.SourceRoute(tmp_path, 'huggingface', sample)
                assert asyncio.run(route.select()) == 'https://hf-mirror.com'
    assert probes == ['/model', '/model']


def test_hub_probe_checks_revision_and_payload():
    import httpx

    paths = []

    def respond(request):
        assert 'authorization' not in request.headers
        if request.url.host == 'hub.example' and request.url.path.startswith('/api/'):
            return httpx.Response(308, headers={'location': 'https://huggingface.co' + request.url.path})
        paths.append(request.url.path)
        if request.url.path.startswith('/api/'):
            return httpx.Response(200, json={'sha': 'pin', 'siblings': [{'rfilename': 'model.safetensors'}]})
        assert request.headers['range'] == 'bytes=0-3'
        return httpx.Response(206, content=b'data')

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for rev in ('wrong', 'pin'):
                tested = await sources.endpoint_probe(client, 'huggingface', 'https://hub.example', ('org/id', rev), 1)
                assert (tested is not None) == (rev == 'pin')

    asyncio.run(check())
    assert paths == ['/api/models/org/id/revision/wrong', '/api/models/org/id/revision/pin',
                     '/org/id/resolve/pin/model.safetensors']


def test_worker_refuses_mismatched_model_commit(monkeypatch):
    messages = []
    monkeypatch.setattr(local_model_worker, 'emit', lambda **value: messages.append(value))
    hub = SimpleNamespace(HfApi=lambda: SimpleNamespace(model_info=lambda *args, **kwargs: SimpleNamespace(sha='b' * 40)),
                          snapshot_download=None, try_to_load_from_cache=None)
    monkeypatch.setitem(sys.modules, 'huggingface_hub', hub)
    monkeypatch.setitem(sys.modules, 'tqdm.auto', SimpleNamespace(tqdm=object))
    with pytest.raises(ValueError, match='revision'):
        local_model_worker.hub_command(['download', 'org/model', 'a' * 40, '[]'])
    assert messages[-1] == {'sourceFailure': 0}


def test_windows_shared_routes_stop_on_failure_and_reuse(tmp_path_factory):
    for family in ['modelscope', 'huggingface']:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            check_windows_shared_routes_stop_on_failure_and_reuse(tmp_path, monkeypatch, family)


def check_windows_shared_routes_stop_on_failure_and_reuse(tmp_path, monkeypatch, family):
    from opendirector.local_comfyui import catalog, modelscope
    from opendirector.local_comfyui.errors import ComfyUIError
    from opendirector.local_comfyui.models.h3_lite import H3LiteInstaller
    from opendirector.local_comfyui.models.moss import MossInstaller

    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('HF_ENDPOINT', 'https://explicit.test')
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    (tmp_path / 'download-sources.toml').write_text(
        '[policy]\nmode="custom"\n[sources.modelscope]\nmirrors=["https://backup.test"]')
    installer = (MossInstaller if family == 'huggingface' else H3LiteInstaller)(tmp_path / 'windows')
    item = catalog.Artifact('model.bin', 3, hashlib.sha256(b'abc').hexdigest())
    monkeypatch.setattr(installer, 'model_files', lambda *args: [item])
    requests = []

    async def probe(*args):
        return .1

    def transfer(client, url, destination, **kwargs):
        requests.append(url)
        if len(requests) == 1:
            raise ComfyUIError('local_h3_download', path=item.path)
        destination.write_bytes(b'abc')
        return 'downloaded'

    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    monkeypatch.setattr(modelscope, 'download', transfer)
    with pytest.raises(ComfyUIError):
        installer.ensure_models()
    assert len(requests) == 1
    assert installer.ensure_models()[item.path] == 'downloaded'
    assert installer.ensure_models()[item.path] == 'reused'
    first = 'https://explicit.test' if family == 'huggingface' else 'https://backup.test'
    selected = installer.artifact_url(item).replace(sources.ORIGINS[family], first)
    assert requests == [selected, selected if family == 'huggingface' else installer.artifact_url(item)]


def test_windows_weights_probe_once_for_multiple_files(tmp_path, monkeypatch):
    from opendirector.local_comfyui import catalog, modelscope
    from opendirector.local_comfyui.models.h3_lite import H3LiteInstaller

    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    (tmp_path / 'download-sources.toml').write_text('[sources.modelscope]\nmirrors=["https://model.test"]')
    installer = H3LiteInstaller(tmp_path / 'windows')
    items = [catalog.Artifact(name, 3, hashlib.sha256(b'abc').hexdigest()) for name in ('a.bin', 'b.bin')]
    monkeypatch.setattr(installer, 'model_files', lambda *args: items)
    events = []

    async def probe(*args):
        events.append('probe')
        return .1

    def transfer(client, url, destination, **kwargs):
        assert url.startswith('https://model.test/')
        events.append(destination.name)
        destination.write_bytes(b'abc')
        return 'downloaded'

    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    monkeypatch.setattr(modelscope, 'download', transfer)
    installer.ensure_models()
    installer.ensure_models()
    assert events == ['probe', 'a.bin', 'b.bin']


def test_portable_rejects_corruption_and_retries_without_touching_weights(tmp_path, monkeypatch):
    import httpx
    from opendirector import local_hardware
    from opendirector.local_comfyui import catalog, installer as module
    from opendirector.local_comfyui.errors import ComfyUIError

    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('HF_HOME', str(tmp_path / 'weights'))
    monkeypatch.delenv('HF_HUB_CACHE', raising=False)
    from io import BytesIO
    from zipfile import ZipFile
    wheel = BytesIO()
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='AMD64', memory_bytes=64 << 30))
    libraries = ('msvcp140.dll', 'msvcp140_atomic_wait.dll', 'vcruntime140_threads.dll')
    with ZipFile(wheel, 'w') as archive:
        for name in (*libraries, 'vcomp140.dll', 'other.dll'):
            archive.writestr('msvc_runtime-14.51.36231.data/data/' + name, name.encode())
    runtime = wheel.getvalue()
    msvc_artifact = catalog.Artifact('runtime.whl', len(runtime), hashlib.sha256(runtime).hexdigest())
    extractor_artifact = catalog.Artifact('7zr.exe', 2, hashlib.sha256(b'MZ').hexdigest())
    portable_artifact = catalog.Artifact('runtime.7z', 4, hashlib.sha256(b'good').hexdigest())
    monkeypatch.setattr(catalog, 'runtime_artifacts',
                        lambda arch=None: (portable_artifact, extractor_artifact, msvc_artifact))
    requests = []

    async def probe(client, name, endpoint, sample, timeout):
        assert name == 'comfyui-portable' and sample == '/https://github.com/runtime.7z'
        return 0.1

    def serve(request):
        mirror = request.url.host == 'gh-proxy.com'
        data = b'MZ' if request.url.path.endswith('.exe') else (b'bad!' if mirror else b'good')
        if request.url.path.endswith('.whl'):
            data = runtime
        if request.headers['range'] == 'bytes=0-0':
            return httpx.Response(206, headers={'content-range': f'bytes 0-0/{len(data)}'}, content=data[:1])
        requests.append((request.url.host, request.url.path.split('/')[-1]))
        return httpx.Response(206, content=data)

    async def unavailable(*args):
        return None

    monkeypatch.setattr(sources, 'probe', unavailable)
    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        installer = module.ComfyUIInstaller(tmp_path / 'windows', client=client)
        layout = installer.layout
        layout.ensure()
        weight = layout.models / 'keep'
        weight.write_bytes(b'weight')
        incomplete = layout.root / 'runtime/venv/Scripts/python.exe'
        incomplete.parent.mkdir(parents=True)
        incomplete.touch()

        def run(args):
            if args[1] == 'x':
                assert args[-1].read_bytes() == b'good'
                folder = Path(args[-2][2:]) / 'ComfyUI_windows_portable'
                (folder / 'ComfyUI').mkdir(parents=True)
                (folder / 'ComfyUI/main.py').touch()
                (folder / 'ComfyUI/comfyui_version.py').write_text(f'__version__ = "{catalog.COMFYUI_VERSION}"')
                (folder / 'python_embeded').mkdir()
                (folder / 'python_embeded/python.exe').touch()
            else:
                assert args[0] == layout.python and args[0] != incomplete

        monkeypatch.setattr(installer, '_run', run)
        with pytest.raises(ComfyUIError) as error:
            installer.ensure_source()
        assert error.value.code == 'local_h3_integrity'
        assert not layout.portable.exists() and not installer.runtime_ready()
        assert requests == [('gh-proxy.com', '7zr.exe'), ('gh-proxy.com', 'runtime.7z')]
        assert installer.ensure_source() == catalog.COMFYUI_VERSION
        assert not installer.runtime_ready()
        installer.ensure_env()
        assert installer.runtime_ready()
        installer.ensure_source()
        assert requests[2:] == [('github.com', 'runtime.7z'), ('files.pythonhosted.org', 'runtime.whl')]
        assert {p.name: p.read_bytes() for p in layout.python.parent.glob('*.dll')} == {
            name: name.encode() for name in libraries}
        assert weight.read_bytes() == b'weight' and incomplete.exists()
        layout.python.with_name('msvcp140_atomic_wait.dll').unlink()
        assert not installer.runtime_ready()


def test_comfyui_runtime_selection_separates_windows_x64_and_arm64(tmp_path, monkeypatch):
    from opendirector import local_hardware
    from opendirector.local_comfyui import catalog, hardware, installer as module
    from opendirector.local_comfyui.models.h3_lite import H3LiteInstaller

    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'hub'))
    x64_bundle = catalog.runtime_artifacts('AMD64')
    arm64_bundle = catalog.runtime_artifacts('ARM64')
    assert x64_bundle == (catalog.PORTABLE_X64, catalog.EXTRACTOR, catalog.MSVC_X64)
    assert arm64_bundle == (catalog.PORTABLE_ARM64, catalog.EXTRACTOR, catalog.MSVC_ARM64)
    assert catalog.runtime_artifacts('aarch64') == arm64_bundle
    assert catalog.PORTABLE_ARM64.filename == 'ComfyUI_windows_portable_nvidia_arm64.7z'
    assert 'win_arm64.whl' in catalog.MSVC_ARM64.filename
    assert len(catalog.PORTABLE_ARM64.sha256) == 64 and len(catalog.MSVC_ARM64.sha256) == 64

    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='AMD64', memory_bytes=64 << 30))
    x64_dir = module.shared_runtime()
    x64_space = hardware.runtime_space(tmp_path / 'x64', False)
    assert x64_dir.name == f'comfyui-nvidia-{catalog.COMFYUI_VERSION}-{catalog.PORTABLE_X64.sha256[:12]}'
    assert x64_space['remainingDownloadBytes'] == sum(item.size for item in x64_bundle)

    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='ARM64', memory_bytes=64 << 30))
    arm64_dir = module.shared_runtime()
    arm64_space = hardware.runtime_space(tmp_path / 'arm64', False)
    assert arm64_dir.name == f'comfyui-nvidia-{catalog.COMFYUI_VERSION}-{catalog.PORTABLE_ARM64.sha256[:12]}'
    assert arm64_dir != x64_dir
    assert arm64_space['remainingDownloadBytes'] == sum(item.size for item in arm64_bundle)
    assert H3LiteInstaller().runtime_artifacts() == arm64_bundle

    legacy_root = tmp_path / 'legacy-h3'
    legacy_portable = legacy_root / 'runtime' / f'portable-{catalog.COMFYUI_VERSION}'
    legacy_portable.mkdir(parents=True)
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_H3_ROOT', str(legacy_root))
    assert H3LiteInstaller().layout.shared == arm64_dir
    assert legacy_portable.is_dir()
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='AMD64', memory_bytes=64 << 30))
    assert H3LiteInstaller().layout.shared is None


def test_windows_arm64_explicit_root_routes_to_shared_runtime_preserving_legacy_x64_tree(
    tmp_path, monkeypatch,
):
    from io import BytesIO
    import struct
    from zipfile import ZipFile
    from opendirector import local_hardware
    from opendirector.local_comfyui import catalog, installer as module, modelscope, supervisor as supervisor_module
    from opendirector.local_comfyui.models import h3_lite
    from opendirector.local_comfyui.models.h3_lite import H3LiteManager

    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'appdata'))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path / 'models-root'))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'hub'))
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='ARM64', memory_bytes=64 << 30))
    monkeypatch.setattr(local_hardware, 'disk_free_bytes', lambda _: 100 << 30)

    explicit_root = tmp_path / 'legacy-h3'
    legacy_portable = explicit_root / 'runtime' / f'portable-{catalog.COMFYUI_VERSION}'
    legacy_source = legacy_portable / 'ComfyUI'
    legacy_py_dir = legacy_portable / 'python_embeded'
    legacy_source.mkdir(parents=True)
    legacy_py_dir.mkdir(parents=True)
    pe = lambda machine: b'MZ' + b'\x00' * 58 + struct.pack('<I', 64) + b'PE\x00\x00' + struct.pack('<H', machine)
    pe_x64, pe_arm64 = pe(0x8664), pe(0xAA64)
    legacy_files = {
        legacy_source / 'main.py': b'legacy-main',
        legacy_source / 'comfyui_version.py': f'__version__ = "{catalog.COMFYUI_VERSION}"'.encode('utf-8'),
        legacy_py_dir / 'python.exe': pe_x64,
        legacy_portable / 'ready': b'ready',
        **{legacy_py_dir / name: pe_x64 for name in module.MSVC_LIBRARIES},
    }
    for path, content in legacy_files.items():
        path.write_bytes(content)

    weight_data = b'cached-weight'
    weight_item = catalog.Artifact(
        'diffusion_models/keep.safetensors', len(weight_data), hashlib.sha256(weight_data).hexdigest(),
    )
    weight_file = explicit_root / 'models' / weight_item.path
    weight_file.parent.mkdir(parents=True)
    weight_file.write_bytes(weight_data)

    expected_shared = module.shared_runtime()
    assert expected_shared.name == f'comfyui-nvidia-{catalog.COMFYUI_VERSION}-{catalog.PORTABLE_ARM64.sha256[:12]}'

    manager = H3LiteManager(explicit_root)
    cold_status = manager.status()
    assert cold_status['installed'] is False
    assert cold_status['env_ready'] is False
    assert manager.layout.shared == expected_shared
    assert manager.installer.env_ready() is False

    wheel = BytesIO()
    with ZipFile(wheel, 'w') as archive:
        for name in (*module.MSVC_LIBRARIES, 'vcomp140.dll'):
            archive.writestr('msvc_runtime-14.51.36231.data/data/' + name, pe_arm64)
    wheel_bytes = wheel.getvalue()
    downloads = []

    async def probe(*args):
        return 0.1

    def fake_download(client, url, target, *, size, sha256, progress=None, cancel=None):
        downloads.append(target.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(wheel_bytes if target.name.endswith('.whl') else b'stub')
        return 'downloaded'

    def fake_run(args, cwd=None):
        if len(args) > 1 and args[1] == 'x':
            folder = Path(args[-2][2:]) / 'ComfyUI_windows_portable'
            (folder / 'ComfyUI').mkdir(parents=True)
            (folder / 'ComfyUI/main.py').write_bytes(b'arm64-main')
            (folder / 'ComfyUI/comfyui_version.py').write_text(
                f'__version__ = "{catalog.COMFYUI_VERSION}"', encoding='utf-8',
            )
            (folder / 'python_embeded').mkdir()
            (folder / 'python_embeded/python.exe').write_bytes(pe_arm64)
        else:
            assert Path(args[0]) == expected_shared / f'portable-{catalog.COMFYUI_VERSION}' / 'python_embeded' / 'python.exe'

    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    monkeypatch.setattr(sources, 'probe', probe)
    monkeypatch.setattr(modelscope, 'download', fake_download)
    monkeypatch.setattr(h3_lite, 'CAPABILITIES', (catalog.Capability('t2v', (weight_item,)),))
    monkeypatch.setattr(h3_lite, 'CAPABILITY_IDS', ('t2v',))
    monkeypatch.setattr(h3_lite, 'DEFAULT_CAPABILITIES', ('t2v',))
    monkeypatch.setattr(h3_lite, 'COMMON_ARTIFACTS', ())
    monkeypatch.setattr(manager.installer, '_run', fake_run)
    monkeypatch.setattr(manager.installer, 'model_files', lambda *args, **kwargs: [weight_item])

    status = manager.installer.install(accept_license=True, capabilities=['t2v'])
    assert status.installed is True
    assert status.env_ready is True
    assert status.weights_ready is True
    assert downloads == [catalog.EXTRACTOR.filename, catalog.PORTABLE_ARM64.filename, catalog.MSVC_ARM64.filename]
    assert manager.layout.portable == expected_shared / f'portable-{catalog.COMFYUI_VERSION}'
    assert manager.layout.python.read_bytes() == pe_arm64
    openmp = manager.layout.python.with_name('vcomp140.dll')
    assert openmp.read_bytes() == pe_arm64
    for path, content in legacy_files.items():
        assert path.read_bytes() == content
    assert weight_file.read_bytes() == weight_data

    launched = []

    class FakeProcess:
        pid = 4242

        def poll(self):
            return None

    def fake_popen(args, **kwargs):
        launched.append(args)
        return FakeProcess()

    monkeypatch.setattr(local_hardware, 'nvidia_gpus', lambda: ())
    monkeypatch.setattr(supervisor_module.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(supervisor_module, '_guard_child', lambda _proc: None)
    monkeypatch.setattr(supervisor_module, '_port_available', lambda _port: True)
    monkeypatch.setattr(manager.supervisor, 'running', lambda: None)
    monkeypatch.setattr(manager.supervisor, 'healthy', lambda _port, timeout=2.0: True)
    monkeypatch.setattr(manager.supervisor, '_ours', lambda _port: bool(launched))
    monkeypatch.setattr(manager.supervisor, '_watch_exit', lambda _proc: None)
    running = manager.start()
    assert running.pid == 4242
    assert Path(launched[0][0]) == expected_shared / f'portable-{catalog.COMFYUI_VERSION}' / 'python_embeded' / 'python.exe'
    assert Path(launched[0][0]) != legacy_py_dir / 'python.exe'

    partial_root = tmp_path / 'partial-legacy-h3'
    partial_portable = partial_root / 'runtime' / f'portable-{catalog.COMFYUI_VERSION}'
    partial_marker = partial_portable / 'partial.tmp'
    partial_portable.mkdir(parents=True)
    partial_marker.write_bytes(b'incomplete-legacy')
    partial_weight = partial_root / 'models' / weight_item.path
    partial_weight.parent.mkdir(parents=True)
    partial_weight.write_bytes(weight_data)
    partial_manager = H3LiteManager(partial_root)
    assert partial_manager.layout.shared == expected_shared
    monkeypatch.setattr(partial_manager.installer, '_run', fake_run)
    monkeypatch.setattr(partial_manager.installer, 'model_files', lambda *args, **kwargs: [weight_item])
    partial_status = partial_manager.installer.install(accept_license=True, capabilities=['t2v'])
    assert partial_status.installed is True
    assert partial_marker.read_bytes() == b'incomplete-legacy'
    openmp.unlink()
    assert not manager.installer.runtime_ready()
    assert not partial_manager.installer.env_ready()


def test_artifact_space_plan_attributes_legacy_root_weights_to_root_volume(tmp_path, monkeypatch):
    from opendirector import local_hardware
    from opendirector.local_comfyui import catalog, hardware

    legacy_root = tmp_path / 'drive-c' / 'legacy-h3'
    models_dir = tmp_path / 'drive-d' / 'hub'
    shared_dir = tmp_path / 'drive-d' / 'engines' / f'comfyui-nvidia-{catalog.COMFYUI_VERSION}-{catalog.PORTABLE_ARM64.sha256[:12]}'
    weight_data = b'cached-legacy-weight'
    item = catalog.Artifact('diffusion_models/legacy.safetensors', len(weight_data), hashlib.sha256(weight_data).hexdigest())
    legacy_weight = legacy_root / 'models' / item.path
    legacy_weight.parent.mkdir(parents=True)
    legacy_weight.write_bytes(weight_data)
    models_dir.mkdir(parents=True)
    shared_dir.mkdir(parents=True)

    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='ARM64', memory_bytes=64 << 30))
    monkeypatch.setattr(local_hardware, 'existing_parent', lambda path: SimpleNamespace(
        stat=lambda path=path: SimpleNamespace(st_dev=1 if 'drive-c' in str(path) else 2)))
    monkeypatch.setattr(hardware, 'volume_label', lambda path: 'C:\\' if 'drive-c' in str(path) else 'D:\\')
    monkeypatch.setattr(local_hardware, 'disk_free_bytes', lambda path: (50 << 30) if 'drive-c' in str(path) else (80 << 30))

    plan = hardware.artifact_space_plan(
        legacy_root, models_dir, [item], retained=[item],
        runtime_ready=False, verify=True, capabilities=['t2v'], runtime_dir=shared_dir,
    )
    by_vol = {row['volume']: row for row in plan['volumes']}
    assert set(by_vol) == {'C:\\', 'D:\\'}
    assert by_vol['C:\\']['cachedBytes'] == item.size
    assert by_vol['C:\\']['longTermBytes'] == item.size
    assert by_vol['C:\\']['newDownloadBytes'] == 0
    assert by_vol['C:\\']['installPeakBytes'] == 0
    assert by_vol['C:\\']['freeBytes'] == 50 << 30
    assert by_vol['D:\\']['cachedBytes'] == 0
    assert by_vol['D:\\']['longTermBytes'] == catalog.EXTRA_BYTES
    assert by_vol['D:\\']['installPeakBytes'] == catalog.EXTRA_BYTES
    assert by_vol['D:\\']['newDownloadBytes'] == sum(a.size for a in catalog.runtime_artifacts('ARM64'))


def test_comfyui_children_use_writable_model_temp_without_changing_host(tmp_path, monkeypatch):
    import os
    from opendirector.local_comfyui.models.h3_lite import H3LiteInstaller
    from opendirector.local_comfyui.models.moss import MossInstaller

    blocked = tmp_path / 'not a directory'
    blocked.touch()
    keys = ('TMPDIR', 'TEMP', 'TMP')
    for key in keys:
        monkeypatch.setenv(key, str(blocked))
    for installer in (H3LiteInstaller(tmp_path / 'h3'), MossInstaller(tmp_path / 'moss')):
        installer._run([sys.executable, '-I', '-c', """
import os, sys, tempfile
from pathlib import Path
expected = Path(sys.argv[1])
assert all(Path(os.environ[key]) == expected for key in ('TMPDIR', 'TEMP', 'TMP'))
with tempfile.TemporaryDirectory() as directory:
    assert Path(directory).parent.samefile(expected)
""", installer.layout.temp if installer.layout.shared else installer.layout.root / 'runtime' / 'tmp'])
        assert all(os.environ[key] == str(blocked) for key in keys)


def test_portable_probe_requires_a_partial_7z_response():
    import httpx

    async def measure(status, data):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(status, content=data)
        )) as client:
            return await sources.endpoint_probe(client, 'comfyui-portable', 'https://proxy.test/', 'runtime.7z', 1)

    assert asyncio.run(measure(206, b'7z\xbc\xaf')) is not None
    assert asyncio.run(measure(200, b'7z\xbc\xaf')) is None
    assert asyncio.run(measure(206, b'html')) is None


def test_managed_python_uses_one_uv_release_path(tmp_path, monkeypatch):

    (tmp_path / 'logs').mkdir()
    log = tmp_path / 'logs/runtime.log'
    (tmp_path / 'download-sources.toml').write_text(
        '[policy]\nmode="custom"\n[sources.python]\nmirrors=["https://cpython.example/download"]')
    attempts = []

    async def sample():
        return '/release/python.tar.gz'

    async def probe(client, name, endpoint, path, timeout):
        assert name == 'python' and path == '/release/python.tar.gz'
        return .1

    async def install(project, offline, python_source=None):
        assert project == CUDA_PROJECT
        attempts.append(python_source)
        if offline:
            log.write_text('A managed Python download is available but uv is set to offline mode')
            raise RuntimeError
        if python_source != sources.ORIGINS['python']:
            with log.open('a') as output:
                output.write(python_source + '/release/python.tar.gz')
            raise RuntimeError

    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    with pytest.raises(RuntimeError):
        asyncio.run(uv_sources.sync_runtime(tmp_path, CUDA_PROJECT, install, managed=sample))
    assert attempts == [None, 'https://cpython.example/download']


def test_explicit_hub_succeeds_before_any_probe(tmp_path, monkeypatch):

    monkeypatch.setenv('HF_ENDPOINT', 'https://preferred.example')
    (tmp_path / 'download-sources.toml').write_text('[sources.huggingface]\nmirrors=["https://mirror.example"]')
    monkeypatch.setattr(sources, 'select_source', lambda *_: pytest.fail('unexpected probe'))
    route = sources.SourceRoute(tmp_path, 'huggingface', ('org/repo', 'revision'))
    assert asyncio.run(route.select()) == 'https://preferred.example'


def test_artifact_route_races_sources_and_falls_back(tmp_path, monkeypatch):
    policy = sources.policy_for(tmp_path)
    candidates = [
        sources.ArtifactSource('modelscope', 'https://modelscope.cn/model.bin'),
        sources.ArtifactSource('huggingface', 'https://huggingface.co/model.bin'),
        sources.ArtifactSource('huggingface', 'https://hf-mirror.com/model.bin', mirror=True),
    ]
    timings = {
        candidates[0].url: 200,
        candidates[1].url: 300,
        candidates[2].url: 100,
    }

    async def probe(client, url, size, timeout):
        assert size == 123
        return timings[url]

    monkeypatch.setattr(sources, 'artifact_probe', probe)
    route = sources.ArtifactRoute(tmp_path, candidates, 123, policy=policy, error_path='model.bin')
    assert asyncio.run(route.select()) == candidates[1].url
    assert route.current_name == 'huggingface'
    assert route.retry
    route.failed()
    assert candidates[1].url in sources.read_health(tmp_path / 'source-health.json')[0]
    assert asyncio.run(route.select()) == candidates[0].url
    route.failed()
    assert asyncio.run(route.select()) == candidates[2].url
    route.failed()
    assert not route.retry


def test_artifact_route_skips_failed_probe_and_records_cooldown(tmp_path, monkeypatch):
    policy = sources.policy_for(tmp_path)
    candidates = [
        sources.ArtifactSource('modelscope', 'https://modelscope.cn/model.bin'),
        sources.ArtifactSource('huggingface', 'https://huggingface.co/model.bin'),
    ]

    async def probe(client, url, size, timeout):
        return None if 'huggingface.co' in url else 200

    monkeypatch.setattr(sources, 'artifact_probe', probe)
    route = sources.ArtifactRoute(tmp_path, candidates, 123, policy=policy, error_path='model.bin')
    assert asyncio.run(route.select()) == candidates[0].url
    assert candidates[1].url in sources.read_health(tmp_path / 'source-health.json')[0]
    route.failed()
    assert route.retry
    assert asyncio.run(route.select()) == candidates[1].url
    route.failed()
    assert not route.retry
    with pytest.raises(Exception) as error:
        asyncio.run(route.select())
    assert getattr(error.value, 'code', None) == 'local_h3_download'


def test_moss_artifact_route_includes_modelscope_and_huggingface(tmp_path, monkeypatch):
    from opendirector.local_comfyui.models import moss
    from opendirector.local_comfyui.models.moss import MossInstaller

    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.delenv('HF_ENDPOINT', raising=False)
    monkeypatch.delenv('HF_HUB_OFFLINE', raising=False)
    (tmp_path / 'download-sources.toml').write_text('[policy]\nmode="official-only"', encoding='utf-8')
    installer = MossInstaller(tmp_path / 'moss')
    route = installer.artifact_route(moss.VAE)
    urls = {item.name: item.url for item in route.candidates}
    assert urls['modelscope'] == (
        'https://modelscope.cn/models/Comfy-Org/MOSS-Image/resolve/master/'
        'vae/flux2-vae_small.safetensors'
    )
    assert urls['huggingface'] == moss.url(moss.VAE)
    lora = installer.artifact_route(moss.LORA)
    assert any(
        item.name == 'modelscope' and item.url.endswith(
            '/models/lvladikov/MOSS-SFT-Distill-4step-LoRA/resolve/master/_archive/checkpoints/'
            'moss_sft_4step_rank_64_lora_chk00060000_comfyui.safetensors'
        )
        for item in lora.candidates
    )
    for source in ('huggingface', 'modelscope'):
        assert installer.artifact_route(moss.INT8).candidates

    monkeypatch.setenv('HF_ENDPOINT', 'https://preferred.example')
    assert installer.artifact_route(moss.VAE) is None


def test_platform_miss_beats_first_locked_wheel_and_failed_probes_are_bounded(tmp_path, monkeypatch):
    origin = sources.ORIGINS['pypi']
    urls = [origin + name for name in ('win_amd64.whl', 'common-py3-none-any.whl', 'macosx_arm64.whl')]
    assert uv_sources.probe_sample('pypi', urls, b'', {}) == urls[1]
    miss = b'https://previous.example/packages/macosx_arm64.whl'
    assert uv_sources.probe_sample('pypi', urls, miss, {'pypi': 'https://previous.example/packages/'}) == urls[2]
    attempts = []
    pauses = []

    async def pause(delay):
        pauses.append(delay)

    monkeypatch.setattr(sources.asyncio, 'sleep', pause)

    async def probe(client, url, timeout):
        attempts.append(url)
        return None

    monkeypatch.setattr(sources, 'probe', probe)
    policy = sources.policy_for(tmp_path)
    route = sources.SourceRoute(tmp_path, 'pypi', urls[2], policy)
    assert asyncio.run(route.select()) == origin
    assert asyncio.run(route.select()) == origin
    assert attempts == [prefix + 'macosx_arm64.whl' for prefix in policy.mirrors['pypi']] * 4
    assert pauses == [.5, 1, 2]


def test_portable_proxy_recovers_on_last_retry(tmp_path, monkeypatch):
    pauses = []
    attempts = []

    async def pause(delay):
        pauses.append(delay)

    async def probe(client, name, endpoint, sample, timeout):
        attempts.append(timeout)
        return .1 if len(attempts) == 4 else None

    monkeypatch.setattr(sources.asyncio, 'sleep', pause)
    monkeypatch.setattr(sources, 'endpoint_probe', probe)
    policy = sources.policy_for(tmp_path)
    route = sources.SourceRoute(tmp_path, 'comfyui-portable', '/https://github.com/runtime.7z', policy)
    assert asyncio.run(route.select()) == 'https://gh-proxy.com'
    assert attempts == [6] * 4
    assert pauses == [.5, 1, 2]


def test_shared_worker_missing_httpx_requires_targeted_repair(tmp_path, monkeypatch):
    backend = backend_at(tmp_path, monkeypatch)
    backend.python.parent.mkdir(parents=True)
    backend.python.touch(mode=0o700)
    (backend.runtime / 'manifest.json').write_text(json.dumps(backend.spec))
    for name in backend.spec['versions']:
        path = backend.site_packages / name.replace('-', '_') / '__init__.py'
        path.parent.mkdir(parents=True)
        path.touch()
    metal = backend.site_packages / 'vllm_metal/pytorch_backend'
    (metal / 'models').mkdir(parents=True)
    (metal / 'models/yue2.py').write_bytes(local_inference.WORKER.with_name('metal_yue2.py').read_bytes())
    (metal / 'omni.py').touch()
    (backend.site_packages / 'mlx/core.cpython-312-darwin.so').touch()
    assert backend.runtime_intact()
    package = backend.site_packages / 'httpx/__init__.py'
    package.unlink()
    assert not backend.runtime_intact()
    calls = []

    async def run(args, **options):
        calls.append(args)
        if 'sync' in args:
            assert args[-3:] == ['--reinstall-package', 'httpx', '--offline']
            package.touch()

    monkeypatch.setattr(backend, '_run', run)
    asyncio.run(backend.prepare(backend.spec))
    assert 'verify' in calls[-1] and backend.runtime_intact()
