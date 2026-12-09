'''
Self-tests of the suite's fail-closed isolation (bsod_fixtures/isolation.py and the parser runner in
bsod_fixtures/components.py).

The process attempts below name only the harmless `true` command and the network attempts only the loopback discard
port, so even a broken guard could not do anything else; exec and fork are not attempted because a broken guard would
then replace or duplicate the test process.
'''
import _socket
import importlib
import os
import socket
import subprocess
from pathlib import Path

import pytest

from bsod_fixtures import FIXTURE_MODULES
from bsod_fixtures.artifacts import Pagedu64Bytes
from bsod_fixtures.components import BLOCKED_COMMANDS, PARSER_TOOLS, RunDumpParser
from bsod_fixtures.isolation import EXTERNAL_ENV, GUARD_STATE, ExternalAccessBlocked

LOOPBACK_DISCARD = ('127.0.0.1', 9)


def ConnectSocket():
    with socket.socket() as sock:
        sock.connect(LOOPBACK_DISCARD)


def ConnectRawSocket():
    '''Connect through the C-level _socket type, which the Python-level stand-ins do not replace.'''
    sock = _socket.socket()
    try:
        sock.connect(LOOPBACK_DISCARD)
    finally:
        sock.close()


def SendDatagram():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(b'', LOOPBACK_DISCARD)


def test_OfflineGuard_IsActiveAndEveryFixtureIsRegistered(request):
    assert GUARD_STATE['isActive'] is True
    assert GUARD_STATE['tempRoot'] is not None
    names = sorted(
        name for moduleName in FIXTURE_MODULES for name in vars(importlib.import_module(moduleName))
        if name.startswith('fxt')
    )
    assert names
    for name in names:
        request.getfixturevalue(name)


@pytest.mark.parametrize('attempt', [
    pytest.param(lambda: subprocess.run(['true'], check=False), id='subprocess.run'),
    pytest.param(lambda: subprocess.call(['true']), id='subprocess.call'),
    pytest.param(lambda: subprocess.check_output(['true']), id='subprocess.check_output'),
    pytest.param(lambda: subprocess.Popen(['true']), id='subprocess.Popen'),
    pytest.param(lambda: os.system('true'), id='os.system'),
    pytest.param(lambda: os.popen('true'), id='os.popen'),
])
def test_OfflineGuard_RefusesChildProcesses(attempt):
    with pytest.raises(ExternalAccessBlocked):
        attempt()


@pytest.mark.parametrize('attempt', [
    pytest.param(lambda: socket.create_connection(LOOPBACK_DISCARD, timeout=1), id='create_connection'),
    pytest.param(lambda: socket.getaddrinfo('localhost', 80), id='getaddrinfo'),
    pytest.param(ConnectSocket, id='socket.connect'),
    # Refused by the audit hook only:
    pytest.param(ConnectRawSocket, id='raw-socket.connect'),
    pytest.param(lambda: socket.gethostbyname('localhost'), id='gethostbyname'),
    pytest.param(SendDatagram, id='socket.sendto'),
])
def test_OfflineGuard_RefusesNetworkAccess(attempt):
    with pytest.raises(ExternalAccessBlocked):
        attempt()


def test_OfflineGuard_RefusalCannotBeAbsorbedByBroadExceptionHandlers():
    absorbed = False
    with pytest.raises(ExternalAccessBlocked):
        try:
            subprocess.run(['true'], check=False)
        except Exception:  # noqa: BLE001 - the point: a broad handler in the code under test cannot absorb it
            absorbed = True
    assert not absorbed


def test_OfflineGuard_PointsClusterAndSshSettingsAtNothing(tmp_path):
    assert os.environ['KUBECONFIG'] == str(tmp_path / 'no-kubeconfig')
    assert not Path(os.environ['KUBECONFIG']).exists()
    assert os.environ['HOME'] == str(tmp_path / 'home')
    assert [name for name in EXTERNAL_ENV if name in os.environ] == []


@pytest.mark.parametrize('argList', [
    pytest.param(['/etc/hostname'], id='absolute-path-outside'),
    pytest.param(['../outside.dmp'], id='relative-path-outside'),
    pytest.param(['--dir', '/'], id='directory-outside'),
    pytest.param(['--help'], id='other-option'),
])
def test_DumpParser_RefusesArgumentsOutsideTheTestDirectory(fxtDumpParser, argList):
    with pytest.raises(ExternalAccessBlocked):
        fxtDumpParser(argList)


def test_DumpParser_RefusesASymlinkThatLeavesTheTestDirectory(fxtDumpParser, tmp_path):
    link = tmp_path / 'escape.dmp'
    link.symlink_to('/etc/hostname')
    with pytest.raises(ExternalAccessBlocked):
        fxtDumpParser([str(link)])


def test_DumpParser_RefusesAWorkingDirectoryOutsideTheSuiteTemporaryBase():
    with pytest.raises(ExternalAccessBlocked):
        RunDumpParser(Path('/nonexistent-bsod-offline-suite'), [])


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
