'''Pure decision and parsing logic in reliability.py: capture decision, dump-write progress, domstats, disk mapping.'''
import io
import json
import sys

import pytest

from bsod_fixture.libs import GUARD_FIXTURES

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)


@pytest.mark.parametrize(('misses', 'domstate', 'vmiPhase', 'flags', 'exitCode', 'decision', 'reason'), [
    pytest.param(1, 'running', 'Running', ['--pod-present'], 0, 'observe', 'threshold-not-reached', id='below-threshold'),
    pytest.param(2, 'running', 'Running', ['--pvpanic'], 0, 'capture', 'current-pvpanic-event', id='pvpanic-event'),
    pytest.param(2, 'paused', 'Running', ['--pod-present'], 0, 'capture', 'qga-threshold-domstate-paused', id='paused'),
    pytest.param(2, 'crashed', 'Scheduled', ['--pod-present'], 0, 'capture', 'qga-threshold-domstate-crashed',
                 id='crashed'),
    pytest.param(2, 'shutoff', 'Running', ['--pod-present'], 1, 'fail', 'ambiguous-domstate-shutoff', id='shutoff'),
    pytest.param(2, '', 'Running', ['--pod-present'], 1, 'fail', 'ambiguous-domstate-unavailable', id='no-domstate'),
    pytest.param(2, 'paused', 'Failed', ['--pod-present'], 1, 'fail', 'vmi-phase-failed', id='vmi-failed'),
    pytest.param(2, 'paused', 'Running', [], 1, 'fail', 'launcher-unavailable', id='no-launcher-pod'),
    # Precedence: the threshold comes first, then a pvpanic event, then the VMI phase, then the launcher pod.
    pytest.param(1, 'crashed', 'Running', ['--pvpanic', '--pod-present'], 0, 'observe', 'threshold-not-reached',
                 id='threshold-before-pvpanic'),
    pytest.param(2, 'shutoff', 'Failed', ['--pvpanic'], 0, 'capture', 'current-pvpanic-event',
                 id='pvpanic-before-phase-and-pod'),
    pytest.param(2, 'paused', 'Failed', [], 1, 'fail', 'vmi-phase-failed', id='phase-before-pod'),
])
def test_Decision_MapsMissedPingsAndHostEvidenceToAnOutcome(fxtRunReliability, misses, domstate, vmiPhase, flags,
                                                           exitCode, decision, reason):
    (status, output) = fxtRunReliability([
        'decision', '--misses', str(misses), '--threshold', '2', '--domstate', domstate, '--vmi-phase', vmiPhase, *flags,
    ])
    assert (status, output) == (exitCode, {'decision': decision, 'reason': reason})


@pytest.mark.parametrize(('samples', 'status', 'reason'), [
    pytest.param([100], 'waiting', 'baseline-recorded', id='baseline'),
    pytest.param([100, 50], 'failure', 'write-counter-regressed', id='regressed'),
    pytest.param([100, 200], 'waiting', 'write-progress', id='writing'),
    pytest.param([100, 200, 200], 'waiting', 'quiescing', id='quiescing'),
    pytest.param([100, 200, 200, 200, 200], 'complete', 'progress-then-quiescence', id='quiesced-after-writes'),
    pytest.param([100, 100], 'waiting', 'no-progress-observed', id='idle-at-baseline'),
    pytest.param([100, 100, 100, 100], 'complete', 'pre-quiescent-at-baseline', id='quiet-from-the-start'),
])
def test_AdvanceProgress_FollowsTheWriteCounterSequence(fxtReliability, samples, status, reason):
    state = fxtReliability.InitialProgressState('vda')
    for value in samples:
        result = fxtReliability.AdvanceProgress(state, value, 3)
    assert (result['status'], result['reason'], result['writeBytes'], result['samples']) == \
        (status, reason, samples[-1], len(samples))


DOMSTATS = 'block.count=2\nblock.0.name=vda\nblock.0.wr.bytes=4096\nblock.1.name=vdb\nblock.1.wr.bytes=7\n'


def RunProgressStep(runReliability, monkeypatch, statePath, device: str, domstats: str) -> tuple[int, dict]:
    '''One `progress-step` call with `domstats` as its STDIN.'''
    monkeypatch.setattr(sys, 'stdin', io.StringIO(domstats))
    return runReliability(['progress-step', '--device', device, '--state', str(statePath)])


def test_ProgressStep_PersistsTheStateBetweenSamples(fxtRunReliability, monkeypatch, tmp_path):
    statePath = tmp_path / 'progress.json'
    for (value, reason) in ((100, 'baseline-recorded'), (200, 'write-progress')):
        (status, output) = RunProgressStep(fxtRunReliability, monkeypatch, statePath, 'vda',
                                           f'block.0.name=vda\nblock.0.wr.bytes={value}\n')
        assert (status, output['status'], output['reason'], output['writeBytes']) == (0, 'waiting', reason, value)
    assert json.loads(statePath.read_text(encoding='utf-8')) == \
        {'device': 'vda', 'last': 200, 'observedProgress': True, 'idleSamples': 0, 'samples': 2}


@pytest.mark.parametrize(('device', 'domstats', 'reason'), [
    pytest.param('vdb', DOMSTATS, 'disk-target-changed', id='disk-target-changed'),
    pytest.param('vda', 'block.0.name=vda\n', 'statistics-unavailable', id='statistics-unavailable'),
])
def test_ProgressStep_FailsWithoutTouchingTheSavedState(fxtReliability, fxtRunReliability, monkeypatch, tmp_path,
                                                        device, domstats, reason):
    statePath = tmp_path / 'progress.json'
    savedState = json.dumps(fxtReliability.InitialProgressState('vda'), sort_keys=True)
    statePath.write_text(savedState, encoding='utf-8')
    (status, output) = RunProgressStep(fxtRunReliability, monkeypatch, statePath, device, domstats)
    assert (status, output['status'], output['reason']) == (1, 'failure', reason)
    assert statePath.read_text(encoding='utf-8') == savedState


@pytest.mark.parametrize(('text', 'device', 'expected'), [
    pytest.param(DOMSTATS, 'vda', 4096, id='first-disk'),
    pytest.param(DOMSTATS, 'vdb', 7, id='second-disk'),
    pytest.param(DOMSTATS, 'vdc', None, id='unknown-disk'),
    pytest.param('block.0.name=vda\n', 'vda', None, id='no-write-counter'),
    pytest.param('block.0.name=vda\nblock.1.name=vda\nblock.0.wr.bytes=1\n', 'vda', None, id='ambiguous-name'),
])
def test_ParseDomstats_ReadsTheWriteCounterOfExactlyOneDisk(fxtReliability, text, device, expected):
    if expected is None:
        with pytest.raises(ValueError, match=f'statistics unavailable for disk target {device}'):
            fxtReliability.ParseDomstats(text, device)
    else:
        assert fxtReliability.ParseDomstats(text, device) == expected


@pytest.mark.parametrize(('target', 'exitCode', 'expected'), [
    pytest.param('', 0, {'ok': True, 'diskTarget': 'vda', 'diskName': 'rootdisk', 'guestPvc': 'fixture-rootdisk'},
                 id='only-disk'),
    pytest.param('vda', 0, {'ok': True, 'diskTarget': 'vda', 'diskName': 'rootdisk', 'guestPvc': 'fixture-rootdisk'},
                 id='named-disk'),
    pytest.param('vdb', 1, {'ok': False, 'error': 'disk target does not map uniquely to a PVC/DataVolume',
                            'requestedTarget': 'vdb', 'candidates': []}, id='unknown-disk'),
])
def test_MapDisk_MapsTheLibvirtTargetToItsClaim(fxtRunReliability, fxtSampleFile, target, exitCode, expected):
    (status, output) = fxtRunReliability([
        'map-disk', '--vmi-json', str(fxtSampleFile('vmi-running.json')),
        '--domain-xml', str(fxtSampleFile('domain-rootdisk.fixture')), '--target', target,
    ])
    assert (status, output) == (exitCode, expected)


def test_MapDisk_ReportsUnreadableInput(fxtRunReliability, fxtSampleFile, tmp_path):
    broken = tmp_path / 'vmi.json'
    broken.write_text('{not json', encoding='utf-8')
    (status, output) = fxtRunReliability([
        'map-disk', '--vmi-json', str(broken), '--domain-xml', str(fxtSampleFile('domain-rootdisk.fixture')),
    ])
    assert (status, output['ok']) == (1, False)
    assert output['error'].startswith('invalid mapping input: ')
