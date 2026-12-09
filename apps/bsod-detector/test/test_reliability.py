#!/usr/bin/env python3
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


APP = Path(__file__).resolve().parents[1]
HOST = APP / 'src' / 'scripts' / 'host'
RELIABILITY = HOST / 'reliability.py'
FIXTURES = APP / 'test' / 'fixtures'


def RunHelper(*args, stdin=''):
    return subprocess.run(
        [sys.executable, str(RELIABILITY), *args], input=stdin, text=True,
        capture_output=True, check=False, timeout=10,
    )


def PngBytes():
    import zlib

    def Chunk(kind, payload):
        return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload) & 0xFFFFFFFF)

    return b'\x89PNG\r\n\x1a\n' + Chunk(b'IHDR', struct.pack('>II5B', 1, 1, 8, 2, 0, 0, 0)) + Chunk(b'IEND', b'')


def ElfBytes():
    data = bytearray(124)
    data[:16] = b'\x7fELF\x02\x01\x01' + bytes(9)
    struct.pack_into('<H', data, 0x10, 4)
    struct.pack_into('<Q', data, 0x20, 64)
    struct.pack_into('<H', data, 0x34, 64)
    struct.pack_into('<HH', data, 0x36, 56, 1)
    struct.pack_into('<IIQ', data, 64, 1, 0, 120)
    struct.pack_into('<Q', data, 64 + 32, 4)
    data[120:] = b'CORE'
    return bytes(data)


def Pagedu64Bytes(code=1):
    data = bytearray(0x2000)
    data[:8] = b'PAGEDU64'
    struct.pack_into('<I', data, 0x38, code)
    return bytes(data)


def KubevirtMemoryTargz():
    '''virtctl-style tar.gz whose .memory.dump has KubeVirt e_ehsize=0 / empty phdrs.'''
    import gzip
    import tarfile

    header = bytearray(64)
    header[:16] = b'\x7fELF\x02\x01\x01' + bytes(9)
    struct.pack_into('<H', header, 0x10, 4)
    struct.pack_into('<H', header, 0x34, 0)
    payload = bytes(header) + bytes(64)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as tar:
        info = tarfile.TarInfo(name='vm.memory.dump')
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return gzip.compress(buffer.getvalue())


def EvtxBytes():
    data = bytearray(4096)
    data[:8] = b'ElfFile\x00'
    struct.pack_into('<I', data, 0x78, 4096)
    return bytes(data)


class ReliabilityTests(unittest.TestCase):
    def test_unknown_domstate_fails_at_threshold_instead_of_looping(self):
        for misses in (2, 3, 108):
            result = RunHelper(
                'decision', '--misses', str(misses), '--threshold', '2',
                '--domstate', 'unknown', '--vmi-phase', 'Running', '--pod-present',
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)['reason'], 'ambiguous-domstate-unknown')

    def test_current_pvpanic_corroborates_unavailable_domstate(self):
        result = RunHelper(
            'decision', '--misses', '2', '--threshold', '2', '--domstate', 'unavailable',
            '--vmi-phase', 'Running', '--pod-present', '--pvpanic',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['decision'], 'capture')

    def test_running_domain_after_guest_agent_loss_is_captured(self):
        result = RunHelper(
            'decision', '--misses', '2', '--threshold', '2', '--domstate', 'running',
            '--vmi-phase', 'Running', '--pod-present',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        decision = json.loads(result.stdout)
        self.assertEqual(decision['decision'], 'capture')
        self.assertEqual(decision['reason'], 'qga-threshold-domstate-running')

    def DriveProgress(self, samples, idleSamples=3):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / 'progress-state.json'
            last = None
            for text in samples:
                last = RunHelper(
                    'progress-step', '--device', 'vda', '--state', str(state),
                    '--idle-samples', str(idleSamples), stdin=text,
                )
                if last.returncode != 0 or json.loads(last.stdout)['status'] in {'complete', 'failure'}:
                    return last
            return last

    def test_write_progress_then_quiescence_completes(self):
        samples = json.loads((FIXTURES / 'domstats-progress.json').read_text(encoding='utf-8'))
        result = self.DriveProgress(samples)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['reason'], 'progress-then-quiescence')

    def test_no_progress_at_baseline_completes_but_missing_statistics_fail(self):
        samples = json.loads((FIXTURES / 'domstats-no-progress.json').read_text(encoding='utf-8'))
        result = self.DriveProgress(samples)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['reason'], 'pre-quiescent-at-baseline')

        missing = json.loads((FIXTURES / 'domstats-missing.json').read_text(encoding='utf-8'))
        result = self.DriveProgress(missing)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)['reason'], 'statistics-unavailable')

    def test_structural_artifact_validation(self):
        samples = {'screenshot': PngBytes(), 'memory': ElfBytes(), 'dump': Pagedu64Bytes(), 'evtx': EvtxBytes()}
        with tempfile.TemporaryDirectory() as temporary:
            for kind, data in samples.items():
                path = Path(temporary) / kind
                path.write_bytes(data)
                result = RunHelper('validate-artifact', '--type', kind, '--path', str(path))
                self.assertEqual(result.returncode, 0, (kind, result.stdout, result.stderr))
            # A truncated dump (signature only) fails closed; a complete 0x2000-byte header passes.
            shortDump = Path(temporary) / 'short.dmp'
            shortDump.write_bytes(b'PAGEDU64' + bytes(8))
            short = RunHelper('validate-artifact', '--type', 'dump', '--path', str(shortDump))
            self.assertNotEqual(short.returncode, 0, short.stdout)
            self.assertEqual(json.loads(short.stdout)['format'], 'dump[truncated]')
            fullDump = Path(temporary) / 'full.dmp'
            fullDump.write_bytes(Pagedu64Bytes())
            ok = RunHelper('validate-artifact', '--type', 'dump', '--path', str(fullDump))
            self.assertEqual(ok.returncode, 0, ok.stdout)
            self.assertEqual(json.loads(ok.stdout)['format'], 'dump')

    def test_truncated_and_malformed_artifacts_fail(self):
        malformed = {
            'screenshot': b'\x89PNG\r\n\x1a\nfixture',
            'memory': b'\x7fELFfixture',
            'dump': b'NOTADUMP' + bytes(8),
            'evtx': b'ElfFile\x00fixture',
        }
        with tempfile.TemporaryDirectory() as temporary:
            for kind, data in malformed.items():
                path = Path(temporary) / kind
                path.write_bytes(data)
                self.assertNotEqual(RunHelper('validate-artifact', '--type', kind, '--path', str(path)).returncode, 0, kind)
            badMini = Path(temporary) / 'bad-mini'
            badMini.write_bytes(b'MDMP' + bytes(40))
            self.assertNotEqual(RunHelper('validate-artifact', '--type', 'dump', '--path', str(badMini)).returncode, 0)
            trailing = Path(temporary) / 'memory-with-status'
            trailing.write_bytes(ElfBytes() + b'Domain dumped successfully\n')
            self.assertNotEqual(RunHelper('validate-artifact', '--type', 'memory', '--path', str(trailing)).returncode, 0)

    def test_kubevirt_nonstandard_memory_targz_is_accepted(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'vm-memory.elf.tar.gz'
            path.write_bytes(KubevirtMemoryTargz())
            result = RunHelper('validate-artifact', '--type', 'memory', '--path', str(path))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(json.loads(result.stdout)['format'], 'tar.gz[elf]')

    def test_summary_modes_and_semantic_stage_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / 'MEMORY.DMP').write_bytes(Pagedu64Bytes())
            (out / 'vm-memory.elf').write_bytes(ElfBytes())
            (out / 'System.evtx').write_bytes(EvtxBytes())
            (out / 'recovery.log').write_text('fixture\n', encoding='utf-8')
            (out / 'parse-dump-header.json').write_text('{"ok":true}\n', encoding='utf-8')
            (out / 'events.json').write_text('{"ok":true}\n', encoding='utf-8')
            artifactNames = ('MEMORY.DMP', 'vm-memory.elf', 'System.evtx', 'parse-dump-header.json', 'events.json')

            def WriteManifest():
                rows = [f'{hashlib.sha256((out / name).read_bytes()).hexdigest()}  {name}\n' for name in artifactNames]
                (out / 'checksums.sha256').write_text(''.join(rows), encoding='utf-8')

            WriteManifest()
            errors = out / 'stage-errors.jsonl'
            errors.write_text('', encoding='utf-8')
            result = RunHelper(
                'write-summary', '--out', str(out), '--stage-errors', str(errors),
                '--mode', 'rhov-snapshot-recovery', '--vm', 'fixture-vm', '--namespace', 'fixture-ns', '--run-id', 'fixture-run',
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            summary = json.loads((out / 'evidence-summary.json').read_text(encoding='utf-8'))
            self.assertTrue(summary['ok'])
            self.assertNotIn('screenshot', summary['missingRequiredArtifactTypes'])
            (out / 'events.json').write_text('{"ok":true,"extra":1}\n', encoding='utf-8')
            tampered = RunHelper(
                'write-summary', '--out', str(out), '--stage-errors', str(errors),
                '--mode', 'rhov-snapshot-recovery', '--vm', 'fixture-vm', '--namespace', 'fixture-ns',
            )
            self.assertNotEqual(tampered.returncode, 0)
            self.assertIn('manifest-hash-mismatch', tampered.stdout)
            (out / 'events.json').write_text('{"ok":true}\n', encoding='utf-8')
            (out / 'parse-dump-header.json').write_text('{"ok":false}\n', encoding='utf-8')
            WriteManifest()
            failed = RunHelper(
                'write-summary', '--out', str(out), '--stage-errors', str(errors),
                '--mode', 'rhov-snapshot-recovery', '--vm', 'fixture-vm', '--namespace', 'fixture-ns',
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn('stage-result-reports-failure', failed.stdout)

    def test_summary_requires_named_parser_results_not_arbitrary_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / 'MEMORY.DMP').write_bytes(Pagedu64Bytes())
            (out / 'System.evtx').write_bytes(EvtxBytes())
            (out / 'recovery.log').write_text('fixture\n', encoding='utf-8')
            (out / 'recovery-metadata.json').write_text('{"ok":true}\n', encoding='utf-8')
            (out / 'checksums.sha256').write_text('fixture\n', encoding='utf-8')
            errors = out / 'stage-errors.jsonl'
            errors.write_text('', encoding='utf-8')
            result = RunHelper(
                'write-summary', '--out', str(out), '--stage-errors', str(errors),
                '--mode', 'rhov-snapshot-recovery', '--vm', 'fixture', '--namespace', 'fixture',
            )
            self.assertNotEqual(result.returncode, 0)
            body = json.loads(result.stdout)
            self.assertIn('json:events.json', body['missingRequiredArtifactTypes'])
            self.assertIn('json:parse-dump-header.json', body['missingRequiredArtifactTypes'])

    def test_disk_target_maps_to_exact_vmi_pvc(self):
        vmi = {
            'spec': {'volumes': [
                {'name': 'rootdisk', 'persistentVolumeClaim': {'claimName': 'root-pvc'}},
                {'name': 'tools', 'containerDisk': {'image': 'example.invalid/tools'}},
                {'name': 'data', 'dataVolume': {'name': 'data-pvc'}},
            ]}
        }
        # XML attributes use single quotes; outer double quotes avoid escapes (BP string rule).
        xml = """<domain><devices>
          <disk><target dev='vda'/><alias name='ua-rootdisk'/></disk>
          <disk><target dev='vdb'/><alias name='ua-tools'/></disk>
          <disk><target dev='vdc'/><alias name='ua-data'/></disk>
        </devices></domain>"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'vmi.json').write_text(json.dumps(vmi), encoding='utf-8')
            (root / 'domain.xml').write_text(xml, encoding='utf-8')
            selected = RunHelper('map-disk', '--vmi-json', str(root / 'vmi.json'), '--domain-xml', str(root / 'domain.xml'), '--target', 'vda')
            self.assertEqual(selected.returncode, 0, selected.stdout)
            self.assertEqual(json.loads(selected.stdout)['guestPvc'], 'root-pvc')
            ambiguous = RunHelper('map-disk', '--vmi-json', str(root / 'vmi.json'), '--domain-xml', str(root / 'domain.xml'))
            self.assertNotEqual(ambiguous.returncode, 0)
            wrong = RunHelper('map-disk', '--vmi-json', str(root / 'vmi.json'), '--domain-xml', str(root / 'domain.xml'), '--target', 'vdb')
            self.assertNotEqual(wrong.returncode, 0)


class GuestAgentExitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('guest_agent', HOST / 'guest-agent.py')
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)

    def test_guest_nonzero_exit_is_propagated(self):
        with mock.patch.object(self.module, 'guest_exec', return_value={'exitcode': 7, 'stdout': 'out', 'stderr': 'err'}), \
                mock.patch.object(sys, 'argv', ['guest-agent.py', 'exec', 'fixture.exe']), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            status = self.module.main()
        self.assertEqual(status, 7)

    def test_crash_command_immediate_exit_is_propagated(self):
        launched = {'pid': 42}
        exited = {'exited': True, 'exitcode': 9, 'err-data': base64.b64encode(b'failed').decode()}
        with mock.patch.object(self.module, 'agent', side_effect=[launched, exited]), \
                mock.patch.object(sys, 'argv', ['guest-agent.py', 'exec-crash', 'fixture.exe']), \
                mock.patch.dict(os.environ, {'BSOD_TRIGGER_CONFIRM_TIMEOUT': '2'}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            status = self.module.main()
        self.assertEqual(status, 9)

    def test_crash_command_confirmed_launch_then_disconnect_succeeds(self):
        with mock.patch.object(self.module, 'agent', side_effect=[{'pid': 42}, RuntimeError('transport lost')]), \
                mock.patch.object(sys, 'argv', ['guest-agent.py', 'exec-crash', 'fixture.exe']), \
                mock.patch.dict(os.environ, {'BSOD_TRIGGER_CONFIRM_TIMEOUT': '2'}), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            status = self.module.main()
        self.assertEqual(status, 0)
        self.assertTrue(json.loads(stdout.getvalue())['disconnected'])

    def test_psfile_companion_contract(self):
        companions, arguments = self.module._psfile_args(['--companion', 'local.json', r'C:\Windows\Temp\local.json', '--', '-VerifyOnly'])
        self.assertEqual(companions, [('local.json', r'C:\Windows\Temp\local.json')])
        self.assertEqual(arguments, ['-VerifyOnly'])


# bridge--host-guest.py (run by bsod-watcher.sh; guest-agent.py stays for its other callers): every test replaces
#   `subprocess.run` with FakeOC and the module clock with FakeClock, so no process, cluster, guest or real sleep is
#   reachable. The replies and targets below are inline, inert fixtures.
BRIDGE = HOST / 'bridge--host-guest.py'
QGA_REPLIES = {
    'guest-ping': {'return': {}},
    'guest-exec': {'return': {'pid': 4242}},
    'guest-exec-status-running': {'return': {'exited': False}},
    'guest-exec-status-exited': {
        'return': {'exited': True, 'exitcode': 3, 'out-data': 'Zml4dHVyZSBzdGRvdXQK', 'err-data': 'Zml4dHVyZSBzdGRlcnIK'},
    },
    'guest-exec-status-exited-zero': {'return': {'exited': True, 'exitcode': 0, 'out-data': 'Zml4dHVyZSBvawo='}},
    'guest-exec-status-no-exitcode': {'return': {'exited': True}},
    # Synthetic stand-in for PowerShell refusing a script under a restrictive execution policy.
    'guest-exec-status-policy-blocked': {'return': {'exited': True, 'exitcode': 1, 'err-data': 'RmlsZSBDOlxXaW5kb3dzXFRlbXBcZml4dHVyZS1jaGVjay5wczEgY2Fubm90IGJlIGxvYWRlZCBiZWNhdXNlIHJ1bm5pbmcgc2NyaXB0cyBpcyBkaXNhYmxlZCBvbiB0aGlzIHN5c3RlbS4K'}},
    'guest-exec-without-pid': {'return': {}},
    'guest-file-open': {'return': 1000},
    'guest-file-write': {'return': {'count': 3, 'eof': False}},
    'guest-file-close': {'return': {}},
    'reply-without-return': {'error': {'class': 'GenericError', 'desc': 'fixture agent error'}},
}
BRIDGE_TARGETS = {
    'explicit': {
        'BSOD_DET__NS': 'fixture-ns', 'BSOD_DET__VM__NAME': 'fixture-vm', 'BSOD_DET__POD__NAME': 'virt-launcher-fixture-vm-abcde',
    },
    # The names preflight-rhov.sh exports (bsod-runner.sh passes them on to the watcher).
    'callerExport': {
        'BSOD_DET__NAMESPACE': 'fixture-ns', 'BSOD_DET__VM__NAME': 'fixture-vm',
        'BSOD_DET__POD__NAME': 'virt-launcher-fixture-vm-abcde', 'BSOD_DET__DOMAIN__NAME': 'fixture-ns_fixture-vm',
    },
    # Overlays on top of `explicit`.
    'invalid': {
        'namespaceMismatch': {'BSOD_DET__NAMESPACE': 'other-ns'},
        'domainMismatch': {'BSOD_DET__DOMAIN__NAME': 'other-ns_fixture-vm'},
        'upperCaseVM': {'BSOD_DET__VM__NAME': 'Fixture-VM'},
        'underscoreNamespace': {'BSOD_DET__NS': 'fixture_ns'},
        'optionLikePod': {'BSOD_DET__POD__NAME': '--kubeconfig=fixture'},
        'longNamespace': {'BSOD_DET__NS': 'n' * 64},
        'longVM': {'BSOD_DET__VM__NAME': 'v' * 254},
    },
}


def LoadBridge():
    '''Import bridge--host-guest.py as a fresh module object.'''
    spec = importlib.util.spec_from_file_location('bridge_host_guest', BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def AgentArgv(timeout, qmpCommand, ns='fixture-ns', vmName='fixture-vm', podName='virt-launcher-fixture-vm-abcde'):
    '''The exact `oc` argv the bridge must build for one agent command.'''
    return [
        'oc', '-n', ns, 'exec', podName, '-c', 'compute', '--',
        'virsh', 'qemu-agent-command', '--timeout', str(timeout), f'{ns}_{vmName}', json.dumps(qmpCommand),
    ]


class MockViolation(BaseException):
    '''Raised by FakeOC for a call it must refuse; not an Exception, so the bridge's handlers cannot absorb it.'''


class FakeOC:
    '''
    Inert `subprocess.run` stand-in: records each call and answers from QGA_REPLIES; it never starts a process.

    Each scripted entry answers one call in order: a QGA_REPLIES key, an (exitCode, stdout, stderr) tuple, an exception
    to raise or 'refuse' (a MockViolation). Unscripted calls get the reply for their QMP command (guest-exec-status:
    exited with code 0). A call that is not a bridge agent command (exact argv shape, numeric --timeout, one of
    AGENT_COMMANDS) or whose scripted reply key names another command is recorded in `violations` and raises
    MockViolation.
    '''

    AGENT_COMMANDS = ('guest-ping', 'guest-exec', 'guest-exec-status', 'guest-file-open', 'guest-file-write', 'guest-file-close')

    def __init__(self, *scripted):
        self.scripted = list(scripted)
        self.calls = []
        self.violations = []

    def Refuse(self, reason):
        self.violations.append(reason)
        raise MockViolation(reason)

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        isAgentCommand = (
            (len(argv) == 14) and (argv[:2] == ['oc', '-n']) and (argv[3] == 'exec') and
            (argv[5:11] == ['-c', 'compute', '--', 'virsh', 'qemu-agent-command', '--timeout'])
        )
        if not (isAgentCommand and argv[11].isdigit()):
            self.Refuse(f'unexpected command reached the oc stand-in: {argv}')
        if (kwargs.get('timeout') != int(argv[11]) + 5) or kwargs.get('check') is not False:
            self.Refuse(f'unexpected subprocess options: {kwargs}')
        execute = json.loads(argv[13]).get('execute')
        if execute not in self.AGENT_COMMANDS:
            self.Refuse(f'unexpected QMP command: {argv[13]}')
        entry = self.scripted.pop(0) if self.scripted else None
        if (entry == 'refuse'):
            self.Refuse('scripted refusal')
        if isinstance(entry, str) and (entry != 'reply-without-return'):
            # A reply key names its command, possibly with a -<scenario> suffix; the longest match is that command.
            keyCommand = max((name for name in self.AGENT_COMMANDS if entry == name or entry.startswith(f'{name}-')), key=len, default=None)
            if keyCommand != execute:
                self.Refuse(f'scripted reply {entry!r} answers {execute}')
        if isinstance(entry, BaseException):
            raise entry
        if isinstance(entry, tuple):
            (exitCode, stdout, stderr) = entry
            return subprocess.CompletedProcess(argv, exitCode, stdout, stderr)
        if entry is None:
            entry = 'guest-exec-status-exited-zero' if (execute == 'guest-exec-status') else execute
        return subprocess.CompletedProcess(argv, 0, json.dumps(QGA_REPLIES[entry]), '')

    def Commands(self):
        '''The QMP command names sent, in order.'''
        return [json.loads(argv[13])['execute'] for argv in self.calls]


class FakeClock:
    '''Monotonic clock advanced only by the bridge's sleeps; any wall-clock read fails the test.'''

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def time(self):
        raise AssertionError('bridge--host-guest read the wall clock')


class BridgeTestCase(unittest.TestCase):
    '''Runs the bridge CLI or class with FakeOC, FakeClock and an exact environment.'''

    def setUp(self):
        self.module = LoadBridge()

    @contextlib.contextmanager
    def Patched(self, fakeOC, environ):
        '''Patch `subprocess.run`, the clock and `os.environ` inside the `with` block only; yield the FakeClock.'''
        clock = FakeClock()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(self.module.subprocess, 'run', fakeOC))
            for name in ('monotonic', 'sleep', 'time'):
                stack.enter_context(mock.patch.object(self.module.time, name, getattr(clock, name)))
            stack.enter_context(mock.patch.dict(os.environ, environ, clear=True))
            yield clock

    def RunCLI(self, *args, fakeOC=None, environ=None):
        '''Return (status, stdout, stderr, fakeOC, clock) of one Main() call.'''
        fakeOC = fakeOC or FakeOC()
        environ = BRIDGE_TARGETS['explicit'] if environ is None else environ
        (stdout, stderr) = (io.StringIO(), io.StringIO())
        with self.Patched(fakeOC, environ) as clock, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = self.module.Main(['bridge--host-guest.py', *args])
        self.assertEqual(fakeOC.violations, [])
        return (status, stdout.getvalue(), stderr.getvalue(), fakeOC, clock)

    def AssertOneLineError(self, result, message):
        (status, stdout, stderr, fakeOC, _) = result
        self.assertEqual((status, stdout, stderr), (1, '', f'bridge--host-guest: {message}\n'))
        return fakeOC


class BridgeTargetTests(BridgeTestCase):
    def test_ExplicitTarget_PingUsesComputeContainerAndDerivedDomain(self):
        (status, stdout, stderr, fakeOC, _) = self.RunCLI('ping')
        self.assertEqual((status, stdout, stderr), (0, '{}\n', ''))
        self.assertEqual(fakeOC.calls, [AgentArgv(10, {'execute': 'guest-ping'})])

    def test_CallerExportedTarget_BuildsTheSameCommand(self):
        for environ in (BRIDGE_TARGETS['callerExport'], {**BRIDGE_TARGETS['callerExport'], **BRIDGE_TARGETS['explicit']},
                        {**BRIDGE_TARGETS['explicit'], 'BSOD_DET__DOMAIN__NAME': ''}):
            with self.subTest(environ=sorted(environ)):
                (status, _, _, fakeOC, _) = self.RunCLI('ping', environ=environ)
                self.assertEqual((status, fakeOC.calls), (0, [AgentArgv(10, {'execute': 'guest-ping'})]))

    def test_MissingTargetSetting_ExitsOneBeforeTransport(self):
        expected = {
            'BSOD_DET__NS': 'BSOD_DET__NS or BSOD_DET__NAMESPACE is not set.',
            'BSOD_DET__VM__NAME': 'BSOD_DET__VM__NAME is not set.',
            'BSOD_DET__POD__NAME': 'BSOD_DET__POD__NAME is not set.',
        }
        for (key, message) in expected.items():
            with self.subTest(missing=key):
                environ = {name: value for (name, value) in BRIDGE_TARGETS['explicit'].items() if name != key}
                self.assertEqual(self.AssertOneLineError(self.RunCLI('ping', environ=environ), message).calls, [])

    def test_EmptyTargetSetting_ExitsOneBeforeTransport(self):
        for key in ('BSOD_DET__NS', 'BSOD_DET__VM__NAME', 'BSOD_DET__POD__NAME'):
            with self.subTest(empty=key):
                environ = {**BRIDGE_TARGETS['explicit'], key: ''}
                self.assertEqual(self.AssertOneLineError(self.RunCLI('ping', environ=environ), f'{key} is empty.').calls, [])
        environ = {**BRIDGE_TARGETS['callerExport'], 'BSOD_DET__NAMESPACE': ''}
        self.assertEqual(self.AssertOneLineError(self.RunCLI('ping', environ=environ), 'BSOD_DET__NAMESPACE is empty.').calls, [])

    def test_MalformedOrInconsistentTarget_ExitsOneBeforeTransport(self):
        expected = {
            'namespaceMismatch': 'BSOD_DET__NS and BSOD_DET__NAMESPACE differ.',
            'domainMismatch': "BSOD_DET__DOMAIN__NAME 'other-ns_fixture-vm' is not the target domain 'fixture-ns_fixture-vm'.",
            'upperCaseVM': "The VM name 'Fixture-VM' is not a Kubernetes name.",
            'underscoreNamespace': "The Namespace 'fixture_ns' is not a Kubernetes name.",
            'optionLikePod': "The virt-launcher Pod name '--kubeconfig=fixture' is not a Kubernetes name.",
            'longNamespace': f"The Namespace {'n' * 64!r} is not a Kubernetes name.",
            'longVM': f"The VM name {'v' * 254!r} is not a Kubernetes name.",
        }
        self.assertEqual(sorted(expected), sorted(BRIDGE_TARGETS['invalid']))
        for (name, overlay) in BRIDGE_TARGETS['invalid'].items():
            with self.subTest(invalid=name):
                environ = {**BRIDGE_TARGETS['explicit'], **overlay}
                self.assertEqual(self.AssertOneLineError(self.RunCLI('exec', 'fixture.exe', environ=environ), expected[name]).calls, [])

    def test_TargetIsInstanceStateReadAtConstruction(self):
        with self.Patched(FakeOC(), BRIDGE_TARGETS['explicit']):
            fromEnviron = self.module.GuestAgent()
            fromArguments = self.module.GuestAgent('other-ns', 'other-vm', 'virt-launcher-other-vm-fghij')
            os.environ['BSOD_DET__VM__NAME'] = 'changed-vm'
            later = self.module.GuestAgent()
        self.assertEqual((fromEnviron.ns, fromEnviron.vmName, fromEnviron.podName, fromEnviron.domain),
                         ('fixture-ns', 'fixture-vm', 'virt-launcher-fixture-vm-abcde', 'fixture-ns_fixture-vm'))
        self.assertEqual((fromArguments.domain, fromArguments.podName), ('other-ns_other-vm', 'virt-launcher-other-vm-fghij'))
        self.assertEqual(later.domain, 'fixture-ns_changed-vm')
        # Arguments never mix with the environment: all three replace it (and its BSOD_DET__DOMAIN__NAME), some are refused.
        with self.Patched(FakeOC(), BRIDGE_TARGETS['callerExport']):
            fromArguments = self.module.GuestAgent('other-ns', 'other-vm', 'virt-launcher-other-vm-fghij')
            self.assertEqual((fromArguments.domain, fromArguments.podName), ('other-ns_other-vm', 'virt-launcher-other-vm-fghij'))
            for partial in (('other-ns',), ('other-ns', 'other-vm'), (None, None, 'virt-launcher-other-vm-fghij')):
                with self.subTest(partial=partial), self.assertRaisesRegex(self.module.TargetError, 'or none of them'):
                    self.module.GuestAgent(*partial)
        # No module-level target or discovery state, unlike guest-agent.py.
        for name in ('NS', 'VM', 'POD', 'DOM', '_resolved', 'resolve_target', '_resolve_pod'):
            self.assertFalse(hasattr(self.module, name), name)


class BridgeCLITests(BridgeTestCase):
    def test_NoArgumentsOrHelp_PrintUsageWithoutTargetOrTransport(self):
        for (args, expectedStatus) in (((), 2), (('-h',), 0), (('--help',), 0)):
            with self.subTest(args=args):
                (status, stdout, stderr, fakeOC, _) = self.RunCLI(*args, environ={})
                self.assertEqual((status, stderr, fakeOC.calls), (expectedStatus, '', []))
                self.assertIn('bridge--host-guest.py psfile <local.ps1>', stdout)
                self.assertIn('BSOD_DET__NAMESPACE', stdout)
                self.assertNotIn('exec-crash', stdout)

    def test_UnknownOrUnsupportedCommand_ExitsTwoWithoutTargetOrTransport(self):
        # exec-crash, get and exec-nowait are guest-agent.py subcommands; this bridge does not provide them.
        for subCmd in ('exec-crash', 'get', 'exec-nowait', 'bogus'):
            with self.subTest(subCmd=subCmd):
                (status, stdout, stderr, fakeOC, _) = self.RunCLI(subCmd, 'fixture-a', 'fixture-b', environ={})
                self.assertEqual((status, stdout, stderr, fakeOC.calls), (2, '', f'Unknown cmd: {subCmd}\n', []))
        self.assertFalse(hasattr(self.module.GuestAgent, 'GuestExecCrash'))

    def test_MissingOrMalformedArguments_ExitTwoWithoutTargetOrTransport(self):
        cases = {
            ('exec',): 'The `exec` requires a program.\n',
            ('psfile',): 'The `psfile` requires a local PowerShell file.\n',
            ('put', 'local-only'): 'The `put` requires a local path and a guest path.\n',
            ('psfile', 'fixture.ps1', '--companion', 'local.json'):
                'The `psfile` expects --companion <local> <guest-path> entries followed by -- and PowerShell args.\n',
        }
        for (args, message) in cases.items():
            with self.subTest(args=args):
                (status, stdout, stderr, fakeOC, _) = self.RunCLI(*args, environ={})
                self.assertEqual((status, stdout, stderr, fakeOC.calls), (2, '', message, []))

    def test_PsfileCompanionArguments_SplitAtDoubleDash(self):
        parse = self.module.ParsePSfileArgs
        self.assertEqual(parse(['--companion', 'local.json', 'C:\\Windows\\Temp\\local.json', '--', '-VerifyOnly']),
                         ([('local.json', 'C:\\Windows\\Temp\\local.json')], ['-VerifyOnly']))
        self.assertEqual(parse(['-VerifyOnly', '--', 'x']), ([], ['-VerifyOnly', '--', 'x']))


class BridgeTransportTests(BridgeTestCase):
    def test_Exec_RelaysGuestOutputAndExitCode(self):
        fakeOC = FakeOC('guest-exec', 'guest-exec-status-running', 'guest-exec-status-exited')
        (status, stdout, stderr, _, clock) = self.RunCLI('exec', 'fixture.exe', '/fixture-arg', fakeOC=fakeOC)
        self.assertEqual((status, stdout, stderr), (3, 'fixture stdout\n', 'fixture stderr\n'))
        launch = {'execute': 'guest-exec', 'arguments': {'path': 'fixture.exe', 'arg': ['/fixture-arg'], 'capture-output': True}}
        poll = {'execute': 'guest-exec-status', 'arguments': {'pid': 4242}}
        self.assertEqual(fakeOC.calls, [AgentArgv(300, launch), AgentArgv(300, poll), AgentArgv(300, poll)])
        self.assertEqual(clock.sleeps, [3])

    def test_Exec_TimeoutIs124AndMissingExitCodeIs125(self):
        running = FakeOC('guest-exec', *['guest-exec-status-running'] * 200)
        (status, stdout, stderr, _, clock) = self.RunCLI('exec', 'fixture.exe', fakeOC=running)
        self.assertEqual((status, stdout, stderr), (124, '', 'Waited 600s without exit.\n'))
        self.assertEqual(sum(clock.sleeps), 600)
        noCode = FakeOC('guest-exec', 'guest-exec-status-no-exitcode')
        self.assertEqual(self.RunCLI('exec', 'fixture.exe', fakeOC=noCode)[:3], (125, '', 'Guest command did not report an exit code.\n'))

    def test_Exec_StatusPollErrorsAreRetriedUntilTheLastTenSeconds(self):
        retried = FakeOC('guest-exec', (1, '', 'error: fixture poll lost'), 'guest-exec-status-exited')
        self.assertEqual(self.RunCLI('exec', 'fixture.exe', fakeOC=retried)[0], 3)
        failing = FakeOC('guest-exec', *[(1, '', 'error: fixture poll lost')] * 200)
        fakeOC = self.AssertOneLineError(
            self.RunCLI('exec', 'fixture.exe', fakeOC=failing),
            'The `guest-exec` timed out waiting for pid 4242: The `virsh` failed (timeout=300): error: fixture poll lost',
        )
        # Polls every 3s from t=0 while more than 10s remain: t=0..588 retried, t=591 raised.
        self.assertEqual(fakeOC.Commands().count('guest-exec-status'), 198)

    def test_Exec_LaunchReplyWithoutPidIsOneLineErrorWithoutPolling(self):
        fakeOC = self.AssertOneLineError(self.RunCLI('exec', 'fixture.exe', fakeOC=FakeOC('guest-exec-without-pid')),
                                         'The `guest-exec` reply has no pid: {}')
        self.assertEqual(fakeOC.Commands(), ['guest-exec'])

    def test_TransportFailures_AreOneLineErrors(self):
        cases = (
            ((1, '', 'error: fixture transport refused\n'), 'The `virsh` failed (timeout=10): error: fixture transport refused'),
            ((0, 'not json', ''), 'Invalid response from `virsh`: not json: Expecting value: line 1 column 1 (char 0)'),
            ('reply-without-return', 'Invalid response from `virsh`: ' + json.dumps(QGA_REPLIES['reply-without-return']) + ": 'return'"),
            (FileNotFoundError(2, 'No such file or directory', 'oc'), "The `oc exec` failed: [Errno 2] No such file or directory: 'oc'"),
            # The exception's own text would repeat this argv in full.
            (subprocess.TimeoutExpired(['oc', '-n', 'fixture-ns', 'x' * 90000], 15), 'The `oc exec` of guest-ping timed out after 15s.'),
            ((1, '', 'error: fixture transport refused\ncommand terminated with exit code 1\n'),
             'The `virsh` failed (timeout=10): error: fixture transport refused command terminated with exit code 1'),
            ((0, 'x' * 2000, ''), 'Invalid response from `virsh`: ' + 'x' * (497 - len('Invalid response from `virsh`: ')) + '...'),
        )
        for (entry, message) in cases:
            with self.subTest(message=message[:80]):
                self.AssertOneLineError(self.RunCLI('ping', fakeOC=FakeOC(entry)), message)
        self.assertEqual(self.module.errorLimit, len(message))

    def test_Exec_StatusReplyThatIsNotAnObjectIsRetriedAsAPollError(self):
        fakeOC = FakeOC('guest-exec', (0, json.dumps({'return': []}), ''), 'guest-exec-status-exited')
        (status, stdout, _, _, clock) = self.RunCLI('exec', 'fixture.exe', fakeOC=fakeOC)
        self.assertEqual((status, stdout, fakeOC.Commands(), clock.sleeps), (3, 'fixture stdout\n', ['guest-exec'] + ['guest-exec-status'] * 2, [3]))

    def test_FakeOC_RefusesUnexpectedOrMismatchedCommands(self):
        # The stand-in itself fails closed; MockViolation escapes the bridge's error handling.
        cases = (
            (None, {'execute': 'guest-shutdown'}, '10', 'unexpected QMP command'),
            ('guest-exec', {'execute': 'guest-ping'}, '10', "scripted reply 'guest-exec' answers guest-ping"),
            ('guest-exec-status-exited', {'execute': 'guest-exec'}, '300', "scripted reply 'guest-exec-status-exited' answers guest-exec"),
            (None, {'execute': 'guest-ping'}, 'soon', 'unexpected command reached the oc stand-in'),
        )
        for (scripted, qmp, timeout, reason) in cases:
            with self.subTest(reason=reason):
                fakeOC = FakeOC(*([scripted] if scripted else []))
                argv = AgentArgv(10, qmp)
                argv[11] = timeout
                with self.assertRaises(MockViolation):
                    fakeOC(argv, timeout=(int(timeout) + 5) if timeout.isdigit() else 15, check=False)
                self.assertEqual(len(fakeOC.violations), 1)
                self.assertIn(reason, fakeOC.violations[0])

    def test_RefusedCall_IsNotAbsorbedByPollRetries(self):
        # A refused status poll must fail the test, not be retried as an agent error.
        fakeOC = FakeOC('guest-exec', 'refuse')
        with self.assertRaises(MockViolation):
            self.RunCLI('exec', 'fixture.exe', fakeOC=fakeOC)
        self.assertEqual((fakeOC.Commands(), fakeOC.violations), (['guest-exec', 'guest-exec-status'], ['scripted refusal']))

    def test_Put_ReadsTheLocalFileFirstChunksAndAlwaysCloses(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, 'missing.bin')
            fakeOC = self.AssertOneLineError(self.RunCLI('put', missing, 'C:\\fixture\\missing.bin'),
                                             f"[Errno 2] No such file or directory: '{missing}'")
            self.assertEqual(fakeOC.calls, [])
            local = Path(tmp, 'fixture.bin')
            local.write_bytes(b'x' * (64 * 1024 + 1))
            (status, stdout, _, fakeOC, _) = self.RunCLI('put', str(local), 'C:\\fixture\\fixture.bin')
            self.assertEqual((status, stdout), (0, 'Wrote 65537 bytes: C:\\fixture\\fixture.bin\n'))
            self.assertEqual(fakeOC.Commands(), ['guest-file-open', 'guest-file-write', 'guest-file-write', 'guest-file-close'])
            chunks = [base64.b64decode(json.loads(argv[13])['arguments']['buf-b64']) for argv in fakeOC.calls[1:3]]
            self.assertEqual([len(chunk) for chunk in chunks], [64 * 1024, 1])
            failing = FakeOC('guest-file-open', (1, '', 'error: fixture write lost'))
            fakeOC = self.AssertOneLineError(self.RunCLI('put', str(local), 'C:\\fixture\\fixture.bin', fakeOC=failing),
                                             'The `virsh` failed (timeout=600): error: fixture write lost')
            self.assertEqual(fakeOC.Commands(), ['guest-file-open', 'guest-file-write', 'guest-file-close'])

    def test_Psfile_UploadsToWindowsTempThenRunsPowerShellOnOneTarget(self):
        with tempfile.TemporaryDirectory() as tmp:
            (script, companion) = (Path(tmp, 'fixture-check.ps1'), Path(tmp, 'fixture.json'))
            script.write_text('Write-Output fixture\n')
            companion.write_text('{}\n')
            fakeOC = FakeOC(*['guest-file-open', 'guest-file-write', 'guest-file-close'] * 2, 'guest-exec', 'guest-exec-status-exited')
            (status, stdout, stderr, _, _) = self.RunCLI('psfile', str(script), '--companion', str(companion),
                                                         'C:\\Windows\\Temp\\fixture.json', '--', '-VerifyOnly',
                                                         fakeOC=fakeOC, environ=BRIDGE_TARGETS['callerExport'])
        self.assertEqual((status, stdout), (3, 'fixture stdout\n'))
        self.assertIn('Uploaded 21 bytes: C:\\Windows\\Temp\\fixture-check.ps1\n', stderr)
        opened = [json.loads(argv[13])['arguments']['path'] for argv in fakeOC.calls if 'guest-file-open' in argv[13]]
        self.assertEqual(opened, ['C:\\Windows\\Temp\\fixture-check.ps1', 'C:\\Windows\\Temp\\fixture.json'])
        launched = json.loads(fakeOC.calls[6][13])['arguments']
        self.assertEqual((launched['path'], launched['arg']),
                         ('powershell.exe', ['-NoProfile', '-File', 'C:\\Windows\\Temp\\fixture-check.ps1', '-VerifyOnly']))
        # The target read once for this run is reused for all eight agent commands.
        targets = {(argv[2], argv[4], argv[12]) for argv in fakeOC.calls}
        self.assertEqual((len(fakeOC.calls), targets), (8, {('fixture-ns', 'virt-launcher-fixture-vm-abcde', 'fixture-ns_fixture-vm')}))

    def test_Psfile_HonorsTheConfiguredExecutionPolicy(self):
        # Inert: the scripted reply stands in for a guest whose policy blocks the uploaded script. The bridge passes
        #   no -ExecutionPolicy, relays the refusal and exit code, and does not try again some other way.
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp, 'fixture-check.ps1')
            script.write_text('Write-Output fixture\n')
            fakeOC = FakeOC('guest-file-open', 'guest-file-write', 'guest-file-close', 'guest-exec', 'guest-exec-status-policy-blocked')
            (status, stdout, stderr, _, _) = self.RunCLI('psfile', str(script), fakeOC=fakeOC)
        self.assertEqual((status, stdout), (1, ''))
        self.assertTrue(stderr.endswith('cannot be loaded because running scripts is disabled on this system.\n'), stderr)
        self.assertEqual(fakeOC.Commands(), ['guest-file-open', 'guest-file-write', 'guest-file-close', 'guest-exec', 'guest-exec-status'])
        launched = json.loads(fakeOC.calls[3][13])['arguments']
        self.assertEqual((launched['path'], launched['arg']), ('powershell.exe', ['-NoProfile', '-File', 'C:\\Windows\\Temp\\fixture-check.ps1']))
        self.assertNotIn('executionpolicy', ' '.join(launched['arg']).lower())


if __name__ == '__main__':
    unittest.main()
