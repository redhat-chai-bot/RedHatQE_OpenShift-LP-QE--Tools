'''
The opt-in fxtBSODdet fixture (../bsod_fixture/libs/bsoddet.py), offline: every process start goes to FakeRunner, an
inert stand-in that records its arguments and plays a scripted outcome; nothing is started, and the suite's guard
refuses a real start. bsod-runner.sh is only read as text.
'''
import inspect
import json
import os
import subprocess

import pytest

from bsod_fixture.libs import FIXTURE_MODULES, GUARD_FIXTURES, bsoddet
from bsod_fixture.libs.components import APP_DIR
from bsod_fixture.libs.isolation import ExternalAccessBlocked

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

TARGET = {'ns': 'bsod-test', 'vmName': 'win-test-vm'}
TARGET_NAME = 'bsod-test/win-test-vm'
FAKE_PID = 424242
RUN_ID = f'20261210T000000Z-watch-{FAKE_PID}-1234'
PINNED_IMAGE = 'quay.io/example/recovery:latest@sha256:' + '0' * 64
# Inherited settings the runner would read; none of them may reach it.
AMBIENT_BSOD_ENV = {
    'BSOD_DET__SNAPSHOT__CLASS': 'ambient-snapclass', 'BSOD_DET__CONFIRM_TARGET': 'yes',
    'BSOD_DET__GUEST_AGENT__BIN': '/ambient/agent', 'BSOD_EVIDENCE_VOLUME_KIND': 'csi',
    'BSOD_DET__ARMED__TIMEOUT': '1', 'BSOD_DET__NAMESPACE': 'ambient-ns',
}
# Inherited settings that would make bash run or change code at startup; none of them may reach the runner.
AMBIENT_SHELL_ENV = {
    'BASH_ENV': '/ambient/startup.sh', 'ENV': '/ambient/startup.sh', 'SHELLOPTS': 'xtrace', 'BASHOPTS': 'extglob',
    'BASH_FUNC_timeout%%': '() { :; }',
}


class FakeRunner:
    '''
    Inert stand-in for subprocess.Popen and the process it returns. It records each call and plays `outcomes`, one per
    wait(): an exit status, 'timeout' (raises TimeoutExpired) or an exception to raise. `onStart(fake, kwargs)` may
    write what a run would leave (output, run directory); it starts nothing.
    '''

    def __init__(self, outcomes=(0,), onStart=None, pid=FAKE_PID) -> None:
        self.outcomes = list(outcomes)
        self.onStart = onStart
        self.pid = pid
        self.calls = []
        self.events = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.onStart:
            self.onStart(self, kwargs)
        return self

    def wait(self, timeout=None):
        self.events.append(('wait', timeout))
        outcome = self.outcomes.pop(0)
        if outcome == 'timeout':
            raise subprocess.TimeoutExpired('bsod-runner.sh', timeout)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def terminate(self) -> None:
        self.events.append(('terminate', None))

    def kill(self) -> None:
        self.events.append(('kill', None))


def WriteRun(evidenceDir, runId=RUN_ID, summary=None, summaryText=None):
    '''Create a synthetic run directory with an evidence summary (`summary` as JSON, or raw `summaryText`).'''
    outDir = evidenceDir / runId
    outDir.mkdir()
    if summary is not None or summaryText is not None:
        text = summaryText if summaryText is not None else json.dumps(summary)
        (outDir / 'evidence-summary.json').write_text(text, encoding='utf-8')
    return outDir


def Snapshot(path) -> list[str]:
    '''Every path under `path`, to show that nothing was created or removed.'''
    return sorted(str(item.relative_to(path)) for item in path.rglob('*'))


@pytest.fixture
def fxtEvidenceRoot(tmp_path):
    '''An empty, existing evidence directory for the runner.'''
    path = tmp_path / 'evidence-root'
    path.mkdir()
    return path


@pytest.fixture
def fxtOptedIn(monkeypatch, fxtEvidenceRoot):
    '''The operator's opt-in for TARGET, plus ambient BSOD_* settings that must not reach the runner.'''
    monkeypatch.setenv(bsoddet.WATCH_TARGET_ENV, TARGET_NAME)
    for (name, value) in {**AMBIENT_BSOD_ENV, **AMBIENT_SHELL_ENV}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv('SYNTHETIC_PASSTHROUGH', 'kept')
    return fxtEvidenceRoot


def StartWatch(fxtBSODdet, fake, evidenceRoot, **overrides):
    '''Run Watch() for TARGET in `evidenceRoot` with `fake` as the process factory; `overrides` take precedence.'''
    fxtBSODdet.bsodDet.popen = fake
    return fxtBSODdet.bsodDet.Watch(**{**TARGET, 'evidenceDir': str(evidenceRoot), **overrides})


def test_FxtBSODdet_IsRegisteredAndItsSetupStartsNothing(request, tmp_path):
    assert 'bsod_fixture.libs.bsoddet' in FIXTURE_MODULES
    before = (Snapshot(tmp_path), dict(os.environ))
    # Without a stand-in any process start would reach the guard and fail; setup must not start one.
    fixtureObject = request.getfixturevalue('fxtBSODdet')
    assert isinstance(fixtureObject, bsoddet.FxtObjBSODdet)
    assert fixtureObject.cfg == bsoddet.CfgBSODdet()
    assert (fixtureObject.bsodDet.popen, fixtureObject.bsodDet.watchCount) == (None, 0)
    assert (Snapshot(tmp_path), dict(os.environ)) == before


def test_FxtBSODdet_HasNoTeardown():
    # A plain function fixture that registers no finalizer has no teardown phase: nothing is stopped, restored or
    #   deleted afterwards.
    fixtureFunction = bsoddet.fxtBSODdet.__wrapped__
    assert not inspect.isgeneratorfunction(fixtureFunction)
    assert 'addfinalizer' not in inspect.getsource(fixtureFunction)


@pytest.mark.parametrize('fxtBSODdet', [{**TARGET, 'armedTimeoutSec': 900}], indirect=True)
def test_FxtBSODdet_TakesItsConfigurationFromIndirectParametrization(fxtBSODdet):
    assert fxtBSODdet.cfg == bsoddet.CfgBSODdet(ns='bsod-test', vmName='win-test-vm', armedTimeoutSec=900)


def test_FxtBSODdet_RefusesUnknownSettingsBeforeAnyStart(fxtBSODdet, fxtOptedIn):
    with pytest.raises(TypeError):
        bsoddet.CfgBSODdet(command='/bin/true')
    fake = FakeRunner()
    with pytest.raises(TypeError):
        StartWatch(fxtBSODdet, fake, fxtOptedIn, extraArgs=['--interval', '1'])
    assert fake.calls == []


def test_RunnerContract_TheFixedEntryPointTakesTheFixtureArgumentsAndSettings():
    # Read as text only: the runner is the existing pipeline entry point, and every setting the fixture passes is one
    #   it documents and reads.
    assert bsoddet.RUNNER_SCRIPT == APP_DIR / 'src' / 'scripts' / 'bsod-pipeline' / 'bsod-runner.sh'
    runner = bsoddet.RUNNER_SCRIPT.read_text(encoding='utf-8')
    assert bsoddet.RUNNER_ARGS == ('--mode', 'watch')
    assert '    bsod-runner.sh [--mode watch]\n' in runner
    for name in ('BSOD_DET__NAMESPACE', 'BSOD_DET__VM__NAME', 'BSOD_DET__ARMED__TIMEOUT', 'BSOD_DET__EVIDENCE__DIR',
                 'BSOD_DET__RECOVERY__IMAGE'):
        assert f'    {name}' in runner or f', {name}' in runner, name
        assert f'"${{{name}:-' in runner, name
    assert bsoddet.WATCH_TARGET_ENV not in runner


@pytest.mark.parametrize('watchTarget', [
    pytest.param(None, id='unset'),
    pytest.param('', id='empty'),
    pytest.param('bsod-test/other-vm', id='other-vm'),
    pytest.param('other-ns/win-test-vm', id='other-namespace'),
    pytest.param('bsod-test/win-test-vm ', id='trailing-space'),
    pytest.param('BSOD-TEST/win-test-vm', id='other-case'),
    pytest.param('bsod-test', id='namespace-only'),
    pytest.param('*', id='wildcard'),
])
def test_Watch_WithoutTheOptInForThisExactTargetStartsNothing(fxtBSODdet, fxtOptedIn, monkeypatch, tmp_path,
                                                              watchTarget):
    if watchTarget is None:
        monkeypatch.delenv(bsoddet.WATCH_TARGET_ENV)
    else:
        monkeypatch.setenv(bsoddet.WATCH_TARGET_ENV, watchTarget)
    before = Snapshot(tmp_path)
    fake = FakeRunner()
    with pytest.raises(bsoddet.WatchRefused, match=bsoddet.WATCH_TARGET_ENV):
        StartWatch(fxtBSODdet, fake, fxtOptedIn)
    assert (fake.calls, Snapshot(tmp_path), fxtBSODdet.bsodDet.watchCount) == ([], before, 0)


@pytest.mark.parametrize(('ns', 'vmName'), [
    pytest.param('', 'win-test-vm', id='no-namespace'),
    pytest.param('bsod-test', '', id='no-vm'),
    pytest.param('Bsod-Test', 'win-test-vm', id='upper-case'),
    pytest.param('bsod_test', 'win-test-vm', id='underscore'),
    pytest.param('bsod-test', '-win', id='leading-dash'),
    pytest.param('bsod-test', 'win-', id='trailing-dash'),
    pytest.param('a' * 64, 'win-test-vm', id='longer-than-63'),
    pytest.param('bsod-test', 'win;id', id='semicolon'),
    pytest.param('bsod-test', '$(id)', id='command-substitution'),
    pytest.param('bsod-test/x', 'win-test-vm', id='slash'),
    pytest.param('bsod-test', 'win-test-vm\n', id='newline'),
    pytest.param('bsod-test', 7, id='not-a-string'),
])
def test_Watch_RefusesATargetThatIsNotTwoDnsLabels(fxtBSODdet, fxtOptedIn, monkeypatch, ns, vmName):
    # The opt-in names this target, so only the label check refuses it.
    monkeypatch.setenv(bsoddet.WATCH_TARGET_ENV, f'{ns}/{vmName}')
    fake = FakeRunner()
    with pytest.raises(bsoddet.WatchRefused, match='must be a Kubernetes DNS label'):
        StartWatch(fxtBSODdet, fake, fxtOptedIn, ns=ns, vmName=vmName)
    assert fake.calls == []


@pytest.mark.parametrize(('field', 'value', 'message'), [
    pytest.param('armedTimeoutSec', 0, 'armedTimeoutSec', id='armed-zero'),
    pytest.param('armedTimeoutSec', -1, 'armedTimeoutSec', id='armed-negative'),
    pytest.param('armedTimeoutSec', True, 'armedTimeoutSec', id='armed-bool'),
    pytest.param('armedTimeoutSec', '3600', 'armedTimeoutSec', id='armed-string'),
    pytest.param('armedTimeoutSec', 1.5, 'armedTimeoutSec', id='armed-float'),
    pytest.param('armedTimeoutSec', bsoddet.MAX_ARMED_TIMEOUT_SEC + 1, 'armedTimeoutSec', id='armed-too-long'),
    pytest.param('timeoutSec', 0, 'timeoutSec', id='timeout-zero'),
    pytest.param('timeoutSec', 3600, 'timeoutSec', id='timeout-not-above-armed'),
    pytest.param('timeoutSec', '60', 'timeoutSec', id='timeout-string'),
    pytest.param('timeoutSec', bsoddet.MAX_TIMEOUT_SEC + 1, 'timeoutSec', id='timeout-too-long'),
    pytest.param('evidenceDir', '', 'evidenceDir', id='evidence-empty'),
    pytest.param('evidenceDir', 'relative/evidence', 'evidenceDir', id='evidence-relative'),
    pytest.param('evidenceDir', 'missing', 'evidenceDir', id='evidence-missing'),
    pytest.param('evidenceDir', 'file', 'evidenceDir', id='evidence-file'),
    pytest.param('evidenceDir', 'symlink', 'evidenceDir', id='evidence-symlink'),
    pytest.param('evidenceDir', 'read-only', 'evidenceDir', id='evidence-not-writable'),
    pytest.param('evidenceDir', b'/bytes/path', 'evidenceDir', id='evidence-bytes'),
    pytest.param('recoveryImage', 'quay.io/example/recovery:latest', 'recoveryImage', id='image-unpinned'),
    pytest.param('recoveryImage', 'quay.io/example/recovery@sha256:abc', 'recoveryImage', id='image-short-digest'),
    pytest.param('recoveryImage', 'quay.io/x y@sha256:' + '0' * 64, 'recoveryImage', id='image-space'),
    pytest.param('recoveryImage', 'quay.io/x\x00y@sha256:' + '0' * 64, 'recoveryImage', id='image-control-char'),
])
def test_Watch_RefusesAnUnboundedOrInvalidSettingBeforeAnyStart(fxtBSODdet, fxtOptedIn, tmp_path, field, value,
                                                                message):
    if field == 'evidenceDir' and value in ('missing', 'file', 'symlink', 'read-only'):
        path = tmp_path / value
        if value == 'file':
            path.write_text('not a directory\n', encoding='utf-8')
        elif value == 'symlink':
            path.symlink_to(fxtOptedIn)
        elif value == 'read-only':
            path.mkdir(mode=0o500)
        value = str(path)
    before = Snapshot(tmp_path)
    fake = FakeRunner()
    with pytest.raises(bsoddet.WatchRefused, match=message):
        StartWatch(fxtBSODdet, fake, fxtOptedIn, **{field: value})
    assert (fake.calls, Snapshot(tmp_path)) == ([], before)


@pytest.mark.parametrize(('overrides', 'imageEnv', 'waitBound'), [
    pytest.param({}, {}, 3600 + bsoddet.RUNNER_OVERHEAD_SEC, id='defaults'),
    pytest.param({'armedTimeoutSec': 900, 'timeoutSec': 1200, 'recoveryImage': PINNED_IMAGE},
                 {'BSOD_DET__RECOVERY__IMAGE': PINNED_IMAGE}, 1200, id='explicit'),
])
def test_Watch_StartsOnlyTheFixedRunnerWithExactlyTheTargetSettings(fxtBSODdet, fxtOptedIn, overrides, imageEnv,
                                                                    waitBound):
    expectedEnv = {
        name: value for (name, value) in os.environ.items()
        if not name.startswith('BSOD_') and name not in AMBIENT_SHELL_ENV
    }
    fake = FakeRunner(outcomes=(1,))
    StartWatch(fxtBSODdet, fake, fxtOptedIn, **overrides)
    [(argv, kwargs)] = fake.calls
    assert argv == [str(APP_DIR / 'src' / 'scripts' / 'bsod-pipeline' / 'bsod-runner.sh'), '--mode', 'watch']
    # A list argv without `shell`: nothing is interpreted by a shell, and nothing else is passed.
    assert set(kwargs) == {'stdin', 'stdout', 'stderr', 'env', 'close_fds'}
    assert (kwargs['stdin'], kwargs['stderr'], kwargs['close_fds']) == (subprocess.DEVNULL, subprocess.STDOUT, True)
    env = kwargs['env']
    assert {name: value for (name, value) in env.items() if name.startswith('BSOD_')} == {
        'BSOD_DET__NAMESPACE': 'bsod-test', 'BSOD_DET__VM__NAME': 'win-test-vm',
        'BSOD_DET__ARMED__TIMEOUT': str(overrides.get('armedTimeoutSec', 3600)),
        'BSOD_DET__EVIDENCE__DIR': str(fxtOptedIn), **imageEnv,
    }
    # Everything else is inherited unchanged (the guard's HOME and KUBECONFIG included); the fixture sets no
    #   credential or cluster setting.
    assert {name: value for (name, value) in env.items() if not name.startswith('BSOD_')} == expectedEnv
    assert env['SYNTHETIC_PASSTHROUGH'] == 'kept'
    # No bash startup file, option or exported function can change the fixed entry point.
    assert [name for name in AMBIENT_SHELL_ENV if name in env] == []
    assert fake.events == [('wait', waitBound)]


def test_Watch_ReturnsThisRunsDirectoryAndPassingSummary(fxtBSODdet, fxtOptedIn):
    # Earlier or other runs in the same evidence directory are never taken for this one.
    WriteRun(fxtOptedIn, runId=f'20261209T000000Z-watch-{FAKE_PID}-1', summary={'ok': True})
    WriteRun(fxtOptedIn, runId='20261210T000000Z-watch-7-1', summary={'ok': True})

    def OnStart(fake, kwargs):
        kwargs['stdout'].write(b'bsod-runner: evidence verified\n')
        WriteRun(fxtOptedIn, summary={'ok': True, 'runId': RUN_ID})
        # A concurrent run of another runner process, written during this call.
        WriteRun(fxtOptedIn, runId='20261210T000000Z-watch-7-5', summary={'ok': True})

    result = StartWatch(fxtBSODdet, FakeRunner(outcomes=(0,), onStart=OnStart), fxtOptedIn)
    assert (result.exitCode, result.isTimedOut, result.isKilled) == (0, False, False)
    assert (result.runId, result.outDir) == (RUN_ID, fxtOptedIn / RUN_ID)
    assert result.summary == {'ok': True, 'runId': RUN_ID}
    assert result.isPassed
    assert result.logPath.read_bytes() == b'bsod-runner: evidence verified\n'


@pytest.mark.parametrize(('exitCode', 'runDirs', 'summaryText', 'expectedSummary'), [
    pytest.param(1, [RUN_ID], json.dumps({'ok': False, 'runId': RUN_ID}), {'ok': False, 'runId': RUN_ID},
                 id='failed-run'),
    pytest.param(0, [RUN_ID], json.dumps({'ok': False, 'runId': RUN_ID}), {'ok': False, 'runId': RUN_ID},
                 id='summary-not-ok'),
    pytest.param(0, [RUN_ID], json.dumps({'ok': True, 'runId': 'other-run'}), {'ok': True, 'runId': 'other-run'},
                 id='summary-of-another-run'),
    pytest.param(1, [RUN_ID], None, None, id='no-summary'),
    pytest.param(1, [RUN_ID], 'not json', None, id='summary-not-json'),
    pytest.param(1, [RUN_ID], '[true]', None, id='summary-not-an-object'),
    pytest.param(2, [], None, None, id='no-run-directory'),
    pytest.param(1, [RUN_ID, f'20261210T000001Z-watch-{FAKE_PID}-99'], None, None, id='ambiguous-run-directories'),
])
def test_Watch_ReportsAFailedOrUnprovenRunAsNotPassed(fxtBSODdet, fxtOptedIn, exitCode, runDirs, summaryText,
                                                      expectedSummary):
    def OnStart(fake, kwargs):
        for runId in runDirs:
            WriteRun(fxtOptedIn, runId=runId, summaryText=summaryText)

    result = StartWatch(fxtBSODdet, FakeRunner(outcomes=(exitCode,), onStart=OnStart), fxtOptedIn)
    assert (result.exitCode, result.summary, result.isPassed) == (exitCode, expectedSummary, False)
    expectedRunId = RUN_ID if len(runDirs) == 1 else None
    assert (result.runId, result.outDir) == (expectedRunId, fxtOptedIn / RUN_ID if expectedRunId else None)


def test_Watch_DoesNotFollowASymlinkedSummary(fxtBSODdet, fxtOptedIn, tmp_path):
    elsewhere = tmp_path / 'elsewhere.json'
    elsewhere.write_text(json.dumps({'ok': True, 'runId': RUN_ID}), encoding='utf-8')

    def OnStart(fake, kwargs):
        (WriteRun(fxtOptedIn) / 'evidence-summary.json').symlink_to(elsewhere)

    result = StartWatch(fxtBSODdet, FakeRunner(outcomes=(0,), onStart=OnStart), fxtOptedIn)
    assert (result.runId, result.summary, result.isPassed) == (RUN_ID, None, False)


@pytest.mark.parametrize(('outcomes', 'exitCode', 'events'), [
    pytest.param(('timeout', 143), 143, [('wait', 60), ('terminate', None), ('wait', bsoddet.TERMINATE_GRACE_SEC)],
                 id='ends-after-term'),
    pytest.param(('timeout', 'timeout', -9), -9,
                 [('wait', 60), ('terminate', None), ('wait', bsoddet.TERMINATE_GRACE_SEC), ('kill', None),
                  ('wait', None)], id='killed-after-grace'),
])
def test_Watch_EndsOnlyItsOwnRunnerWhenItsBoundExpires(fxtBSODdet, fxtOptedIn, outcomes, exitCode, events):
    fake = FakeRunner(outcomes=outcomes)
    result = StartWatch(fxtBSODdet, fake, fxtOptedIn, armedTimeoutSec=30, timeoutSec=60)
    isKilled = ('kill', None) in events
    assert (result.exitCode, result.isTimedOut, result.isKilled, result.isPassed) == (exitCode, True, isKilled, False)
    # Only the fixture's own process is signalled; nothing else is started or called.
    assert fake.events == events
    assert len(fake.calls) == 1


def test_Watch_EndsItsRunnerAndReRaisesWhenTheWaitIsInterrupted(fxtBSODdet, fxtOptedIn):
    fake = FakeRunner(outcomes=(KeyboardInterrupt(), 130))
    with pytest.raises(KeyboardInterrupt):
        StartWatch(fxtBSODdet, fake, fxtOptedIn)
    assert fake.events == [('wait', 3600 + bsoddet.RUNNER_OVERHEAD_SEC), ('terminate', None),
                           ('wait', bsoddet.TERMINATE_GRACE_SEC)]


def test_Watch_KeepsOneOutputFilePerCall(fxtBSODdet, fxtOptedIn, tmp_path):
    first = StartWatch(fxtBSODdet, FakeRunner(outcomes=(1,)), fxtOptedIn)
    second = StartWatch(fxtBSODdet, FakeRunner(outcomes=(1,), pid=FAKE_PID + 1), fxtOptedIn)
    assert [first.logPath, second.logPath] == [tmp_path / 'bsod-runner--1.log', tmp_path / 'bsod-runner--2.log']
    assert fxtBSODdet.bsodDet.watchCount == 2


def test_Watch_WithoutAStandInReachesTheGuardAndStartsNothing(fxtBSODdet, fxtOptedIn):
    # The default process factory is subprocess.Popen, looked up at call time: in this suite the guard refuses it.
    # Checked before the call, so a missing guard fails here instead of starting the real runner.
    assert getattr(subprocess.Popen, 'offlineRefusal', None) == 'starting a process'
    with pytest.raises(ExternalAccessBlocked):
        fxtBSODdet.bsodDet.Watch(**TARGET, evidenceDir=str(fxtOptedIn))
    assert list(fxtOptedIn.iterdir()) == []


def test_Watch_LetsAFailedStartPropagateWithoutSignallingAnything(fxtBSODdet, fxtOptedIn):
    def FailingFactory(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    with pytest.raises(FileNotFoundError):
        StartWatch(fxtBSODdet, FailingFactory, fxtOptedIn)


def test_Watch_RefusesARunnerThatIsNotExecutable(fxtBSODdet, fxtOptedIn, monkeypatch, tmp_path):
    notExecutable = tmp_path / 'bsod-runner.sh'
    notExecutable.write_text('# not executable\n', encoding='utf-8')
    notExecutable.chmod(0o644)
    monkeypatch.setattr(bsoddet, 'RUNNER_SCRIPT', notExecutable)
    fake = FakeRunner()
    with pytest.raises(bsoddet.WatchRefused, match='not executable'):
        StartWatch(fxtBSODdet, fake, fxtOptedIn)
    assert fake.calls == []
