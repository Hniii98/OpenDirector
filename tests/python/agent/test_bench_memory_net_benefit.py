import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    'bench_memory_net_benefit', ROOT / 'scripts' / 'bench_memory_net_benefit.py')
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


def test_calibration_runs_off_and_auto_on_same_fixture_and_writes_raw(tmp_path, capsys):
    raw_path = tmp_path / 'raw.json'
    out = bench.main(['--runs', '2', '--raw-out', str(raw_path), '--json'])
    assert out == 0
    raw = json.loads(raw_path.read_text(encoding='utf-8'))
    printed = json.loads(capsys.readouterr().out)
    assert printed['summary'] == raw['summary']
    assert raw['rawResultPath'] == raw_path.name
    assert not Path(raw['rawResultPath']).is_absolute()
    assert bench._report_path(ROOT / 'docs' / 'raw.json') == 'docs/raw.json'
    assert raw['headCommit']
    assert raw['environment']['switches'] == {
        'off': {'OPENDIRECTOR_MEMORY': 'off', 'OPENDIRECTOR_IMAGE_ATTACHMENTS': 'on'},
        'auto': {'OPENDIRECTOR_MEMORY': 'auto', 'OPENDIRECTOR_IMAGE_ATTACHMENTS': 'on'},
    }
    assert raw['config']['imageAttachment']['assetId']
    assert raw['config']['imageAttachment']['mimeType'] == 'image/png'
    assert raw['config']['imageAttachment']['sourceBytes'] > 0
    assert raw['fixture']['providerCalls'] == 0
    assert raw['fixture']['hotPathExtraModelCalls'] == 0
    assert raw['measurement']['measured']
    assert any('attachmentSelectedCount' in item for item in raw['measurement']['measured'])
    assert raw['measurement']['estimated'] == []
    summary = raw['summary']
    assert summary['samples'] == {'runs': 2, 'turnsPerMode': 10, 'totalTurns': 20}
    off = summary['modes']['off']
    auto = summary['modes']['auto']
    for mode in (off, auto):
        assert mode['samples'] == {'runs': 2, 'turns': 10}
        assert mode['modelCalls'] == 10
        assert mode['extraModelCalls'] == 0
        assert mode['turnLatencyMs']['count'] == 10
        assert mode['turnLatencyMs']['median'] > 0
        assert len(mode['inputBytes']['perTurn']) == 10
        assert len(mode['outputBytes']['perTurn']) == 10
        assert len(mode['memoryEnvelopeBytes']['perTurn']) == 10
        assert mode['attachment']['auditTurns'] == 10
        assert mode['attachment']['enabledTurns'] == 10
        assert mode['attachment']['selectedCount'] == 2
        assert mode['attachment']['selectedCountPerTurn'] == [0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
        assert mode['attachment']['totalBytes'] > 0
        assert mode['attachment']['reserveBytes'] > mode['attachment']['totalBytes']
        assert mode['attachment']['fixtureCount'] == mode['attachment']['selectedCount']
        assert mode['attachment']['fixtureBytes'] == mode['attachment']['totalBytes']
        assert mode['attachment']['reasons'] == ['image_input_ready'] * 10
    assert off['memoryEnvelopeBytes']['total'] == 0
    assert off['memoryEnvelopeBytes']['auditTurns'] == 0
    assert off['memoryEnvelopeBytes']['injectedTurns'] == 0
    assert auto['memoryEnvelopeBytes']['total'] > 0
    assert auto['memoryEnvelopeBytes']['auditTurns'] == 10
    assert auto['memoryEnvelopeBytes']['injectedTurns'] == 10
    assert auto['inputBytes']['total'] > off['inputBytes']['total']
    assert off['repeatedToolCalls'] > auto['repeatedToolCalls']
    assert off['repeatedObservationCalls'] > auto['repeatedObservationCalls']
    assert auto['repeatedObservationCalls'] == 0
    assert off['failedTurns'] > auto['failedTurns']
    assert auto['failedTurns'] == 0
    assert off['userCorrectionTurns'] == auto['userCorrectionTurns'] == 2
    assert off['correctionOrFailedTurns'] > auto['correctionOrFailedTurns']
    assert summary['deltaAutoMinusOff']['repeatedToolCalls'] < 0
    assert summary['deltaAutoMinusOff']['repeatedObservationCalls'] < 0
    assert summary['deltaAutoMinusOff']['attachmentSelectedCount'] == 0
    assert summary['deltaAutoMinusOff']['attachmentTotalBytes'] == 0
    assert summary['deltaAutoMinusOff']['attachmentReserveBytes'] == 0
    assert len(raw['runs']) == 2
    for key in ('inputBytes', 'outputBytes', 'memoryEnvelopeBytes', 'toolCalls',
                'repeatedToolCalls', 'repeatedObservationCalls', 'failedTurns',
                'attachmentSelectedCount', 'attachmentTotalBytes', 'attachmentReserveBytes'):
        assert raw['runs'][0]['off'][key] == raw['runs'][1]['off'][key]
        assert raw['runs'][0]['auto'][key] == raw['runs'][1]['auto'][key]


def test_calibration_restores_memory_environment(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_MEMORY', 'shadow')
    monkeypatch.setenv('OPENDIRECTOR_IMAGE_ATTACHMENTS', 'off')
    bench.run_calibration(runs=1)
    assert os.environ['OPENDIRECTOR_MEMORY'] == 'shadow'
    assert os.environ['OPENDIRECTOR_IMAGE_ATTACHMENTS'] == 'off'
    monkeypatch.delenv('OPENDIRECTOR_MEMORY')
    monkeypatch.delenv('OPENDIRECTOR_IMAGE_ATTACHMENTS')
    bench.run_calibration(runs=1)
    assert 'OPENDIRECTOR_MEMORY' not in os.environ
    assert 'OPENDIRECTOR_IMAGE_ATTACHMENTS' not in os.environ


def test_aggregate_rejects_repeat_mismatch():
    report = bench.run_calibration(runs=1)
    off = copy.deepcopy(report['runs'][0]['off'])
    changed = copy.deepcopy(off)
    changed['inputBytes'] += 1
    with pytest.raises(AssertionError, match='repeat mismatch'):
        bench._aggregate([off, changed], 'off')
    drifted = copy.deepcopy(off)
    drifted['turns'][0]['inputBytes'] += 1
    drifted['turns'][1]['inputBytes'] -= 1
    assert drifted['inputBytes'] == off['inputBytes']
    with pytest.raises(AssertionError, match='repeat mismatch for turn'):
        bench._aggregate([off, drifted], 'off')
