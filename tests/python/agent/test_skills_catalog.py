"""OpenCode skill catalog discovery must preserve large and concurrent output."""
import asyncio
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from process_helpers import python_cli

from opendirector.agent.skills import skills
from opendirector.domain.projects import ProjectError


pytestmark = pytest.mark.cpu

COUNT = 96
FAKE_OPENCODE = r'''import json, os, stat, sys
from pathlib import Path

assert sys.argv[1:] == ['debug', 'skill', '--pure'], sys.argv
mode = os.environ.get('SKILLS_TEST_MODE', 'large')
if mode == 'large':
    root = Path(json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])['skills']['paths'][0])
    count = int(os.environ['SKILLS_TEST_COUNT'])
    pad = 'description-' + 'x' * 1000
    catalog = [{'name': f'fixture-{index:03d}', 'description': f'{pad}-{index}',
                'location': str(root / f'fixture-{index:03d}' / 'SKILL.md')}
               for index in range(count)]
    data = json.dumps(catalog).encode('utf-8')
elif mode == 'invalid_utf8':
    data = b'[{"name": "\xff"}]'
else:
    data = b'[{"name": "fixture"'
if not stat.S_ISREG(os.fstat(1).st_mode):
    data = data[:65536]
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
'''


def _setup_cli(tmp_path, monkeypatch, mode='large'):
    binary = python_cli(tmp_path / 'opencode-skills', FAKE_OPENCODE)
    directory = tmp_path / 'project'
    repository = tmp_path / 'repository'
    repository.mkdir()
    root = directory / '.opendirector/skills'
    root.mkdir(parents=True)
    expected = []
    if mode == 'large':
        for index in range(COUNT):
            path = root / f'fixture-{index:03d}' / 'SKILL.md'
            path.parent.mkdir()
            path.write_text('---\nname: fixture\ndescription: fixture\n---\n', encoding='utf-8')
            expected.append({'name': f'fixture-{index:03d}',
                'description': 'description-' + 'x' * 1000 + f'-{index}',
                'filePath': str(path.resolve()), 'source': 'project'})
    monkeypatch.setattr('opendirector.agent.skills.executable', lambda _: str(binary))
    monkeypatch.setattr('opendirector.agent.skills.bundled_engine', lambda: 'opencode')
    monkeypatch.setenv('SKILLS_TEST_MODE', mode)
    monkeypatch.setenv('SKILLS_TEST_COUNT', str(COUNT))
    return repository, directory, expected


def test_large_opencode_catalog_is_parsed_completely(tmp_path, monkeypatch):
    repository, directory, expected = _setup_cli(tmp_path, monkeypatch)
    assert sum(len(item['description']) for item in expected) > 65536
    assert asyncio.run(skills(repository, directory)) == expected


def test_concurrent_large_opencode_catalogs_are_complete(tmp_path, monkeypatch):
    repository, directory, expected = _setup_cli(tmp_path, monkeypatch)
    async def load():
        return await asyncio.gather(*(skills(repository, directory) for _ in range(30)))
    catalogs = asyncio.run(load())
    assert len(catalogs) == 30
    assert all(catalog == expected for catalog in catalogs)


@pytest.mark.parametrize('mode', ['invalid_utf8', 'invalid_json'])
def test_invalid_opencode_catalog_raises_503_project_error(tmp_path, monkeypatch, mode):
    repository, directory, _ = _setup_cli(tmp_path, monkeypatch, mode)
    with pytest.raises(ProjectError) as caught:
        asyncio.run(skills(repository, directory))
    assert caught.value.status == 503
    assert str(caught.value) == 'OpenCode 返回了无效的技能目录，请检查 CLI 版本。'


@pytest.mark.parametrize('mode', ['invalid_utf8', 'invalid_json'])
def test_skill_endpoint_maps_invalid_catalog_to_503(tmp_path, monkeypatch, mode):
    from opendirector.infrastructure.local_projects import LocalProjects
    from opendirector_api.main import create_app

    _setup_cli(tmp_path, monkeypatch, mode)
    pid = str(uuid4())
    path = f'/api/creation/projects/{pid}'
    with TestClient(create_app(LocalProjects(tmp_path)), raise_server_exceptions=False, headers={
            'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': str(uuid4())}) as client:
        assert client.post(path + '/commands', json={'type': 'project.create', 'projectId': pid,
            'commandId': str(uuid4()), 'payload': {'name': 'Invalid catalog'}}).status_code == 200
        response = client.get(path + '/assistant/skills')
        assert response.status_code == 503
        assert response.json()['detail'] == 'OpenCode 返回了无效的技能目录，请检查 CLI 版本。'
