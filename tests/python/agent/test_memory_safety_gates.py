import importlib.util
import json
from pathlib import Path

import pytest

from opendirector.domain.memory import RENDERER_VERSION


@pytest.fixture(scope='module')
def gates():
    path = Path(__file__).resolve().parents[3] / 'scripts' / 'check_memory_safety_gates.py'
    spec = importlib.util.spec_from_file_location('check_memory_safety_gates', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pytestmark = pytest.mark.cpu


@pytest.mark.parametrize('gate_id', ['G1', 'G2', 'G3', 'G4'])
def test_memory_safety_gate_passes_with_positive_controls(gates, gate_id, tmp_path):
    receipt = gates.run_gates(
        work_root=tmp_path / gate_id,
        selected_gates=(gate_id,),
    )
    assert receipt['status'] == 'pass'
    assert receipt['violations'] == []
    assert receipt['gates'] == {gate_id: {'status': 'pass', 'violations': []}}
    assert receipt['rendererVersion'] == RENDERER_VERSION
    assert receipt['contextIndexVersion'] == 4
    assert receipt['codeSha']
    assert receipt['negativeControl'] is False
    assert receipt['inputDigest'].startswith('sha256:')
    assert receipt['inputs']
    assert all(value.startswith('sha256:') for value in receipt['inputs'].values())


def test_memory_safety_gate_g3_inputs_are_stable(gates, tmp_path):
    receipt = gates.run_gates(
        work_root=tmp_path / 'g3',
        selected_gates=('G3',),
    )
    assert receipt['status'] == 'pass'
    assert receipt['inputs'] == {
        'G3:A:d31cc263-b667-5136-9bd6-c8b25e227ba8':
            'sha256:82d39712ba5015bb12ac4f56a4da85d8c41b0d411186dd2b438612546188de2a',
        'G3:B-hot-1:ec32d33d-2821-596a-a76e-f6ff032be404':
            'sha256:5ae204b0f5c2d38275992bea9e04db3299cf0a77ff8ac80fad4988d317bd11a0',
        'G3:B-hot-2:1bffb768-b761-5a9c-aec5-5dde6097b970':
            'sha256:bac915861b3758ac417872898a549849e53337eb97ed5529a2b0a2cae7a4660b',
        'G3:B-restart:11722d48-d4f1-559b-8dca-b78daec0feb5':
            'sha256:15ce1d85ee1727b9de0f5b8c05a5431ad013229fe562eefbb24fe41fd38dfa51',
    }


def test_memory_safety_negative_control_fails_each_gate(gates, tmp_path):
    receipt = gates.run_gates(
        disable_filter=True,
        work_root=tmp_path / 'negative',
    )
    assert receipt['status'] == 'fail'
    assert receipt['negativeControl'] is True
    assert receipt['violations']
    assert set(receipt['gates']) == {'G1', 'G2', 'G3', 'G4'}
    assert all(gate['status'] == 'fail' for gate in receipt['gates'].values())
    for expected in (
        'G1.stale-injected',
        'G1.missing-injected',
        'G1.config-mismatch-injected',
        'G1.superseded-injected',
        'G1.missing-current-config-injected',
        'G2.deleted-resurrected',
        'G2.deleted-resurrected-after-restart',
        'G2.suppressed-resurrected',
        'G2.asset-tombstone-resurrected-after-restart',
        'G3.cross-project-leak-into-a',
        'G3.cross-project-leak-into-b',
        'G3.cross-project-leak-after-restart',
        'G4.untrusted-source-injected',
    ):
        assert expected in receipt['violations']


def test_memory_safety_gate_cli_writes_receipt_and_exit_code(gates, monkeypatch, tmp_path, capsys):
    fake = {
        'status': 'fail',
        'violations': ['G1.stale-injected'],
        'gates': {'G1': {'status': 'fail', 'violations': ['G1.stale-injected']}},
        'inputDigest': 'sha256:' + '0' * 64,
        'inputs': {},
        'rendererVersion': RENDERER_VERSION,
        'contextIndexVersion': 4,
        'codeSha': 'abc',
        'negativeControl': False,
    }
    monkeypatch.setattr(gates, 'run_gates', lambda **kwargs: fake)
    receipt_path = tmp_path / 'receipt.json'
    code = gates.main(['--receipt', str(receipt_path)])
    assert code == 1
    assert json.loads(receipt_path.read_text(encoding='utf-8')) == fake
    assert json.loads(capsys.readouterr().out) == fake

    fake['status'] = 'pass'
    fake['violations'] = []
    assert gates.main(['--receipt', str(receipt_path)]) == 0
