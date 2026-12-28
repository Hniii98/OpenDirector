from __future__ import annotations

import argparse
from io import BytesIO
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import UUID, uuid5

HERE = Path(__file__).resolve().parents[1]

from fastapi.testclient import TestClient
from PIL import Image
from opendirector.agent import memory as agent_memory
from opendirector.domain.memory import MemoryEvidence, MemoryRecord, MemoryScope
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector.infrastructure.memory_store import MemoryStore
from opendirector.infrastructure.model_configs import ModelConfigs
from opendirector_api import agent
from opendirector_api.main import create_app

PROJECT_ID = UUID('22222222-2222-4222-8222-222222222222')
PROJECT_NAME = 'M12 Net Benefit Calibration'
MEMORY_MARKER = 'image → Model X'
IMAGE_NAME = 'm12-shot.png'
IMAGE_SIZE = (64, 48)
IMAGE_COLOR = (200, 30, 30)
TASKS = (
    {'prompt': 'Plan the storyboard using the saved image preference.', 'correction': False},
    {'prompt': 'Confirm the image model for the next shot.', 'correction': False},
    {'prompt': 'That is wrong; use the saved image model for the final render.', 'correction': True},
    {'prompt': 'Summarize what the saved preference contributed.', 'correction': False},
    {'prompt': 'Attach the referenced shot image and confirm the model.', 'correction': False, 'image': True},
)
CORRECTION_PATTERN = re.compile(r'^\s*(that is wrong|wrong|incorrect|不对|错了|纠正)\b', re.IGNORECASE)
MODEL_CONFIG = {
    'id': '00000000-0000-4000-8000-000000000001',
    'modelId': 'fixture-model',
    'kind': 'agent',
    'url': 'http://127.0.0.1:1/v1',
    'connectionType': 'api',
    'protocol': 'openai',
    'authMode': 'none',
    'apiKey': '',
    'inputModalities': ['text', 'image'],
}


def _seed_record(project_id):
    return MemoryRecord(
        seq=1,
        id=UUID('33333333-3333-4333-8333-333333333333'),
        projectId=project_id,
        kind='preference',
        status='active',
        scope=MemoryScope(),
        subject='model.image',
        text=MEMORY_MARKER,
        summary=MEMORY_MARKER,
        evidence=(MemoryEvidence(
            turnId=UUID('44444444-4444-4444-8444-444444444444'),
            conversationId=uuid5(project_id, 'assistant'),
            configFingerprint=agent_memory.turn_config_fingerprint(
                'default', MODEL_CONFIG, policy_enabled=True),
            source='preference-change',
        ),),
        confidence=0.9,
        source='deterministic:v1:preference-change',
        createdAt='2026-01-01T00:00:00Z',
        updatedAt='2026-01-01T00:00:00Z',
    )


def _project_directory(root, project_id):
    for folder in (root / 'projects').iterdir():
        manifest = folder / 'project.json'
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if str(data.get('id')) == str(project_id):
            return folder
    raise AssertionError('project directory missing')


async def _empty_skills(*args):
    return []


def _frames(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]


async def _fixture_stream(self, run):
    capture = _fixture_stream.capture
    capture['modelCalls'] += 1
    content = str(run.messages[-1].get('content') or '')
    injected = content.startswith('<memory')
    memory_ok = injected and MEMORY_MARKER in content
    task = next((item for item in TASKS if item['prompt'] in content), None)
    if task is None:
        raise AssertionError('fixture received an unknown prompt')
    images = tuple(getattr(run, 'image_attachments', ()) or ())
    state = {
        'turnId': str(run.turn_id),
        'prompt': task['prompt'],
        'correction': task['correction'],
        'inputBytes': len(content.encode('utf-8')),
        'inputMessagesBytes': len(json.dumps(
            run.messages, ensure_ascii=False, sort_keys=True).encode('utf-8')),
        'memoryInjected': injected,
        'memoryContainsPreference': memory_ok,
        'imageAttachments': len(images),
        'imageAttachmentBytes': sum(item.bytes for item in images),
        'tools': [],
    }
    capture['turns'].append(state)

    def tool(call_id, name, arguments, *, failed=False):
        state['tools'].append({
            'id': call_id,
            'name': name,
            'arguments': arguments,
            'status': 'failed' if failed else 'complete',
        })
        events = [{
            'type': 'tool',
            'id': call_id,
            'name': name,
            'status': 'running',
            'arguments': arguments,
        }]
        if failed:
            events.append({
                'type': 'tool',
                'id': call_id,
                'name': name,
                'status': 'failed',
                'error': 'fixture_memory_missing',
                'arguments': arguments,
            })
        else:
            events.append({
                'type': 'tool',
                'id': call_id,
                'name': name,
                'status': 'complete',
                'arguments': arguments,
            })
        return events

    index = TASKS.index(task)
    if index == 0:
        if memory_ok:
            text = 'Using the remembered image model Model X.'
        else:
            for attempt in (1, 2):
                for event in tool(
                    f'read-{run.turn_id}-{attempt}',
                    'read_project',
                    {'path': 'storyboard'},
                ):
                    yield event
            for event in tool(
                f'observation-{run.turn_id}',
                'observation_record',
                {'purpose': 'composition', 'structured': {'summary': 'centered portrait'}},
            ):
                yield event
            text = 'Image model unknown; re-checking project and composition.'
    elif index == 1:
        if memory_ok:
            text = 'Confirmed Model X from memory.'
        else:
            for attempt in (1, 2):
                for event in tool(
                    f'read-{run.turn_id}-{attempt}',
                    'read_project',
                    {'path': 'storyboard'},
                ):
                    yield event
            for event in tool(
                f'observation-{run.turn_id}',
                'observation_record',
                {'purpose': 'composition', 'structured': {'summary': 'centered portrait'}},
            ):
                yield event
            for event in tool(
                f'verify-{run.turn_id}',
                'verify_project',
                {'stage': 'next-shot'},
                failed=True,
            ):
                yield event
            text = 'Image model still unknown; verification failed.'
    elif index == 2:
        if memory_ok:
            text = 'Corrected using Model X from memory.'
        else:
            for event in tool(
                f'verify-{run.turn_id}',
                'verify_project',
                {'stage': 'final-render'},
                failed=True,
            ):
                yield event
            text = 'Correction could not be applied without the saved image model.'
    elif index == 3:
        text = ('Final summary: Model X applied from memory.' if memory_ok
                else 'Final summary: no saved memory available.')
    else:
        if images:
            text = ('Image attached and Model X confirmed from memory.' if memory_ok
                    else 'Image attached; no saved memory available.')
        else:
            text = 'Image attachment was not selected.'
    yield {'type': 'delta', 'text': text}


def _patch_agent():
    original_stream = agent.AgentRuntimes.stream
    original_available = agent.runtime_available
    original_skills = agent.skills
    original_resolve = ModelConfigs.resolve

    def resolve(self, config_id, kind, **_kwargs):
        return dict(
            MODEL_CONFIG,
            id=str(config_id) if config_id not in (None, 'None', '') else MODEL_CONFIG['id'],
        )

    agent.runtime_available = lambda runtime: runtime == 'default'
    agent.skills = _empty_skills
    ModelConfigs.resolve = resolve
    return original_stream, original_available, original_skills, original_resolve


def _restore_agent(original_stream, original_available, original_skills, original_resolve):
    agent.AgentRuntimes.stream = original_stream
    agent.runtime_available = original_available
    agent.skills = original_skills
    ModelConfigs.resolve = original_resolve


def _create_image_asset(client, base):
    buffer = BytesIO()
    Image.new('RGB', IMAGE_SIZE, IMAGE_COLOR).save(buffer, format='PNG')
    raw = buffer.getvalue()
    handle = str(uuid5(PROJECT_ID, 'image-upload'))
    uploaded = client.put(
        base + '/uploads/' + handle,
        content=raw,
        headers={'X-Asset-Name': IMAGE_NAME},
    )
    if uploaded.status_code != 200:
        raise AssertionError(f'image upload failed: {uploaded.text}')
    imported = client.post(base + '/commands', json={
        'type': 'asset.import',
        'commandId': str(uuid5(PROJECT_ID, 'image-import')),
        'projectId': str(PROJECT_ID),
        'payload': {'uploadHandle': handle, 'name': IMAGE_NAME, 'expectedKind': 'image'},
    })
    if imported.status_code != 200:
        raise AssertionError(f'image import failed: {imported.text}')
    return {
        'assetId': str(imported.json()['changed'][0]['id']),
        'name': IMAGE_NAME,
        'mimeType': 'image/png',
        'width': IMAGE_SIZE[0],
        'height': IMAGE_SIZE[1],
        'sourceBytes': len(raw),
    }


def _create_template(root):
    client_headers = {
        'X-OpenDirector-Request': '1',
        'X-OpenDirector-Session': '55555555-5555-4555-8555-555555555555',
    }
    previous = os.environ.get('OPENDIRECTOR_MEMORY')
    os.environ['OPENDIRECTOR_MEMORY'] = 'off'
    try:
        with TestClient(create_app(LocalProjects(root)), headers=client_headers) as client:
            base = f'/api/creation/projects/{PROJECT_ID}'
            created = client.post(base + '/commands', json={
                'type': 'project.create',
                'projectId': str(PROJECT_ID),
                'commandId': str(uuid5(PROJECT_ID, 'create')),
                'payload': {'name': PROJECT_NAME},
            })
            if created.status_code != 200 or created.json().get('status') != 'applied':
                raise AssertionError(f'project creation failed: {created.text}')
            directory = _project_directory(root, PROJECT_ID)
            MemoryStore(directory).append_record(_seed_record(PROJECT_ID))
            opened = client.post(base + '/open')
            if opened.status_code != 200:
                raise AssertionError(f'project open failed: {opened.text}')
            asset = _create_image_asset(client, base)
            released = client.delete('/api/creation/sessions/55555555-5555-4555-8555-555555555555')
            if released.status_code != 200:
                raise AssertionError(f'project release failed: {released.text}')
            return asset
    finally:
        if previous is None:
            os.environ.pop('OPENDIRECTOR_MEMORY', None)
        else:
            os.environ['OPENDIRECTOR_MEMORY'] = previous


def _tool_key(tool):
    return tool['name'] + '|' + json.dumps(tool['arguments'], sort_keys=True, ensure_ascii=False)


def _median(values):
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[middle], 3)
    return round((ordered[middle - 1] + ordered[middle]) / 2, 3)


def _run_mode(template_root, destination, mode, image_asset_id):
    shutil.copytree(template_root, destination)
    capture = {'turns': [], 'modelCalls': 0}
    _fixture_stream.capture = capture
    original_stream = agent.AgentRuntimes.stream
    agent.AgentRuntimes.stream = _fixture_stream
    previous = os.environ.get('OPENDIRECTOR_MEMORY')
    previous_attachments = os.environ.get('OPENDIRECTOR_IMAGE_ATTACHMENTS')
    os.environ['OPENDIRECTOR_MEMORY'] = mode
    os.environ['OPENDIRECTOR_IMAGE_ATTACHMENTS'] = 'on'
    headers = {
        'X-OpenDirector-Request': '1',
        'X-OpenDirector-Session': f'66666666-6666-4666-8666-{1 if mode == "off" else 2:012d}',
    }
    try:
        with TestClient(create_app(LocalProjects(destination)), headers=headers) as client:
            base = f'/api/creation/projects/{PROJECT_ID}'
            opened = client.post(base + '/open')
            if opened.status_code != 200:
                raise AssertionError(f'project open failed: {opened.text}')
            assistant = base + '/assistant'
            conversation = client.get(assistant)
            if conversation.status_code != 200:
                raise AssertionError(f'conversation lookup failed: {conversation.text}')
            conversation_id = conversation.json()['conversationId']
            directory = _project_directory(destination, PROJECT_ID)
            turns = []
            conversation_messages = []
            for index, task in enumerate(TASKS):
                turn_id = str(uuid5(PROJECT_ID, f'turn-{index}'))
                payload = {
                    'id': turn_id,
                    'runtime': 'default',
                    'conversationId': conversation_id,
                    'text': task['prompt'],
                }
                if task.get('image'):
                    payload['modelId'] = MODEL_CONFIG['id']
                    payload['assets'] = [image_asset_id]
                started = time.perf_counter()
                response = client.post(assistant + '/turns', json=payload)
                latency_ms = (time.perf_counter() - started) * 1000.0
                if response.status_code != 200:
                    raise AssertionError(f'turn failed: {response.text}')
                events = _frames(response)
                end = events[-1]
                messages = end['conversation']['messages']
                reply = messages[-1]
                conversation_messages = messages
                captured = next(item for item in capture['turns'] if item['turnId'] == turn_id)
                timing_path = directory / 'agent-runs' / 'timing' / f'{turn_id}.json'
                timing = json.loads(timing_path.read_text(encoding='utf-8'))
                memory_audit = timing.get('memory') or {}
                envelope = memory_audit.get('envelope') or {}
                attachment_audit = timing.get('attachment') or {}
                failed_tools = [item for item in captured['tools'] if item['status'] == 'failed']
                failed = reply.get('status') != 'complete' or bool(reply.get('error')) or bool(failed_tools)
                turns.append({
                    'turnId': turn_id,
                    'prompt': task['prompt'],
                    'correction': task['correction'],
                    'replyStatus': reply.get('status'),
                    'replyError': reply.get('error'),
                    'replyText': str(reply.get('text') or ''),
                    'inputBytes': captured['inputBytes'],
                    'inputMessagesBytes': captured['inputMessagesBytes'],
                    'outputBytes': len(str(reply.get('text') or '').encode('utf-8')),
                    'memoryInjected': captured['memoryInjected'],
                    'memoryContainsPreference': captured['memoryContainsPreference'],
                    'memoryAuditPresent': bool(memory_audit),
                    'memoryEnvelopeBytes': int(envelope.get('bytes') or 0),
                    'memoryEnvelopeInjected': bool(envelope.get('injected')),
                    'attachmentAuditPresent': bool(attachment_audit),
                    'attachmentEnabled': bool(attachment_audit.get('enabled')),
                    'attachmentReason': str(attachment_audit.get('reason') or ''),
                    'attachmentSelectedCount': int(attachment_audit.get('selectedCount') or 0),
                    'attachmentTotalBytes': int(attachment_audit.get('totalBytes') or 0),
                    'attachmentReserveBytes': int(attachment_audit.get('reserveBytes') or 0),
                    'fixtureAttachmentCount': captured['imageAttachments'],
                    'fixtureAttachmentBytes': captured['imageAttachmentBytes'],
                    'turnLatencyMs': round(latency_ms, 3),
                    'tools': captured['tools'],
                    'failed': failed,
                })
            statuses = [message.get('status') for message in conversation_messages
                        if message.get('role') == 'assistant']
            user_texts = [str(message.get('text') or '') for message in conversation_messages
                          if message.get('role') == 'user']
            tool_calls = [tool for turn in turns for tool in turn['tools']]
            observation_calls = [tool for tool in tool_calls if tool['name'] == 'observation_record']
            non_observation_calls = [tool for tool in tool_calls if tool['name'] != 'observation_record']
            tool_keys = [_tool_key(tool) for tool in tool_calls]
            observation_keys = [_tool_key(tool) for tool in observation_calls]
            non_observation_keys = [_tool_key(tool) for tool in non_observation_calls]
            correction_turns = sum(1 for turn in turns if turn['correction'])
            user_correction_turns = sum(
                1 for text in user_texts if CORRECTION_PATTERN.match(text)
            )
            failed_turns = sum(1 for turn in turns if turn['failed'])
            correction_or_failed_turns = sum(
                1 for turn in turns if turn['correction'] or turn['failed']
            )
            return {
                'mode': mode,
                'env': {
                    'OPENDIRECTOR_MEMORY': mode,
                    'OPENDIRECTOR_IMAGE_ATTACHMENTS': 'on',
                },
                'turns': turns,
                'samples': {'turns': len(turns)},
                'inputBytes': sum(turn['inputBytes'] for turn in turns),
                'inputMessagesBytes': sum(turn['inputMessagesBytes'] for turn in turns),
                'outputBytes': sum(turn['outputBytes'] for turn in turns),
                'memoryEnvelopeBytes': sum(turn['memoryEnvelopeBytes'] for turn in turns),
                'memoryInjectedTurns': sum(1 for turn in turns if turn['memoryInjected']),
                'memoryEnvelopeInjectedTurns': sum(1 for turn in turns if turn['memoryEnvelopeInjected']),
                'memoryAuditTurns': sum(1 for turn in turns if turn['memoryAuditPresent']),
                'attachmentAuditTurns': sum(1 for turn in turns if turn['attachmentAuditPresent']),
                'attachmentEnabledTurns': sum(1 for turn in turns if turn['attachmentEnabled']),
                'attachmentSelectedCount': sum(turn['attachmentSelectedCount'] for turn in turns),
                'attachmentTotalBytes': sum(turn['attachmentTotalBytes'] for turn in turns),
                'attachmentReserveBytes': sum(turn['attachmentReserveBytes'] for turn in turns),
                'fixtureAttachmentCount': sum(turn['fixtureAttachmentCount'] for turn in turns),
                'fixtureAttachmentBytes': sum(turn['fixtureAttachmentBytes'] for turn in turns),
                'turnLatencyMs': [turn['turnLatencyMs'] for turn in turns],
                'toolCalls': len(tool_calls),
                'observationCalls': len(observation_calls),
                'repeatedToolCalls': len(non_observation_calls) - len(set(non_observation_keys)),
                'repeatedObservationCalls': len(observation_calls) - len(set(observation_keys)),
                'repeatedCallsTotal': len(tool_calls) - len(set(tool_keys)),
                'modelCalls': capture['modelCalls'],
                'extraModelCalls': capture['modelCalls'] - len(turns),
                'userCorrectionTurns': user_correction_turns,
                'definitionCorrectionTurns': correction_turns,
                'failedTurns': failed_turns,
                'correctionOrFailedTurns': correction_or_failed_turns,
                'assistantStatuses': statuses,
            }
    finally:
        agent.AgentRuntimes.stream = original_stream
        if previous is None:
            os.environ.pop('OPENDIRECTOR_MEMORY', None)
        else:
            os.environ['OPENDIRECTOR_MEMORY'] = previous
        if previous_attachments is None:
            os.environ.pop('OPENDIRECTOR_IMAGE_ATTACHMENTS', None)
        else:
            os.environ['OPENDIRECTOR_IMAGE_ATTACHMENTS'] = previous_attachments


def _aggregate(mode_results, mode):
    keys = [
        'inputBytes',
        'inputMessagesBytes',
        'outputBytes',
        'memoryEnvelopeBytes',
        'memoryInjectedTurns',
        'memoryEnvelopeInjectedTurns',
        'memoryAuditTurns',
        'attachmentAuditTurns',
        'attachmentEnabledTurns',
        'attachmentSelectedCount',
        'attachmentTotalBytes',
        'attachmentReserveBytes',
        'fixtureAttachmentCount',
        'fixtureAttachmentBytes',
        'toolCalls',
        'observationCalls',
        'repeatedToolCalls',
        'repeatedObservationCalls',
        'repeatedCallsTotal',
        'modelCalls',
        'extraModelCalls',
        'userCorrectionTurns',
        'definitionCorrectionTurns',
        'failedTurns',
        'correctionOrFailedTurns',
        'assistantStatuses',
    ]
    first = mode_results[0]
    first_turns = [
        {key: value for key, value in turn.items() if key != 'turnLatencyMs'}
        for turn in first['turns']
    ]
    for other in mode_results[1:]:
        for key in keys:
            if first[key] != other[key]:
                raise AssertionError(f'{mode} repeat mismatch for {key}: {first[key]} != {other[key]}')
        other_turns = [
            {key: value for key, value in turn.items() if key != 'turnLatencyMs'}
            for turn in other['turns']
        ]
        if len(first_turns) != len(other_turns):
            raise AssertionError(
                f'{mode} repeat mismatch for turn count: {len(first_turns)} != {len(other_turns)}')
        for index, (first_turn, other_turn) in enumerate(zip(first_turns, other_turns)):
            if first_turn != other_turn:
                fields = sorted(
                    key for key in set(first_turn) | set(other_turn)
                    if first_turn.get(key) != other_turn.get(key)
                )
                raise AssertionError(
                    f'{mode} repeat mismatch for turn {index} {fields}: '
                    f'{first_turn} != {other_turn}')
    latencies = [value for result in mode_results for value in result['turnLatencyMs']]
    total_turns = sum(result['samples']['turns'] for result in mode_results)

    def per_turn(field):
        return [turn[field] for result in mode_results for turn in result['turns']]

    def total(field):
        return sum(result[field] for result in mode_results)

    return {
        'mode': mode,
        'samples': {'runs': len(mode_results), 'turns': total_turns},
        'inputBytes': {'total': total('inputBytes'), 'perTurn': per_turn('inputBytes')},
        'inputMessagesBytes': {
            'total': total('inputMessagesBytes'),
            'perTurn': per_turn('inputMessagesBytes'),
        },
        'outputBytes': {'total': total('outputBytes'), 'perTurn': per_turn('outputBytes')},
        'memoryEnvelopeBytes': {
            'total': total('memoryEnvelopeBytes'),
            'perTurn': per_turn('memoryEnvelopeBytes'),
            'injectedTurns': total('memoryEnvelopeInjectedTurns'),
            'memoryInjectedTurns': total('memoryInjectedTurns'),
            'auditTurns': total('memoryAuditTurns'),
        },
        'attachment': {
            'auditTurns': total('attachmentAuditTurns'),
            'enabledTurns': total('attachmentEnabledTurns'),
            'selectedCount': total('attachmentSelectedCount'),
            'selectedCountPerTurn': per_turn('attachmentSelectedCount'),
            'totalBytes': total('attachmentTotalBytes'),
            'totalBytesPerTurn': per_turn('attachmentTotalBytes'),
            'reserveBytes': total('attachmentReserveBytes'),
            'reserveBytesPerTurn': per_turn('attachmentReserveBytes'),
            'fixtureCount': total('fixtureAttachmentCount'),
            'fixtureBytes': total('fixtureAttachmentBytes'),
            'reasons': [
                turn['attachmentReason']
                for result in mode_results
                for turn in result['turns']
            ],
        },
        'turnLatencyMs': {
            'samples': latencies,
            'count': len(latencies),
            'median': _median(latencies),
            'mean': round(sum(latencies) / len(latencies), 3) if latencies else None,
            'min': min(latencies) if latencies else None,
            'max': max(latencies) if latencies else None,
        },
        'toolCalls': total('toolCalls'),
        'observationCalls': total('observationCalls'),
        'repeatedToolCalls': total('repeatedToolCalls'),
        'repeatedObservationCalls': total('repeatedObservationCalls'),
        'repeatedCallsTotal': total('repeatedCallsTotal'),
        'modelCalls': total('modelCalls'),
        'extraModelCalls': total('extraModelCalls'),
        'userCorrectionTurns': total('userCorrectionTurns'),
        'failedTurns': total('failedTurns'),
        'correctionOrFailedTurns': total('correctionOrFailedTurns'),
        'assistantStatuses': first['assistantStatuses'],
    }


def _delta(off, auto):
    return {
        'inputBytes': auto['inputBytes']['total'] - off['inputBytes']['total'],
        'inputMessagesBytes': auto['inputMessagesBytes']['total'] - off['inputMessagesBytes']['total'],
        'outputBytes': auto['outputBytes']['total'] - off['outputBytes']['total'],
        'memoryEnvelopeBytes': (
            auto['memoryEnvelopeBytes']['total'] - off['memoryEnvelopeBytes']['total']
        ),
        'medianTurnLatencyMs': round(auto['turnLatencyMs']['median'] - off['turnLatencyMs']['median'], 3),
        'repeatedToolCalls': auto['repeatedToolCalls'] - off['repeatedToolCalls'],
        'repeatedObservationCalls': (
            auto['repeatedObservationCalls'] - off['repeatedObservationCalls']
        ),
        'failedTurns': auto['failedTurns'] - off['failedTurns'],
        'userCorrectionTurns': auto['userCorrectionTurns'] - off['userCorrectionTurns'],
        'correctionOrFailedTurns': auto['correctionOrFailedTurns'] - off['correctionOrFailedTurns'],
        'attachmentSelectedCount': (
            auto['attachment']['selectedCount'] - off['attachment']['selectedCount']
        ),
        'attachmentTotalBytes': (
            auto['attachment']['totalBytes'] - off['attachment']['totalBytes']
        ),
        'attachmentReserveBytes': (
            auto['attachment']['reserveBytes'] - off['attachment']['reserveBytes']
        ),
    }


def _report_path(output):
    try:
        return output.relative_to(HERE).as_posix()
    except ValueError:
        return output.name


def _head_commit():
    try:
        output = subprocess.run(
            ['git', 'rev-parse', 'HEAD'],
            cwd=str(HERE),
            capture_output=True,
            text=True,
            check=True,
        )
        return output.stdout.strip()
    except Exception:
        return None


def run_calibration(*, runs=1):
    if runs < 1:
        raise ValueError('runs must be at least 1')
    originals = _patch_agent()
    workroot = Path(tempfile.mkdtemp(prefix='opendirector-m12-'))
    try:
        template = workroot / 'template'
        template.mkdir()
        image_attachment = _create_template(template)
        raw_runs = []
        off_results = []
        auto_results = []
        for run_index in range(runs):
            off = _run_mode(
                template,
                workroot / f'run-{run_index + 1}-off',
                'off',
                image_attachment['assetId'],
            )
            auto = _run_mode(
                template,
                workroot / f'run-{run_index + 1}-auto',
                'auto',
                image_attachment['assetId'],
            )
            off_results.append(off)
            auto_results.append(auto)
            raw_runs.append({'off': off, 'auto': auto})
        summary_off = _aggregate(off_results, 'off')
        summary_auto = _aggregate(auto_results, 'auto')
        report = {
            'headCommit': _head_commit(),
            'config': {
                'projectId': str(PROJECT_ID),
                'projectName': PROJECT_NAME,
                'modelConfig': dict(MODEL_CONFIG),
                'runtime': 'default',
                'memoryModes': ['off', 'auto'],
                'memoryMarker': MEMORY_MARKER,
                'imageAttachment': image_attachment,
                'tasks': [dict(task) for task in TASKS],
                'runs': runs,
            },
            'environment': {
                'python': platform.python_version(),
                'platform': platform.platform(),
                'switches': {
                    'off': {
                        'OPENDIRECTOR_MEMORY': 'off',
                        'OPENDIRECTOR_IMAGE_ATTACHMENTS': 'on',
                    },
                    'auto': {
                        'OPENDIRECTOR_MEMORY': 'auto',
                        'OPENDIRECTOR_IMAGE_ATTACHMENTS': 'on',
                    },
                },
                'note': 'Only OPENDIRECTOR_MEMORY differs between off and auto; both arms enable the same one-turn image attachment policy; each run uses a fresh copy of the same seeded isolated project and an opaque client session id.',
            },
            'fixture': {
                'kind': 'deterministic loopback AgentRuntimes.stream fixture',
                'providerCalls': 0,
                'hotPathExtraModelCalls': summary_auto['extraModelCalls'],
                'note': 'Memory envelope bytes, attachment audit bytes, prompt bytes, reply bytes and wall-clock latency come from the real app, persistence and timing files; the uploaded PNG image asset is encoded and selected by the real attachment path; tool/observation calls, repeated calls and failed turns come from the deterministic in-process fixture script events.',
            },
            'measurement': {
                'measured': [
                    'inputBytes (UTF-8 bytes of last user message content delivered to runtime)',
                    'inputMessagesBytes (UTF-8 bytes of serialized runtime messages)',
                    'outputBytes (UTF-8 bytes of persisted assistant reply text)',
                    'memoryEnvelopeBytes (timing audit memory.envelope.bytes)',
                    'attachmentSelectedCount (timing audit attachment.selectedCount)',
                    'attachmentTotalBytes (timing audit attachment.totalBytes)',
                    'attachmentReserveBytes (timing audit attachment.reserveBytes)',
                    'turnLatencyMs (wall-clock around POST /assistant/turns)',
                    'toolCalls/repeatedToolCalls/observationCalls/repeatedObservationCalls (fixture-scripted tool events)',
                    'userCorrectionTurns/failedTurns/correctionOrFailedTurns (prompts, persisted user texts and fixture tool/reply status)',
                    'modelCalls/extraModelCalls',
                ],
                'estimated': [],
                'notMeasured': [
                    'provider token counts (no tokenizer/provider; byte counts are reported)',
                    'paid provider latency (in-process fixture wall clock)',
                ],
            },
            'summary': {
                'samples': {'runs': runs, 'turnsPerMode': sum(len(result['turns']) for result in off_results),
                            'totalTurns': sum(len(result['turns']) for result in off_results)
                            + sum(len(result['turns']) for result in auto_results)},
                'modes': {'off': summary_off, 'auto': summary_auto},
                'deltaAutoMinusOff': _delta(summary_off, summary_auto),
            },
            'runs': raw_runs,
        }
        return report
    finally:
        _restore_agent(*originals)
        shutil.rmtree(workroot, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Compare OPENDIRECTOR_MEMORY off vs auto on one isolated fixture project.')
    parser.add_argument('--runs', type=int, default=1)
    parser.add_argument('--raw-out', help='Write the raw JSON report to this path.')
    parser.add_argument('--json', action='store_true', help='Print the full report as JSON.')
    options = parser.parse_args(argv)
    report = run_calibration(runs=options.runs)
    if options.raw_out:
        output = Path(options.raw_out).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        report['rawResultPath'] = _report_path(output)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if options.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary = report['summary']
        print(f"head={report['headCommit']} runs={options.runs} raw={report.get('rawResultPath')}")
        for mode in ('off', 'auto'):
            item = summary['modes'][mode]
            attachment = item['attachment']
            print(
                f"{mode:4} turns={item['samples']['turns']} inputBytes={item['inputBytes']['total']} "
                f"outputBytes={item['outputBytes']['total']} envelopeBytes={item['memoryEnvelopeBytes']['total']} "
                f"attachmentSelected={attachment['selectedCount']} attachmentBytes={attachment['totalBytes']} "
                f"attachmentReserve={attachment['reserveBytes']} "
                f"latencyMedianMs={item['turnLatencyMs']['median']} toolCalls={item['toolCalls']} "
                f"repeatedToolCalls={item['repeatedToolCalls']} observationCalls={item['observationCalls']} "
                f"repeatedObservationCalls={item['repeatedObservationCalls']} "
                f"failedTurns={item['failedTurns']} correctionTurns={item['userCorrectionTurns']} "
                f"correctionOrFailedTurns={item['correctionOrFailedTurns']} "
                f"modelCalls={item['modelCalls']} extraModelCalls={item['extraModelCalls']}"
            )
        print('deltaAutoMinusOff=' + json.dumps(summary['deltaAutoMinusOff'], ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
