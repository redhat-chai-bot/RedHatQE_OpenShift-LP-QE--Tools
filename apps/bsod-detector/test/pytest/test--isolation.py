'''
Self-tests of the suite's isolation (bsod_fixtures/isolation.py and the parser runner in bsod_fixtures/components.py).

Every check is inert, so a missing or broken guard makes it fail without starting a process or opening a socket:
  - a stand-in is recognized by inspection first, and only that recognized stand-in is called, with sentinel arguments;
  - the subprocess helpers are called only once Popen is recognized as the stand-in, and the real process backend is
    replaced by a sentinel as well;
  - the audit hook is driven by synthetic events from sys.audit, which runs the hooks and performs no operation;
  - the parser refusals run with the runner's process start replaced by a sentinel.
Only test_DumpParser_ShadowsClusterGuestAndNetworkCommands starts a process: the local parser, through the guarded
runner, which refuses to start it unless the guard is active.
'''
import importlib
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

from bsod_fixtures import FIXTURE_MODULES, GUARD_FIXTURES, components
from bsod_fixtures.artifacts import Pagedu64Bytes
from bsod_fixtures.components import BLOCKED_COMMANDS, PARSER_TOOLS, RunDumpParser
from bsod_fixtures.isolation import (
    BLOCKED_AUDIT_EVENTS,
    EXTERNAL_ENV,
    GUARD_STATE,
    GUARDED_ATTRIBUTES,
    ORIGINAL_POPEN,
    AllowProcess,
    ExternalAccessBlocked,
)

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

SENTINEL = 'offline-suite-sentinel'
SENTINEL_ARGV = [SENTINEL]


def AttributeId(entry) -> str:
    '''Test ID of one GUARDED_ATTRIBUTES entry, e.g. socket.socket.connect.'''
    (owner, name, _action) = entry
    prefix = owner.__name__ if isinstance(owner, types.ModuleType) else f'{owner.__module__}.{owner.__qualname__}'
    return f'{prefix}.{name}'


def RefusalOf(value) -> str | None:
    '''The action a guard stand-in refuses, or None for anything else; found by inspection, never by calling.'''
    return getattr(value, 'offlineRefusal', None)


def BackendSentinel(*args, **kwargs):
    '''Stands in for a real process start in the self-tests; reaching it fails the test.'''
    raise AssertionError('offline suite self-test reached a real process start')


@pytest.fixture
def fxtProcessBackendSentinel(monkeypatch):
    '''Replace the real Popen backend (_execute_child, which forks the child) with BackendSentinel.'''
    monkeypatch.setattr(ORIGINAL_POPEN, '_execute_child', BackendSentinel)


@pytest.fixture
def fxtParserLaunchSentinel(monkeypatch):
    '''Replace the parser runner's process start with BackendSentinel, so a broken refusal cannot start the parser.'''
    monkeypatch.setattr(components, 'ORIGINAL_POPEN', BackendSentinel)


def test_OfflineGuard_IsActiveAndEveryFixtureIsRegistered(request):
    assert GUARD_STATE['isActive'] is True
    assert GUARD_STATE['tempRoot'] is not None
    names = sorted(
        name for moduleName in FIXTURE_MODULES for name in vars(importlib.import_module(moduleName))
        if name.startswith('fxt')
    )
    assert set(GUARD_FIXTURES) <= set(names)
    for name in names:
        request.getfixturevalue(name)


@pytest.mark.parametrize('entry', GUARDED_ATTRIBUTES, ids=AttributeId)
def test_OfflineGuard_ReplacesEachEntryPointWithARefusal(entry):
    (owner, name, action) = entry
    standIn = getattr(owner, name)
    # Recognized before it is called: without the guard this fails here and the original is never called.
    assert RefusalOf(standIn) == action
    with pytest.raises(ExternalAccessBlocked, match=re.escape(action)):
        standIn(SENTINEL)


@pytest.mark.parametrize('helper', [subprocess.run, subprocess.call, subprocess.check_output],
                         ids=lambda helper: f'subprocess.{helper.__name__}')
def test_OfflineGuard_RefusesTheSubprocessHelpers(fxtProcessBackendSentinel, helper):
    # The helpers look Popen up in the subprocess module when called; it must be the stand-in before any call.
    assert RefusalOf(subprocess.Popen) is not None
    with pytest.raises(ExternalAccessBlocked):
        helper(SENTINEL_ARGV)


@pytest.mark.parametrize('event', sorted(BLOCKED_AUDIT_EVENTS))
def test_OfflineGuard_AuditHookRefusesEachBlockedEvent(event):
    # sys.audit only runs the audit hooks; without the hook nothing is raised and the test fails.
    with pytest.raises(ExternalAccessBlocked, match=re.escape(event)):
        sys.audit(event, SENTINEL, SENTINEL_ARGV, None, None)


def test_OfflineGuard_AuditHookAdmitsOnlyTheAllowedArgvWhileActive(monkeypatch):
    sys.audit('offline-suite.unrelated-event', SENTINEL)
    with AllowProcess(SENTINEL_ARGV):
        sys.audit('subprocess.Popen', SENTINEL, SENTINEL_ARGV, None, None)
        with pytest.raises(ExternalAccessBlocked):
            sys.audit('subprocess.Popen', SENTINEL, [*SENTINEL_ARGV, 'extra'], None, None)
        with pytest.raises(ExternalAccessBlocked):
            sys.audit('socket.connect', SENTINEL, (SENTINEL, 0))
    with pytest.raises(ExternalAccessBlocked):
        sys.audit('subprocess.Popen', SENTINEL, SENTINEL_ARGV, None, None)
    # Outside a suite module the hook does nothing.
    monkeypatch.setitem(GUARD_STATE, 'isActive', False)
    sys.audit('socket.connect', SENTINEL, (SENTINEL, 0))


def test_OfflineGuard_RefusalCannotBeAbsorbedByBroadExceptionHandlers():
    assert not issubclass(ExternalAccessBlocked, Exception)
    absorbed = False
    with pytest.raises(ExternalAccessBlocked):
        try:
            sys.audit('socket.connect', SENTINEL, (SENTINEL, 0))
        except Exception:  # noqa: BLE001 - the point: a broad handler in the code under test cannot absorb it
            absorbed = True
    assert not absorbed


def test_OfflineGuard_PointsClusterAndSshSettingsAtNothing(tmp_path):
    assert os.environ['KUBECONFIG'] == str(tmp_path / 'no-kubeconfig')
    assert not (tmp_path / 'no-kubeconfig').exists()
    assert os.environ['HOME'] == str(tmp_path / 'home')
    assert [name for name in EXTERNAL_ENV if name in os.environ] == []


@pytest.mark.parametrize('argList', [
    pytest.param(['/etc/hostname'], id='absolute-path-outside'),
    pytest.param(['../outside.dmp'], id='relative-path-outside'),
    pytest.param(['--dir', '/'], id='directory-outside'),
    pytest.param(['--help'], id='other-option'),
])
def test_DumpParser_RefusesArgumentsOutsideTheTestDirectory(fxtParserLaunchSentinel, fxtDumpParser, argList):
    with pytest.raises(ExternalAccessBlocked):
        fxtDumpParser(argList)


def test_DumpParser_RefusesASymlinkThatLeavesTheTestDirectory(fxtParserLaunchSentinel, fxtDumpParser, tmp_path):
    link = tmp_path / 'escape.dmp'
    link.symlink_to('/etc/hostname')
    with pytest.raises(ExternalAccessBlocked):
        fxtDumpParser([str(link)])


def test_DumpParser_RefusesAWorkingDirectoryOutsideTheSuiteTemporaryBase(fxtParserLaunchSentinel):
    with pytest.raises(ExternalAccessBlocked):
        RunDumpParser(Path('/nonexistent-bsod-offline-suite'), [])


def test_DumpParser_RefusesToStartWithoutAnActiveGuard(fxtParserLaunchSentinel, monkeypatch, tmp_path):
    monkeypatch.setitem(GUARD_STATE, 'isActive', False)
    with pytest.raises(ExternalAccessBlocked):
        RunDumpParser(tmp_path, [])


@pytest.mark.parser
def test_DumpParser_ShadowsClusterGuestAndNetworkCommands(fxtDumpParser, fxtArtifacts, tmp_path):
    (status, _report, _stderr) = fxtDumpParser([str(fxtArtifacts.Write('MEMORY.DMP', Pagedu64Bytes(0x0A)))])
    assert status == 0
    stubDir = tmp_path / 'blocked-bin'
    assert sorted(path.name for path in stubDir.iterdir()) == sorted(BLOCKED_COMMANDS)
    for stub in stubDir.iterdir():
        assert os.access(stub, os.X_OK)
        assert stub.read_text(encoding='utf-8').endswith('exit 97\n')
    assert not (tmp_path / 'blocked.log').exists()
    assert sorted(path.name for path in (tmp_path / 'tool-bin').iterdir()) == sorted(PARSER_TOOLS)
