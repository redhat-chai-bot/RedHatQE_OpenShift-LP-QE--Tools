'''
Self-tests of the suite's isolation (../bsod_fixture/libs/isolation.py).

Every check is inert, so a missing or broken guard makes it fail without starting a process or opening a socket:
  - a stand-in is recognized by inspection first, and only that recognized stand-in is called, with sentinel arguments;
  - the subprocess helpers are called only once Popen is recognized as the stand-in, and the real process backend is
    replaced by a sentinel as well;
  - the audit hook is driven by synthetic events from sys.audit, which runs the hooks and performs no operation.
'''
import importlib
import os
import re
import subprocess
import sys
import types

import pytest

from bsod_fixture.libs import FIXTURE_MODULES, GUARD_FIXTURES
from bsod_fixture.libs.isolation import (
    BLOCKED_AUDIT_EVENTS,
    EXTERNAL_ENV,
    GUARD_STATE,
    GUARDED_ATTRIBUTES,
    ExternalAccessBlocked,
)

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

SENTINEL = 'offline-suite-sentinel'
SENTINEL_ARGV = [SENTINEL]
# The real Popen class, captured at collection, before any guard is active; it is never called, only given
#   BackendSentinel as its process start by fxtProcessBackendSentinel.
REAL_POPEN = subprocess.Popen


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
    assert isinstance(REAL_POPEN, type) and RefusalOf(REAL_POPEN) is None, 'REAL_POPEN is not the real Popen class'
    monkeypatch.setattr(REAL_POPEN, '_execute_child', BackendSentinel)


def test_OfflineGuard_IsActiveAndEveryFixtureIsRegistered(request):
    # Only the on/off switch: the guard keeps no allowance for any command, argv or path.
    assert GUARD_STATE == {'isActive': True}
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


def test_OfflineGuard_AuditHookIgnoresOtherEventsAndActsOnlyWhileActive(monkeypatch):
    sys.audit('offline-suite.unrelated-event', SENTINEL)
    with pytest.raises(ExternalAccessBlocked):
        sys.audit('subprocess.Popen', SENTINEL, SENTINEL_ARGV, None, None)
    # Outside a suite module the hook does nothing.
    monkeypatch.setitem(GUARD_STATE, 'isActive', False)
    sys.audit('subprocess.Popen', SENTINEL, SENTINEL_ARGV, None, None)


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
