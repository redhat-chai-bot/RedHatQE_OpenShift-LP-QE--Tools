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

There is no exemption: the suite starts no process, and no command, argv or path is admitted.

These layers catch accidental process or network use by the suite and the code it calls; they are not a security
sandbox. Code can still reach the operating system in ways neither layer sees (for example ctypes or a C extension),
so the suite runs only trusted local code.
'''
import os
import socket
import subprocess
import sys

import pytest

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
# Guard state read by the audit hook.
GUARD_STATE = {'isActive': False}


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
    '''Audit hook: while the guard is active, refuse every BLOCKED_AUDIT_EVENTS event, whatever its arguments.'''
    if GUARD_STATE['isActive'] and (event in BLOCKED_AUDIT_EVENTS):
        raise ExternalAccessBlocked(f'offline suite: audit event {event} is not allowed')


# An audit hook cannot be removed again; it does nothing unless a suite module is running (GUARD_STATE['isActive']).
sys.addaudithook(AuditGuard)


@pytest.fixture(scope='module', autouse=True)
def fxtOfflineModuleGuard():
    '''Refuse processes and connections for the whole test module, including its module-scoped fixtures.'''
    with pytest.MonkeyPatch.context() as patcher:
        for (owner, name, action) in GUARDED_ATTRIBUTES:
            patcher.setattr(owner, name, Refuse(action))
        GUARD_STATE['isActive'] = True
        try:
            yield
        finally:
            GUARD_STATE['isActive'] = False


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
