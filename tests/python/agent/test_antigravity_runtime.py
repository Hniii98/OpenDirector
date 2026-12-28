import asyncio
from contextlib import aclosing
import json
from pathlib import Path
from uuid import uuid4

import pytest
from process_helpers import python_cli

from opendirector.agent import antigravity
from opendirector.agent.catalog import model_choices
from opendirector.agent.context import RunContext
from opendirector.agent.runtime import AgentRuntimes, runtime_readiness, runtime_spec
from opendirector.domain.projects import ProjectError


MODELS = 'Fetching available models...\nacme-fast-low\tAcme Fast (Low)\nacme-pro-high\tAcme Pro (High)\n'

FAKE = r'''import json, os, sys
from pathlib import Path
mode = os.environ.get('AGY_TEST', 'success')
args = sys.argv[1:]
if args == ['--version']:
    print('1.5.18')
    raise SystemExit(0 if mode != 'broken' else 1)
if args == ['models']:
    if mode == 'logged_out':
        print('error: authentication required', file=sys.stderr)
        raise SystemExit(1)
    if mode == 'no_catalog':
        raise SystemExit(1)
    if mode == 'no_models':
        print('Fetching available models...')
        raise SystemExit(0)
    print(os.environ['AGY_MODELS'], end='')
    raise SystemExit(0)
stdin = sys.stdin.read()
Path(os.environ['AGY_RECORD']).write_text(json.dumps({'argv': args, 'stdin': stdin, 'cwd': os.getcwd()}))
session = args[args.index('--conversation') + 1] if '--conversation' in args else 'agy-conversation-1'
store = Path.home() / '.gemini/antigravity-cli/conversations'
store.mkdir(parents=True, exist_ok=True)
(store / f'{session}.db').write_text('')
def emit(value):
    print(json.dumps(value), flush=True)
def step(index, kind, state, **extra):
    emit({'event': 'step_update', 'step_update': {'conversation_id': session, 'step_index': index,
          'state': state, 'step_type': kind, **extra}})
def result(status='SUCCESS', response='', **extra):
    emit({'event': 'result', 'result': {'conversation_id': session, 'status': status, 'response': response,
          'num_turns': 1, **extra}})
emit({'event': 'init', 'conversation_id': session, 'init': {'cwd': os.getcwd(), 'tools': ['run_command'],
      'permission_mode': 'request-review'}})
step(0, 'user_input', 'DONE')
if mode == 'auth':
    result('ERROR', error='authentication required')
    raise SystemExit(1)
if mode == 'error':
    result('CANCELED', error='turn canceled')
    raise SystemExit(1)
def tool(index, name, state, parameters, **info):
    step(index, 'tool', state, tool_name=name, tool_info={'name': name, 'parameters': parameters, **info})
DENIED = {'type': 'TOOL_ERROR', 'message': 'permission check failed for unsandboxed "curl example.com": user denied permission to run command'}
if mode in {'denied', 'partial_denied'}:
    tool(1, 'run_command', 'ACTIVE', {'CommandLine': 'curl example.com'})
    tool(1, 'run_command', 'ERROR', {'CommandLine': 'curl example.com'}, error=DENIED)
    actions = [{'action': 'command', 'display_name': 'Bash'}]
    if mode == 'partial_denied':
        actions.append({'action': 'download_url', 'display_name': 'Download'})
    result(response='Done without the download.' if mode == 'partial_denied' else '', denied_actions=actions)
    raise SystemExit(0)
if mode == 'empty':
    tool(1, 'read_file', 'ACTIVE', {'Path': 'brief.md'})
    tool(1, 'read_file', 'DONE', {'Path': 'brief.md'}, output='# Brief')
    result()
    raise SystemExit(0)
if mode == 'tools':
    tool(1, 'update_steps', 'ACTIVE', {'steps': [{'title': 'Read'}]})
    tool(1, 'update_steps', 'DONE', {'steps': [{'title': 'Read'}]})
    tool(2, 'read_file', 'ACTIVE', {'Path': 'brief.md', 'StartLine': 1, 'EndLine': 20})
    tool(2, 'read_file', 'DONE', {'Path': 'brief.md', 'StartLine': 1, 'EndLine': 20}, output='# Brief')
    tool(3, 'write_file', 'ACTIVE', {'Path': 'shot.md', 'CodeContent': 'secret draft'})
    tool(3, 'write_file', 'DONE', {'Path': 'shot.md', 'CodeContent': 'secret draft'})
    tool(4, 'run_command', 'ACTIVE', {'CommandLine': 'ls', 'Cwd': '/private/work'})
    tool(4, 'run_command', 'DONE', {'CommandLine': 'ls', 'Cwd': '/private/work'},
         output='Duration: 2s\nCommand exited with code 0.\n\nCommand output:\n' + 'x' * 70000)
    tool(5, 'read_file', 'ACTIVE', {'Path': 'missing.md'})
    tool(5, 'read_file', 'ERROR', {'Path': 'missing.md'}, error={'type': 'TOOL_ERROR', 'message': 'file does not exist'})
    result(response='Read and wrote the files.')
    raise SystemExit(0)
if mode == 'exit':
    tool(1, 'run_command', 'ACTIVE', {'CommandLine': 'ls missing'})
    tool(1, 'run_command', 'DONE', {'CommandLine': 'ls missing'},
         output='Command exited with code 1.\n\nCommand output:\nls: missing: No such file or directory\n')
    tool(2, 'run_command', 'ACTIVE', {'CommandLine': 'opendirector canvas text create --operation-id x'})
    tool(2, 'run_command', 'DONE', {'CommandLine': 'opendirector canvas text create --operation-id x'},
         output='Command exited with code 2.\n\nCommand output:\nNo such option: --operation-id\n')
    result(response='The command failed.')
    raise SystemExit(0)
if mode == 'silent':
    result(response='Only the result carries text.')
    raise SystemExit(0)
step(1, 'agent_response', 'ACTIVE', text_delta='Checking ')
step(1, 'agent_response', 'DONE', text_delta='the project.')
step(2, 'tool', 'ACTIVE', tool_name='run_command', tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'opendirector project show'}})
step(2, 'tool', 'DONE', tool_name='run_command', tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'opendirector project show'}, 'output': '{}'})
step(3, 'agent_response', 'ACTIVE', text_delta='It has ')
step(3, 'agent_response', 'DONE', text_delta='two nodes.')
if mode != 'incomplete':
    result(response={'longer': 'It has two nodes. Done.', 'revised': 'The project has three nodes.'}.get(mode, 'It has two nodes.'))
'''


def make_cli_case(tmp_path, monkeypatch):
    binary = python_cli(tmp_path / 'agy', FAKE)
    monkeypatch.setattr('opendirector.agent.native.executable', lambda _: str(binary))
    monkeypatch.setattr('opendirector.agent.catalog.executable', lambda _: str(binary))
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    record = tmp_path / 'record.json'
    monkeypatch.setenv('AGY_RECORD', str(record))
    monkeypatch.setenv('AGY_MODELS', MODELS)
    return record


@pytest.fixture
def cli(tmp_path, monkeypatch):
    return make_cli_case(tmp_path, monkeypatch)


def run(tmp_path, *, messages=None, selected=(), conversation=None, model='acme-fast-low', thinking='auto'):
    return RunContext(runtime='antigravity', project_id=uuid4(), turn_id=uuid4(), session='test',
        conversation_id=conversation or uuid4(), directory=tmp_path / 'project', config=None,
        messages=messages or [{'role': 'user', 'content': 'Make a video'}],
        runtime_model=model, thinking=thinking, selected_skills=list(selected), skills=[])


def collect(context):
    async def consume():
        events = []
        async with aclosing(AgentRuntimes(None, None, None).stream(context)) as stream:
            async for event in stream:
                events.append(event)
        return events
    return asyncio.run(consume())


def collect_partial(context):
    events = []

    async def consume():
        async with aclosing(AgentRuntimes(None, None, None).stream(context)) as stream:
            async for event in stream:
                events.append(event)
    try:
        asyncio.run(consume())
    except ProjectError as error:
        return events, error
    return events, None


def tools(events):
    rows = {}
    for event in events:
        if event['type'] == 'tool':
            rows[event['id']] = event
    return list(rows.values())


def body(events):
    text = ''
    for event in events:
        if event['type'] == 'delta':
            text += event['text']
        elif event['type'] == 'replace':
            text = event['text']
    return text


def test_parse_models_skips_progress_line():
    check_parse_models_skips_progress_line()
    check_parse_models_keeps_xhigh_and_orchestrator_without_efforts()


def check_parse_models_skips_progress_line():
    rows = antigravity.parse_models(MODELS)
    assert [(row['id'], row['label']) for row in rows] == [
        ('acme-fast-low', 'Acme Fast (Low)'), ('acme-pro-high', 'Acme Pro (High)')]
    assert all(row['efforts'] == [] for row in rows)


def check_parse_models_keeps_xhigh_and_orchestrator_without_efforts():
    output = (
        'Fetching available models...\n'
        'gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n'
        'gemini-pro-orchestrator\tGemini Pro Orchestrator\n'
    )
    assert antigravity.parse_models(output) == [
        {'id': 'gemini-4-neon-xhigh', 'label': 'Gemini 4 Neon (XHigh)', 'efforts': []},
        {'id': 'gemini-pro-orchestrator', 'label': 'Gemini Pro Orchestrator', 'efforts': []},
    ]


def test_catalog_lists_models(tmp_path_factory):
    for mode, expected in [
        ('success', ['acme-fast-low', 'acme-pro-high']),
        ('no_models', []),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        with pytest.MonkeyPatch.context() as monkeypatch:
            cli = make_cli_case(tmp_path, monkeypatch)
            monkeypatch.setenv('AGY_TEST', mode)
            assert [row['id'] for row in asyncio.run(model_choices('antigravity'))] == expected


def test_catalog_failure_is_reported(tmp_path_factory):
    for mode, status, code in [
        ('no_catalog', 503, 'antigravity_models'),
        ('logged_out', 401, 'antigravity_login'),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        with pytest.MonkeyPatch.context() as monkeypatch:
            cli = make_cli_case(tmp_path, monkeypatch)
            monkeypatch.setenv('AGY_TEST', mode)
            with pytest.raises(ProjectError) as error:
                asyncio.run(model_choices('antigravity'))
            assert (error.value.status, error.value.code) == (status, code)


def test_readiness_probes_version_and_catalog(tmp_path_factory):
    for mode, expected in [
        ('success', 'ready'),
        ('logged_out', 'needs_login'),
        ('no_models', 'needs_configuration'),
        ('no_catalog', 'unknown'),
        ('broken', 'unknown'),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        with pytest.MonkeyPatch.context() as monkeypatch:
            cli = make_cli_case(tmp_path, monkeypatch)
            monkeypatch.setenv('AGY_TEST', mode)
            assert asyncio.run(runtime_readiness('antigravity')) == expected


def test_missing_install(monkeypatch):
    monkeypatch.setattr('opendirector.agent.native.executable', lambda _: None)
    assert asyncio.run(runtime_readiness('antigravity')) == 'not_installed'


def test_runtime_spec_is_a_native_skill_harness():
    spec = runtime_spec('antigravity')
    assert (spec.label, spec.group, spec.modelSource, spec.modelOverride) == ('Antigravity', 'harness', 'cli', True)
    assert spec.supportsSkills


def test_discovery_checks_the_installer_bin(tmp_path):
    from opendirector.agent.cli_discovery import common_candidates
    candidates = list(common_candidates('agy', tmp_path, 'darwin', {}))
    assert candidates[0] == tmp_path / '.gemini/bin/agy'


def test_turn_sends_stream_json_and_reconciles_result(cli, tmp_path):
    events = collect(run(tmp_path))
    assert body(events) == 'Checking the project.\n\nIt has two nodes.'
    record = json.loads(cli.read_text())
    argv = record['argv']
    assert argv[argv.index('--input-format') + 1] == 'stream-json'
    assert argv[argv.index('--output-format') + 1] == 'stream-json'
    assert '--disable-slash-commands' in argv and '-p=' in argv
    assert '--dangerously-skip-permissions' not in argv
    assert argv[argv.index('--model') + 1] == 'acme-fast-low'
    assert '--conversation' not in argv
    policy = json.loads(argv[argv.index('--settings') + 1])
    assert (policy['agentMode'], policy['enableTerminalSandbox'], policy['toolPermission']) == (
        '', True, 'proceed-in-sandbox')
    permissions = policy['permissions']
    assert permissions['allow'] == ['command(opendirector)', 'read_file(*)', f'write_file({record["cwd"]}/)']
    assert 'execute_url(*)' in permissions['deny']
    lines = record['stdin'].splitlines()
    assert len(lines) == 1
    message = json.loads(lines[0])
    assert message['event'] == 'user'
    prompt = message['message']['content']
    assert 'opendirector --operation-id <UUID> editor create --file payload.json' in prompt
    assert 'valid UUID' in prompt
    assert "'payload.document@motion.data.inputs.[]'" in prompt
    assert 'read_file' in prompt and 'view_file' not in prompt
    assert 'Make a video' in prompt
    trace = next(tmp_path.rglob('*.antigravity.jsonl')).read_text()
    assert 'opendirector project show' in trace


def test_turn_omits_effort_flag_for_concrete_models(tmp_path_factory):
    for model, thinking in [
        ('acme-fast-low', 'high'),
        ('gemini-4-neon-high', 'high'),
        ('gemini-4-neon-xhigh', 'low'),
        ('gemini-pro-orchestrator', 'low'),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        with pytest.MonkeyPatch.context() as monkeypatch:
            cli = make_cli_case(tmp_path, monkeypatch)
            collect(run(tmp_path, model=model, thinking=thinking))
            argv = json.loads(cli.read_text())['argv']
            assert argv[argv.index('--model') + 1] == model
            assert '--effort' not in argv
            assert not any(arg.startswith('--effort=') for arg in argv)


def test_result_fills_text_the_stream_did_not_show(tmp_path_factory):
    for mode, expected in [
        ('longer', 'Checking the project.\n\nIt has two nodes. Done.'),
        ('silent', 'Only the result carries text.'),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        with pytest.MonkeyPatch.context() as monkeypatch:
            cli = make_cli_case(tmp_path, monkeypatch)
            monkeypatch.setenv('AGY_TEST', mode)
            assert body(collect(run(tmp_path))) == expected


def test_a_revised_final_response_replaces_the_streamed_draft(cli, tmp_path, monkeypatch):
    monkeypatch.setenv('AGY_TEST', 'revised')
    events = collect(run(tmp_path))
    streamed = ''.join(event['text'] for event in events if event['type'] == 'delta')
    assert streamed == 'Checking the project.\n\nIt has two nodes.'
    assert [event for event in events if event['type'] == 'replace'] == [
        {'type': 'replace', 'text': 'Checking the project.\n\nThe project has three nodes.'}]
    assert body(events) == 'Checking the project.\n\nThe project has three nodes.'


def test_failed_or_empty_results_fail_the_turn(tmp_path_factory):
    for mode, status, code in [
        ('auth', 401, 'antigravity_login'),
        ('error', 502, 'antigravity_failed'),
        ('denied', 502, 'antigravity_denied'),
        ('empty', 502, 'antigravity_empty'),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        with pytest.MonkeyPatch.context() as monkeypatch:
            cli = make_cli_case(tmp_path, monkeypatch)
            monkeypatch.setenv('AGY_TEST', mode)
            with pytest.raises(ProjectError) as error:
                collect(run(tmp_path))
            assert (error.value.status, error.value.code) == (status, code)
            if mode == 'denied':
                assert 'command（Bash）' in str(error.value)


def test_skill_instruction_reaches_the_cli(cli, tmp_path):
    collect(run(tmp_path, selected=['example']))
    prompt = json.loads(json.loads(cli.read_text())['stdin'])['message']['content']
    assert '.agents/skills/example/SKILL.md' in prompt


def follow_up(tmp_path, conversation):
    return run(tmp_path, conversation=conversation, messages=[{'role': 'user', 'content': 'Make a video'},
        {'role': 'assistant', 'content': 'It has two nodes.'}, {'role': 'user', 'content': 'And a title'}])


def test_resume_keeps_the_workspace_and_skips_history(cli, tmp_path):
    conversation = uuid4()
    collect(run(tmp_path, conversation=conversation))
    work = json.loads(cli.read_text())['cwd']
    collect(follow_up(tmp_path, conversation))
    record = json.loads(cli.read_text())
    assert record['argv'][record['argv'].index('--conversation') + 1] == 'agy-conversation-1'
    assert record['cwd'] == work
    prompt = json.loads(record['stdin'])['message']['content']
    assert 'Make a video' not in prompt and 'And a title' in prompt
    assert 'read_file' not in prompt and 'opendirector --operation-id' not in prompt


def test_missing_completion_does_not_save_a_resumable_session(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        cli = make_cli_case(tmp_path, monkeypatch)
        check_missing_completion_does_not_save_a_resumable_session(cli, tmp_path, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        cli = make_cli_case(tmp_path, monkeypatch)
        check_missing_native_conversation_replays_the_history(cli, tmp_path)


def check_missing_completion_does_not_save_a_resumable_session(cli, tmp_path, monkeypatch):
    monkeypatch.setenv('AGY_TEST', 'incomplete')
    context = run(tmp_path)
    assert body(collect(context)) == 'Checking the project.\n\nIt has two nodes.'
    assert not (context.native_session_path() / 'session.json').exists()
    collect(follow_up(tmp_path, context.conversation_id))
    record = json.loads(cli.read_text())
    assert '--conversation' not in record['argv']
    prompt = json.loads(record['stdin'])['message']['content']
    assert 'Make a video' in prompt and 'And a title' in prompt


def check_missing_native_conversation_replays_the_history(cli, tmp_path):
    conversation = uuid4()
    collect(run(tmp_path, conversation=conversation))
    work = json.loads(cli.read_text())['cwd']
    (Path.home() / '.gemini/antigravity-cli/conversations/agy-conversation-1.db').unlink()
    collect(follow_up(tmp_path, conversation))
    record = json.loads(cli.read_text())
    assert '--conversation' not in record['argv']
    assert record['cwd'] == work
    prompt = json.loads(record['stdin'])['message']['content']
    assert 'Make a video' in prompt and 'And a title' in prompt
    assert 'read_file' in prompt and 'view_file' not in prompt


def test_antigravity_error_codes_have_english_localization():
    from opendirector_api.localization import localized_error_for_language

    for code, status in (
        ('antigravity_login', 401),
        ('antigravity_models', 503),
        ('antigravity_failed', 502),
        ('antigravity_denied', 502),
        ('antigravity_empty', 502),
    ):
        chinese = '中文错误'
        assert localized_error_for_language('zh-CN', chinese=chinese, status=status, code=code) == chinese
        english = localized_error_for_language('en-US', chinese=chinese, status=status, code=code)
        assert 'Antigravity' in english and chinese not in english


def test_native_tool_steps_become_tool_rows_with_allowed_arguments(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        cli = make_cli_case(tmp_path, monkeypatch)
        check_native_tool_steps_become_tool_rows_with_allowed_arguments(cli, tmp_path, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        cli = make_cli_case(tmp_path, monkeypatch)
        check_nonzero_exit_fails_the_step_even_when_agy_reports_done(cli, tmp_path, monkeypatch)


def check_native_tool_steps_become_tool_rows_with_allowed_arguments(cli, tmp_path, monkeypatch):
    monkeypatch.setenv('AGY_TEST', 'tools')
    events = collect(run(tmp_path))
    rows = tools(events)
    assert [row['name'] for row in rows] == ['read_file', 'write_file', 'run_command', 'read_file']
    assert [row['id'] for row in rows] == [f'antigravity:agy-conversation-1:{index}' for index in (2, 3, 4, 5)]
    assert [row['status'] for row in rows] == ['complete', 'complete', 'complete', 'failed']
    assert rows[0]['arguments'] == {'Path': 'brief.md', 'StartLine': 1, 'EndLine': 20}
    assert rows[1]['arguments'] == {'Path': 'shot.md'}
    assert 'secret draft' not in json.dumps(events)
    assert rows[2]['arguments'] == {'CommandLine': 'ls'}
    assert len(rows[2]['result']) == 65536 and rows[2]['resultTruncated'] is True
    assert rows[3]['error'] == 'file does not exist'
    running = [event for event in events if event['type'] == 'tool' and event['status'] == 'running']
    assert len(running) == 4
    assert body(events) == 'Read and wrote the files.'


def check_nonzero_exit_fails_the_step_even_when_agy_reports_done(cli, tmp_path, monkeypatch):
    monkeypatch.setenv('AGY_TEST', 'exit')
    rows = tools(collect(run(tmp_path)))
    assert [(row['status'], row['error']) for row in rows] == [
        ('failed', 'Command exited with code 1: ls: missing: No such file or directory'),
        ('failed', 'Command exited with code 2: No such option: --operation-id'),
    ]


def test_opendirector_step_without_a_bridge_call_stays_visible(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        cli = make_cli_case(tmp_path, monkeypatch)
        check_opendirector_step_without_a_bridge_call_stays_visible(cli, tmp_path)
    check_opendirector_step_seen_by_the_bridge_is_not_shown_twice()


def check_opendirector_step_without_a_bridge_call_stays_visible(cli, tmp_path):
    rows = tools(collect(run(tmp_path)))
    assert [(row['name'], row['status'], row['arguments']) for row in rows] == [
        ('run_command', 'complete', {'CommandLine': 'opendirector project show'})]


def check_opendirector_step_seen_by_the_bridge_is_not_shown_twice():
    state = {}
    command = {'name': 'run_command', 'parameters': {'CommandLine': 'opendirector project show'}}

    def native(index, phase, **info):
        return antigravity.events({'event': 'step_update', 'step_update': {
            'conversation_id': 'c', 'step_index': index, 'state': phase, 'step_type': 'tool',
            'tool_info': {**command, **info}}}, state)

    assert native(2, 'ACTIVE') == []
    for status in ('running', 'complete'):
        antigravity.note_bridge({'type': 'tool', 'id': 'cli:1', 'status': status}, state)
    antigravity.note_bridge({'type': 'tool', 'id': 'cli:2', 'status': 'running'}, state)
    assert native(2, 'DONE', output='Command exited with code 0.') == []
    assert state['bridge'] == 2
    assert native(9, 'ACTIVE', callId='nine') == []
    assert native(10, 'ACTIVE', callId='ten') == []
    antigravity.note_bridge({'type': 'tool', 'id': 'cli:ten', 'status': 'running'}, state)
    assert native(10, 'DONE') == []
    assert native(9, 'DONE', output='Command exited with code 2.')[0]['status'] == 'failed'
    assert native(3, 'ACTIVE') == []
    assert [row['status'] for row in native(3, 'DONE', output='Command exited with code 2.')] == ['failed']
    assert native(4, 'ACTIVE') == []
    antigravity.note_bridge({'type': 'tool', 'id': 'cli:2', 'status': 'running'}, state)
    assert native(4, 'DONE', output='Command exited with code 0.') == []


def test_denied_steps_are_listed_before_the_empty_reply_fails(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        cli = make_cli_case(tmp_path, monkeypatch)
        check_denied_steps_are_listed_before_the_empty_reply_fails(cli, tmp_path, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        cli = make_cli_case(tmp_path, monkeypatch)
        check_partly_denied_turn_keeps_the_reply_and_lists_each_denial(cli, tmp_path, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        cli = make_cli_case(tmp_path, monkeypatch)
        check_empty_reply_keeps_the_steps_it_already_took(cli, tmp_path, monkeypatch)


def check_denied_steps_are_listed_before_the_empty_reply_fails(cli, tmp_path, monkeypatch):
    monkeypatch.setenv('AGY_TEST', 'denied')
    events, error = collect_partial(run(tmp_path))
    assert (error.status, error.code) == (502, 'antigravity_denied')
    rows = tools(events)
    assert len(rows) == 1
    assert rows[0]['status'] == 'failed' and rows[0]['code'] == 'antigravity_denied_action'
    assert rows[0]['arguments'] == {'CommandLine': 'curl example.com'}
    assert rows[0]['error'] == antigravity.DENIED_TEXT


def check_partly_denied_turn_keeps_the_reply_and_lists_each_denial(cli, tmp_path, monkeypatch):
    monkeypatch.setenv('AGY_TEST', 'partial_denied')
    events = collect(run(tmp_path))
    rows = tools(events)
    assert [(row['name'], row['code']) for row in rows] == [
        ('run_command', 'antigravity_denied_action'), ('download_url', 'antigravity_denied_action')]
    assert rows[1]['arguments'] == {'displayName': 'Download'}
    assert body(events) == 'Done without the download.'


def check_empty_reply_keeps_the_steps_it_already_took(cli, tmp_path, monkeypatch):
    monkeypatch.setenv('AGY_TEST', 'empty')
    events, error = collect_partial(run(tmp_path))
    assert error.code == 'antigravity_empty'
    assert [(row['name'], row['status']) for row in tools(events)] == [('read_file', 'complete')]


def test_native_rows_never_carry_the_bridge_token():
    from opendirector.agent.native import redacted

    token = 'tok-' + 'x' * 40
    state = {'redact': lambda text: redacted(text, {'apiKey': 'key-9'}, token)}
    output = 'a' * (antigravity.RESULT_LIMIT - 10) + token + ' key-9'
    [row] = antigravity.events({'event': 'step_update', 'step_update': {
        'conversation_id': 'c', 'step_index': 1, 'state': 'ERROR', 'step_type': 'tool',
        'tool_info': {'name': 'run_command', 'parameters': {'CommandLine': f'echo {token}'},
                      'output': output, 'error': {'message': f'bad {token} key-9'}}}}, state)
    assert 'tok-' not in json.dumps(row) and 'key-9' not in json.dumps(row)


RECORDED = Path(__file__).resolve().parents[2] / 'fixtures' / 'antigravity'


def replay(name):
    state, rows = {}, {}
    for line in (RECORDED / f'{name}.jsonl').read_text(encoding='utf-8').splitlines():
        record = json.loads(line)
        if 'native' in record:
            produced = antigravity.events(record['native'], state)
        else:
            antigravity.note_bridge(record, state)
            produced = [record]
        rows.update((event['id'], event) for event in produced if event['type'] == 'tool')
    return list(rows.values()), state.get('failure')


def test_recorded_success_shows_each_call_once():
    check_recorded_success_shows_each_call_once()
    check_recorded_nonzero_exit_is_failed()
    check_recorded_denial_after_a_bridge_call_is_listed_once()
    check_recorded_denied_empty_turn_keeps_the_denied_row()


def check_recorded_success_shows_each_call_once():
    rows, failure = replay('success')
    assert failure is None
    assert [(row['name'], row['status']) for row in rows] == [
        ('run_command', 'complete'), ('run_command', 'complete'),
        ('opendirector project show', 'complete'), ('opendirector model list', 'complete'),
        ('read_file', 'complete'), ('write_file', 'complete'), ('write_file', 'complete'),
        *[('opendirector canvas text create', 'complete')] * 8]
    assert [row['arguments'] for row in rows[:2]] == [
        {'CommandLine': 'ls -la'}, {'CommandLine': 'opendirector capabilities'}]
    assert all(set(row['arguments']) <= {'Path', 'StartLine', 'EndLine'}
               for row in rows if row['name'] in ('read_file', 'write_file'))


def check_recorded_nonzero_exit_is_failed():
    [row], failure = replay('exit')
    assert failure is None
    assert row['status'] == 'failed'
    assert row['error'].startswith('Command exited with code 1: ls: /no/such/dir')


def check_recorded_denial_after_a_bridge_call_is_listed_once():
    rows, failure = replay('steps-then-denied')
    assert [(row['name'], row['status'], row.get('code')) for row in rows] == [
        ('opendirector project show', 'complete', None),
        ('run_command', 'failed', 'antigravity_denied_action')]
    assert rows[1]['arguments'] == {'CommandLine': 'curl -sI https://example.com'}
    assert failure.code == 'antigravity_denied'


def check_recorded_denied_empty_turn_keeps_the_denied_row():
    rows, failure = replay('denied-empty')
    assert [(row['name'], row.get('code')) for row in rows] == [('run_command', 'antigravity_denied_action')]
    assert failure.code == 'antigravity_denied'


def test_denied_action_names_are_redacted():
    state = {'redact': lambda text: text.replace('tok-1', '[redacted]')}
    rows = antigravity.events({'event': 'result', 'result': {
        'status': 'SUCCESS', 'response': 'done', 'conversation_id': 'c',
        'denied_actions': [{'action': 'command', 'display_name': 'curl tok-1'}]}}, state)
    assert 'tok-1' not in json.dumps(rows)


PREVIEW, EXPORT, FINAL = '正在渲染预览…\n', '正在导出成片…\n', '成片已完成。'


def response_step(index, text):
    return {'event': 'step_update', 'step_update': {
        'step_index': index, 'step_type': 'agent_response', 'state': 'DONE', 'text_delta': text}}


def render_step(index):
    return {'event': 'step_update', 'step_update': {
        'step_index': index, 'step_type': 'tool', 'state': 'DONE', 'tool_name': 'run_command',
        'tool_info': {'name': 'run_command', 'parameters': {'CommandLine': 'ffmpeg -i in.mov out.mp4'}}}}


def bridge_row(status):
    return {'type': 'tool', 'id': 'cli:1', 'name': 'opendirector asset import', 'status': status}


def wake_step(index):
    return {'event': 'step_update', 'step_update': {
        'step_index': index, 'step_type': 'system_message', 'state': 'DONE'}}


def play(steps, response, **result):
    state, events, text, offsets = {}, [], '', {}
    for raw in [*steps, {'event': 'result', 'result': {'status': 'SUCCESS', 'response': response, **result}}]:
        if raw.get('type') == 'tool':
            antigravity.note_bridge(raw, state)
            produced = [raw]
        else:
            produced = antigravity.events(raw, state)
        for event in produced:
            events.append(event)
            if event['type'] == 'tool':
                offsets.setdefault(event['id'], len(text))
            else:
                text = body([{'type': 'delta', 'text': text}, event])
    assert all(offset <= len(text) for offset in offsets.values())
    return events, text, text[max(offsets.values(), default=0):].strip()


def test_background_progress_stays_out_of_the_final_reply():
    rendered = [render_step(1), response_step(2, PREVIEW), wake_step(3), render_step(4), response_step(5, EXPORT)]
    for steps, narration in [
        ([*rendered, wake_step(6), render_step(7), response_step(8, FINAL)], [PREVIEW, EXPORT]),
        ([*rendered, wake_step(6), response_step(8, FINAL)], [PREVIEW]),
        ([response_step(2, PREVIEW), wake_step(3), response_step(5, EXPORT), wake_step(6),
          response_step(8, FINAL)], []),
        ([response_step(1, '\n'), render_step(2), response_step(3, EXPORT), wake_step(4),
          response_step(5, FINAL)], []),
    ]:
        joined = ''.join(raw['step_update'].get('text_delta', '') for raw in steps)
        for response, reply in [(joined, FINAL), (FINAL, FINAL), (joined + '共 30 秒。', FINAL + '共 30 秒。')]:
            _, text, shown = play(steps, response)
            assert shown == reply
            assert [part for part in (PREVIEW, EXPORT) if part.strip() in text] == narration


def test_joined_result_does_not_rewrite_the_streamed_reply():
    parts = [response_step(1, 'First part.\n'), response_step(2, 'Second part.')]
    for steps, response in [
        (parts, 'First part.\nSecond part.'),
        (parts[1:], '\nSecond part.\n'),
        ([parts[0], render_step(2), response_step(3, 'Second part.')], 'First part.\n\nSecond part.\n'),
        ([parts[0], wake_step(2)], 'First part.'),
    ]:
        events, text, _ = play(steps, response)
        assert not [event for event in events if event['type'] == 'replace']
        assert text.split() == response.split()


def test_a_result_that_differs_from_the_stream_keeps_the_whole_reply():
    opening = [response_step(1, 'First note.\n'), response_step(2, 'Second note.\n'), render_step(3)]
    for streamed, reply in [('It has two nodes.', 'The project has three nodes.'), ('成片\ufffd\ufffd成。', FINAL)]:
        for response in (reply, f'First note.\nSecond note.\n{reply}'):
            _, text, shown = play([*opening, response_step(4, streamed)], response)
            assert shown == reply
            assert text.split()[:4] == ['First', 'note.', 'Second', 'note.']
    _, _, shown = play([*opening, response_step(4, 'Streamed reply.')], 'First note.\nSecond note.')
    assert shown == 'Streamed reply.'


def test_a_denial_reported_with_the_result_stays_above_the_reply():
    denied = {'denied_actions': [{'action': 'download_url', 'display_name': 'Download'}]}
    note, reply = response_step(1, 'Checking.\n'), response_step(3, 'Done without the download.')
    for steps, narration in [([note, render_step(2), reply], 'Checking.'), ([reply], ''), ([], '')]:
        events, text, shown = play(steps, 'Done without the download.', **denied)
        assert shown == 'Done without the download.'
        assert text.split() == f'{narration} Done without the download.'.split()
        assert [event['code'] for event in events if event.get('code')] == ['antigravity_denied_action']


def test_a_garbled_or_cut_step_never_hides_part_of_the_result():
    joined = f'I will render it.\n{PREVIEW}{FINAL}'
    for note in ('I will ren\ufffder it.\n', 'I will render'):
        for boundary in (render_step(4), wake_step(4)):
            steps = [response_step(1, note), render_step(2), response_step(3, PREVIEW), boundary, response_step(5, FINAL)]
            assert play(steps, joined)[2] == joined
    steps = [response_step(1, 'I will render it.\n'), render_step(2), response_step(3, PREVIEW), wake_step(4),
             response_step(5, '成片\ufffd\ufffd成。')]
    assert play(steps, joined)[2] == FINAL


def test_the_first_event_of_the_newest_row_marks_where_the_reply_starts():
    note, reply = response_step(1, 'Importing now.\n'), response_step(4, FINAL)
    for steps, narration in [
        ([note, bridge_row('running'), bridge_row('complete'), response_step(2, PREVIEW), wake_step(3), reply], 'Importing now.'),
        ([bridge_row('running'), note, bridge_row('complete'), wake_step(3), reply], ''),
        ([render_step(1), response_step(2, PREVIEW), render_step(1), wake_step(3), reply], ''),
    ]:
        joined = ''.join(raw['step_update'].get('text_delta', '') for raw in steps if 'step_update' in raw)
        _, text, shown = play(steps, joined)
        assert shown == FINAL
        assert text.split() == f'{narration} {FINAL}'.split()
        assert text == text.lstrip()


def test_a_wake_without_new_text_keeps_the_streamed_opening():
    denied = {'denied_actions': [{'action': 'download_url', 'display_name': 'Download'}]}
    for before, narration in [([], ''), ([response_step(1, 'I will render it.\n'), render_step(2)], 'I will render it.\n')]:
        for opening, end, rest in [('Results:', '', '\n- A\n- B'), ('Results:', '\n', '- A\n- B'), ('Rendering…', '\n', 'Done.')]:
            steps = [*before, response_step(3, opening + end), wake_step(4)]
            for extra in ({}, denied):
                _, _, shown = play(steps, f'{narration}{opening}{end}{rest}\n', **extra)
                assert shown == f'{opening}\n{rest.strip()}'
            assert play(steps, f'{narration}{opening}\n')[2] == opening
    steps = [render_step(1), response_step(2, PREVIEW), wake_step(3), response_step(4, 'Results:'), wake_step(5)]
    assert play(steps, f'{PREVIEW}Results:\n- A')[2] == 'Results:\n- A'


def test_new_text_after_a_wake_replaces_the_progress_note():
    steps = [render_step(1), response_step(2, PREVIEW), wake_step(3), response_step(4, '成片'), response_step(4, '已完成。')]
    assert play(steps, PREVIEW + FINAL)[2] == FINAL
    steps = [render_step(1), response_step(2, PREVIEW), wake_step(3), response_step(4, FINAL), wake_step(5)]
    assert play(steps, PREVIEW + FINAL)[2] == FINAL


def test_a_reply_only_in_the_result_does_not_repeat_the_text_above_the_row():
    for note in ('Checking.', 'Checking.\n'):
        steps = [response_step(1, note), render_step(2)]
        for waiting in ([], [wake_step(3)]):
            assert play([*steps, *waiting], 'Checking.\nDone.')[2] == 'Done.'
        assert play([*steps, response_step(3, PREVIEW), wake_step(4)], 'Checking.\nDone.')[2] == 'Done.'


def test_whitespace_inside_a_step_can_be_corrected():
    note = [response_step(1, 'Checking.\n'), render_step(2)]
    for before, prefix in [([], ''), (note, 'Checking.\n'), (note, ''),
                           ([*note, response_step(3, 'Waiting.\n'), wake_step(4)], 'Checking.\nWaiting.\n')]:
        for streamed, reply in [('Use 1 0', 'Use 10.'), ('Use 10', 'Use 1 0'), ('- a - b', '- a\n- b')]:
            _, _, shown = play([*before, response_step(5, streamed)], prefix + reply)
            assert shown == reply


def test_a_result_with_only_the_last_step_keeps_the_streamed_reply():
    answer = [response_step(2, 'Done. The clip has two scenes.\n'), response_step(3, 'Anything else?\n')]
    for before in ([], [render_step(1)], [response_step(0, 'Done.\n'), render_step(1)]):
        events, _, shown = play([*before, *answer], 'Anything else?\n')
        assert shown.split() == 'Done. The clip has two scenes. Anything else?'.split()
        assert not [event for event in events if event['type'] == 'replace']
    _, _, shown = play([response_step(0, 'Done'), render_step(1), response_step(2, 'Done rendering.')], 'Done rendering.')
    assert shown == 'Done rendering.'


def test_a_wake_inside_a_step_does_not_cut_it():
    steps = [render_step(1), response_step(2, 'The clip '), wake_step(3), response_step(2, 'is ready.')]
    assert play(steps, 'The clip is ready.')[2] == 'The clip is ready.'
    assert play(steps, 'The clip is ready.\nEnjoy.')[2] == 'The clip is ready.\nEnjoy.'
    assert play([*steps, wake_step(4), response_step(5, FINAL)], f'The clip is ready.\n{FINAL}')[2] == FINAL
    steps = [render_step(1), response_step(2, 'The clip'), wake_step(3), response_step(2, ' '), response_step(2, 'is ready.')]
    assert play(steps, 'The clip is ready.')[2] == 'The clip is ready.'
    steps = [render_step(1), response_step(2, 'Rendering…'), wake_step(3), response_step(2, '\n')]
    assert play(steps, 'Rendering…\nDone.')[2] == 'Rendering…\nDone.'
    assert play([*steps, response_step(4, 'Done.')], 'Rendering…\nDone.')[2] == 'Done.'


def test_an_uncertain_match_keeps_the_whole_result():
    for steps, response in [
        ([render_step(1), response_step(2, 'Use 1'), wake_step(3)], 'Use 10.'),
        ([response_step(1, 'Use 1'), render_step(2), response_step(3, 'Wait.')], 'Use 10.'),
        ([render_step(1), response_step(2, 'Ren\ufffder.\n'), wake_step(3)], 'Render.\nDone.'),
        ([response_step(1, 'Ren\ufffder.\n'), render_step(2)], 'Render.\nDone.'),
        ([response_step(1, 'Use 1'), render_step(2)], 'Use 10.'),
        ([render_step(1), response_step(2, 'Draft.'), response_step(3, '\n')], 'Done.'),
        ([render_step(1), response_step(2, 'Done.')], 'Import failed.\nDone.'),
    ]:
        for end in ('', '\n'):
            assert play(steps, response + end)[2] == response


def test_a_step_that_continues_after_a_row_stays_split_there():
    steps = [response_step(1, 'I will '), render_step(2), response_step(1, 'do it.')]
    for extra in ({}, {'denied_actions': [{'action': 'download_url', 'display_name': 'Download'}]}):
        _, text, shown = play(steps, 'I will do it.', **extra)
        assert (text, shown) == ('I will do it.', 'do it.')
    assert play(steps, 'Something else.')[1:] == ('I will \n\nSomething else.', 'Something else.')


def test_a_result_that_completes_the_last_step_keeps_it_whole():
    for before in ([], [render_step(1)]):
        for note, response in [('Use 1', 'Use 1 0.'), ('The clip is', 'The clip is ready.'),
                               ('The clip is ready.', 'The clip is ready. It is 10 seconds long.')]:
            assert play([*before, response_step(2, note), wake_step(3)], response)[2] == response
    steps = [response_step(1, 'Done.\n'), render_step(2), response_step(3, 'Done. It has')]
    assert play(steps, 'Done. It has three clips.')[2] == 'Done. It has three clips.'


def test_steps_match_whatever_whitespace_joins_them():
    for end, join in [('', '\n'), ('\n', ''), ('\n', '\n'), ('', '\n\n')]:
        notes = [response_step(1, f'Checking.{end}'), render_step(2), response_step(3, f'Rendering…{end}'), wake_step(4)]
        joined = f'Checking.{end}{join}Rendering…{end}{join}'
        for lead in ('', '\n'):
            assert play(notes, f'{lead}{joined}Done.')[2].split() == ['Rendering…', 'Done.']
            events, _, shown = play([*notes, response_step(5, f'Part A.{end}'), response_step(6, f'Part B.{end}')],
                                    f'{lead}{joined}Part A.{end}{join}Part B.')
            assert shown.split() == ['Part', 'A.', 'Part', 'B.']
            assert [event['text'] for event in events if event['type'] == 'replace'] == [
                f'Checking.{end}\n\nPart A.{end}\n\nPart B.{end}']


def test_a_result_that_extends_the_last_step_keeps_the_earlier_answer():
    answer = [response_step(2, 'The clip has two scenes.\n'), response_step(3, 'Anything')]
    for before in ([], [render_step(1)]):
        assert play([*before, *answer], 'Anything else?')[2].split() == 'The clip has two scenes. Anything else?'.split()


def test_a_new_opening_in_the_result_is_kept():
    for before in ([], [response_step(1, 'Checking.\n'), render_step(2)], [render_step(1), response_step(2, 'Wait.\n'), wake_step(3)]):
        steps = [*before, response_step(4, 'Part A.\n'), response_step(5, 'Done.\n')]
        for response in ('Import failed.\nDone.', 'Import failed. Done.', 'Part A.\nPart X.\nDone.'):
            assert play(steps, response + '\n')[2] == response
