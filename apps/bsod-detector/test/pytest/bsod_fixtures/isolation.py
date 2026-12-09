'''
Fail-closed isolation for the offline suite.

Two layers, active for every test module of the suite (fxtOfflineModuleGuard, autouse, module scope, so module-scoped
fixtures are covered too):
  - the Python entry points that start a process (subprocess.Popen and the os process functions) or open a connection
    (socket connect, create_connection, getaddrinfo) are replaced by stand-ins that refuse;
  - an audit hook refuses the interpreter's own audit events for those operations, which C code raises as well
    (for example socket.gethostbyname, socket.sendto or a raw _socket connect).
Both raise ExternalAccessBlocked. fxtOfflineGuard (autouse, function scope) also gives each test an empty HOME, a
KUBECONFIG that does not exist and no cluster, proxy or SSH agent variables.

These layers catch accidental process or network use by the suite and the local scripts it calls; they are not a
security sandbox. Code can still reach the operating system in ways neither layer sees (for example ctypes or a C
extension), so the suite runs only trusted local code.

The only process allowed is the local dump-header parser: components.RunDumpParser starts it with ORIGINAL_POPEN inside
AllowProcess, which admits that one argv, and only for a working directory under the suite's temporary base.
'''
import os
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

# Captured at import, before the guard replaces subprocess.Popen; used only by components.RunDumpParser.
ORIGINAL_POPEN = subprocess.Popen

# os functions that start or replace a process.
PROCESS_FUNCTIONS = (
    'system', 'popen', 'fork', 'forkpty', 'posix_spawn', 'posix_spawnp',
    'execl', 'execle', 'execlp', 'execlpe', 'execv', 'execve', 'execvp', 'execvpe',
    'spawnl', 'spawnle', 'spawnlp', 'spawnlpe', 'spawnv', 'spawnve', 'spawnvp', 'spawnvpe',
)
# Audit events refused while the guard is active (see the Python audit events table).
BLOCKED_AUDIT_EVENTS = frozenset({
    'subprocess.Popen', 'os.system', 'os.exec', 'os.fork', 'os.forkpty', 'os.posix_spawn', 'os.spawn',
    'socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo',
    'socket.sendto', 'socket.sendmsg',
})
# Python entry points fxtOfflineModuleGuard replaces: (owner, attribute, refused action).
GUARDED_ATTRIBUTES = (
    (subprocess, 'Popen', 'starting a process'),
    *((os, name, f'os.{name}') for name in PROCESS_FUNCTIONS if hasattr(os, name)),
    (socket.socket, 'connect', 'a socket connection'),
    (socket.socket, 'connect_ex', 'a socket connection'),
    (socket, 'create_connection', 'a network connection'),
    (socket, 'getaddrinfo', 'a name lookup'),
)
# Settings that could reach a cluster, a proxy or an SSH agent.
EXTERNAL_ENV = (
    'KUBERNETES_SERVICE_HOST', 'KUBERNETES_SERVICE_PORT', 'SSH_AUTH_SOCK',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy',
)
# Guard state shared with the audit hook and components.RunDumpParser.
GUARD_STATE = {'isActive': False, 'allowedArgv': None, 'tempRoot': None}


class ExternalAccessBlocked(BaseException):
    '''An attempted process or network access; not an Exception, so the code under test cannot absorb it.'''


def Refuse(action: str):
    '''
    Return a stand-in that raises ExternalAccessBlocked naming `action`, whatever it is called with. Its
    `offlineRefusal` attribute holds `action`, so the self-tests recognize it before calling it.
    '''
    def Blocked(*args, **kwargs):
        raise ExternalAccessBlocked(f'offline suite: {action} is not allowed (args={args!r})')
    Blocked.offlineRefusal = action
    return Blocked


def AuditGuard(event: str, args: tuple) -> None:
    '''Audit hook: while the guard is active, refuse BLOCKED_AUDIT_EVENTS except the one process AllowProcess admits.'''
    if (not GUARD_STATE['isActive']) or (event not in BLOCKED_AUDIT_EVENTS):
        return
    allowedArgv = GUARD_STATE['allowedArgv']
    if (event == 'subprocess.Popen') and (allowedArgv is not None) and (list(args[1]) == allowedArgv):
        return
    raise ExternalAccessBlocked(f'offline suite: audit event {event} is not allowed')


# An audit hook cannot be removed again; it does nothing unless a suite module is running (GUARD_STATE['isActive']).
sys.addaudithook(AuditGuard)


@contextmanager
def AllowProcess(argv: list[str]):
    '''Admit exactly one process start with this argv; used only by components.RunDumpParser.'''
    GUARD_STATE['allowedArgv'] = list(argv)
    try:
        yield
    finally:
        GUARD_STATE['allowedArgv'] = None


@pytest.fixture(scope='module', autouse=True)
def fxtOfflineModuleGuard(tmp_path_factory):
    '''Refuse processes and connections for the whole test module, including its module-scoped fixtures.'''
    with pytest.MonkeyPatch.context() as patcher:
        for (owner, name, action) in GUARDED_ATTRIBUTES:
            patcher.setattr(owner, name, Refuse(action))
        GUARD_STATE.update(isActive=True, tempRoot=Path(tmp_path_factory.getbasetemp()).resolve())
        try:
            yield
        finally:
            GUARD_STATE.update(isActive=False, allowedArgv=None, tempRoot=None)


@pytest.fixture(autouse=True)
def fxtOfflineGuard(monkeypatch, tmp_path):
    '''Give each test an empty HOME, a KUBECONFIG that does not exist and no cluster, proxy or SSH agent variables.'''
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('KUBECONFIG', str(tmp_path / 'no-kubeconfig'))
    for name in EXTERNAL_ENV:
        monkeypatch.delenv(name, raising=False)
    yield
