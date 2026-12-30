import asyncio
from contextlib import suppress
import json
import os
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

import pytest

from capabilities import requires_posix

from opendirector import cli
from opendirector.agent import cli_transport
from opendirector.agent.gateway import ToolResult


class _Gateway:
    closed = False

    def __init__(self, project, answer):
        self.run = SimpleNamespace(project_id=project)
        self.answer = answer

    async def call(self, key, name, arguments):
        return self.answer(name, arguments)


def _exchange(answer, client):
    """Run a client against the real transport and return the rows it produced."""
    async def scenario():
        project, queue = uuid4(), asyncio.Queue()
        with TemporaryDirectory(dir='/tmp') as directory:
            endpoint = f'{directory}/cli.sock'
            server, _ = await cli_transport.start_server(_Gateway(project, answer), queue, endpoint, set())
            try:
                await client(project, endpoint)
            finally:
                await cli_transport.shutdown_server(server)
        events = []
        with suppress(asyncio.QueueEmpty):
            while True:
                events.append(queue.get_nowait())
        return events

    return asyncio.run(scenario())


def _send(request):
    async def client(project, endpoint):
        reader, writer = await asyncio.open_unix_connection(endpoint)
        writer.write((json.dumps({'id': '1', 'cliCommand': 'opendirector', 'projectId': str(project),
                                  'name': 'query', 'arguments': {}, **request}) + '\n').encode())
        await writer.drain()
        await reader.readline()
        writer.close()
        await writer.wait_closed()
    return client


@requires_posix()
@pytest.mark.parametrize('invocation', [
    None, 'a', {}, {'id': ''}, {'id': ' '}, {'id': 7}, {'id': 'x' * 65}, {'tolerate': ['*']},
])
def test_a_request_without_a_usable_command_id_stands_alone(invocation):
    failed = ToolResult(value={'code': 'stale'}, error='Stale')
    events = _exchange(lambda *_: failed, _send({'invocation': invocation}))
    assert [event['status'] for event in events] == ['running', 'failed']
    assert all('invocationId' not in event and 'tolerated' not in event for event in events)


@requires_posix()
@pytest.mark.parametrize('tolerate, error, expected', [
    (['*'], 'Stale', True), (['stale'], 'Stale', True), (['other'], 'Stale', None),
    ([], 'Stale', None), ('stale', 'Stale', None), (['*'], None, None), ([None], 'Stale', None),
])
def test_only_a_failure_the_command_expects_is_tolerated(tolerate, error, expected):
    outcome = ToolResult(value={} if tolerate == [None] else {'code': 'stale'}, error=error)
    events = _exchange(lambda *_: outcome, _send({'invocation': {'id': 'run', 'tolerate': tolerate}}))
    assert [event['invocationId'] for event in events] == ['run', 'run']
    assert events[-1].get('tolerated') is expected


@requires_posix()
def test_a_failed_write_is_never_tolerated():
    request = {'name': 'execute_command', 'invocation': {'id': 'run', 'command': 'not a hash', 'tolerate': ['*']}}
    events = _exchange(lambda *_: ToolResult(value={'code': 'stale'}, error='Stale'), _send(request))
    assert events[-1]['status'] == 'failed' and 'tolerated' not in events[-1]
    assert 'commandHash' not in events[-1]


@requires_posix()
@pytest.mark.parametrize('spare, grouped', [(400, True), (30, False)])
def test_grouping_never_makes_a_command_too_large(monkeypatch, spare, grouped):
    async def client(project, endpoint):
        monkeypatch.setenv('OPENDIRECTOR_AGENT_SOCKET', endpoint)
        monkeypatch.setattr(cli.time, 'monotonic', lambda: 1.0)
        sender = cli.Client(project, None, None, None)
        used = len(json.dumps({
            'id': str(uuid4()), 'cliCommand': sender.command, 'projectId': str(project), 'name': 'execute_command',
            'arguments': {'text': ''}, 'timing': {'startedAt': cli.STARTED, 'sentAt': 1.0, 'firstCall': False}}))
        text = 'x' * (cli.MAX_FRAME - used - spare)
        await asyncio.to_thread(sender.call, 'execute_command', {'text': text})

    events = _exchange(lambda *_: ToolResult(value={}), client)
    assert [event['status'] for event in events] == ['running', 'complete']
    assert ('invocationId' in events[0]) is grouped


@requires_posix()
def test_one_real_command_shares_one_id_and_marks_its_expected_failures(tmp_path):
    source = tmp_path / 'note.md'
    source.write_text('scene one', encoding='utf-8')
    item = str(uuid4())

    def answer(name, arguments):
        if name == 'execute_command':
            return ToolResult(value={'status': 'applied', 'changed': [
                {'objectType': 'canvas_item', 'id': item, 'revision': 1}]})
        code = 'missing_receipt' if arguments['type'] == 'receipt.get' else 'missing_object'
        return ToolResult(value={'code': code}, error=code)

    commands = [['--operation-id', str(uuid4()), 'asset', 'import', str(source), '--kind', 'text'] for _ in range(2)]

    async def client(project, endpoint):
        env = {**os.environ, 'OPENDIRECTOR_AGENT_SOCKET': endpoint, 'OPENDIRECTOR_PROJECT_ID': str(project)}
        processes = [await asyncio.create_subprocess_exec(
            sys.executable, '-B', '-m', 'opendirector.cli', *command, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT) for command in commands]
        outputs = [await asyncio.wait_for(process.communicate(), 60) for process in processes]
        assert [process.returncode for process in processes] == [0, 0], outputs

    events = _exchange(answer, client)
    runs = {}
    for event in events:
        if event['status'] != 'running':
            runs.setdefault(event['invocationId'], []).append(
                (event['arguments']['type'], event['status'], event.get('tolerated')))
    assert list(runs.values()) == [[
        ('receipt.get', 'failed', True), ('artifact.publish', 'complete', None), ('object.get', 'failed', True),
    ]] * 2
    assert {event['commandHash'] for event in events} == {cli._fingerprint(command) for command in commands}
