#!/usr/bin/env python3
import __future__
import base64
import contextlib
import hashlib
import importlib.util
import inspect
import io
import json
import struct
import subprocess
import sys
import tempfile
import types
import typing
import unittest
from pathlib import Path
from unittest import mock


APP = Path(__file__).resolve().parents[1]
HOST = APP / "src" / "scripts" / "host"
RELIABILITY = HOST / "reliability.py"
FIXTURES = APP / "test" / "fixtures"


def run_helper(*args, stdin=""):
    return subprocess.run(
        [sys.executable, str(RELIABILITY), *args], input=stdin, text=True,
        capture_output=True, check=False, timeout=10,
    )


def png_bytes():
    import zlib

    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">II5B", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IEND", b"")


def elf_bytes():
    data = bytearray(124)
    data[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<H", data, 0x10, 4)
    struct.pack_into("<Q", data, 0x20, 64)
    struct.pack_into("<H", data, 0x34, 64)
    struct.pack_into("<HH", data, 0x36, 56, 1)
    struct.pack_into("<IIQ", data, 64, 1, 0, 120)
    struct.pack_into("<Q", data, 64 + 32, 4)
    data[120:] = b"CORE"
    return bytes(data)


def pagedu64_bytes(code=1):
    data = bytearray(0x2000)
    data[:8] = b"PAGEDU64"
    struct.pack_into("<I", data, 0x38, code)
    return bytes(data)


def minidump_bytes():
    data = bytearray(44)
    data[:4] = b"MDMP"
    struct.pack_into("<II", data, 8, 1, 32)
    return bytes(data)


def evtx_bytes():
    data = bytearray(4096)
    data[:8] = b"ElfFile\x00"
    struct.pack_into("<I", data, 0x78, 4096)
    return bytes(data)


class ReliabilityTests(unittest.TestCase):
    def test_unknown_domstate_fails_at_threshold_instead_of_looping(self):
        for misses in (2, 3, 108):
            result = run_helper(
                "decision", "--misses", str(misses), "--threshold", "2",
                "--domstate", "unknown", "--vmi-phase", "Running", "--pod-present",
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)["reason"], "ambiguous-domstate-unknown")

    def test_current_pvpanic_corroborates_unavailable_domstate(self):
        result = run_helper(
            "decision", "--misses", "2", "--threshold", "2", "--domstate", "unavailable",
            "--vmi-phase", "Running", "--pod-present", "--pvpanic",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["decision"], "capture")

    def test_running_domain_after_guest_agent_loss_is_captured(self):
        result = run_helper(
            "decision", "--misses", "2", "--threshold", "2", "--domstate", "running",
            "--vmi-phase", "Running", "--pod-present",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        decision = json.loads(result.stdout)
        self.assertEqual(decision["decision"], "capture")
        self.assertEqual(decision["reason"], "qga-threshold-domstate-running")

    def test_write_progress_then_quiescence_completes(self):
        sequence = (FIXTURES / "domstats-progress.json").read_text(encoding="utf-8")
        result = run_helper("progress-sequence", "--device", "vda", "--idle-samples", "3", stdin=sequence)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["reason"], "progress-then-quiescence")

    def test_no_progress_at_baseline_completes_but_missing_statistics_fail(self):
        result = run_helper(
            "progress-sequence", "--device", "vda",
            stdin=(FIXTURES / "domstats-no-progress.json").read_text(encoding="utf-8"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["reason"], "pre-quiescent-at-baseline")

        result = run_helper(
            "progress-sequence", "--device", "vda",
            stdin=(FIXTURES / "domstats-missing.json").read_text(encoding="utf-8"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["reason"], "statistics-unavailable")

    def test_structural_artifact_validation(self):
        samples = {"screenshot": png_bytes(), "memory": elf_bytes(), "dump": pagedu64_bytes(), "evtx": evtx_bytes()}
        with tempfile.TemporaryDirectory() as temporary:
            for kind, data in samples.items():
                path = Path(temporary) / kind
                path.write_bytes(data)
                result = run_helper("validate-artifact", "--type", kind, "--path", str(path))
                self.assertEqual(result.returncode, 0, (kind, result.stdout, result.stderr))
            mini = Path(temporary) / "mini.dmp"
            mini.write_bytes(minidump_bytes())
            self.assertEqual(run_helper("validate-artifact", "--type", "dump", "--path", str(mini)).returncode, 0)

    def test_truncated_and_malformed_artifacts_fail(self):
        malformed = {
            "screenshot": b"\x89PNG\r\n\x1a\nfixture",
            "memory": b"\x7fELFfixture",
            "dump": b"PAGEDU64" + bytes(8),
            "evtx": b"ElfFile\x00fixture",
        }
        with tempfile.TemporaryDirectory() as temporary:
            for kind, data in malformed.items():
                path = Path(temporary) / kind
                path.write_bytes(data)
                self.assertNotEqual(run_helper("validate-artifact", "--type", kind, "--path", str(path)).returncode, 0, kind)
            bad_mini = Path(temporary) / "bad-mini"
            bad_mini.write_bytes(b"MDMP" + bytes(40))
            self.assertNotEqual(run_helper("validate-artifact", "--type", "dump", "--path", str(bad_mini)).returncode, 0)
            trailing = Path(temporary) / "memory-with-status"
            trailing.write_bytes(elf_bytes() + b"Domain dumped successfully\n")
            self.assertNotEqual(run_helper("validate-artifact", "--type", "memory", "--path", str(trailing)).returncode, 0)

    def test_summary_modes_and_semantic_stage_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / "MEMORY.DMP").write_bytes(pagedu64_bytes())
            (out / "vm-memory.elf").write_bytes(elf_bytes())
            (out / "System.evtx").write_bytes(evtx_bytes())
            (out / "recovery.log").write_text("fixture\n", encoding="utf-8")
            (out / "parse-dump-header.json").write_text('{"ok":true}\n', encoding="utf-8")
            (out / "events.json").write_text('{"ok":true}\n', encoding="utf-8")
            artifact_names = ("MEMORY.DMP", "vm-memory.elf", "System.evtx", "parse-dump-header.json", "events.json")

            def write_manifest():
                rows = [f"{hashlib.sha256((out / name).read_bytes()).hexdigest()}  {name}\n" for name in artifact_names]
                (out / "checksums.sha256").write_text("".join(rows), encoding="utf-8")

            write_manifest()
            errors = out / "stage-errors.jsonl"
            errors.write_text("", encoding="utf-8")
            result = run_helper(
                "write-summary", "--out", str(out), "--stage-errors", str(errors),
                "--mode", "rhov-snapshot-recovery", "--vm", "fixture-vm", "--namespace", "fixture-ns", "--run-id", "fixture-run",
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            summary = json.loads((out / "evidence-summary.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["ok"])
            self.assertNotIn("screenshot", summary["missingRequiredArtifactTypes"])
            (out / "events.json").write_text('{"ok":true,"extra":1}\n', encoding="utf-8")
            tampered = run_helper(
                "write-summary", "--out", str(out), "--stage-errors", str(errors),
                "--mode", "rhov-snapshot-recovery", "--vm", "fixture-vm", "--namespace", "fixture-ns",
            )
            self.assertNotEqual(tampered.returncode, 0)
            self.assertIn("manifest-hash-mismatch", tampered.stdout)
            (out / "events.json").write_text('{"ok":true}\n', encoding="utf-8")
            (out / "parse-dump-header.json").write_text('{"ok":false}\n', encoding="utf-8")
            write_manifest()
            failed = run_helper(
                "write-summary", "--out", str(out), "--stage-errors", str(errors),
                "--mode", "rhov-snapshot-recovery", "--vm", "fixture-vm", "--namespace", "fixture-ns",
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("stage-result-reports-failure", failed.stdout)

    def test_summary_requires_named_parser_results_not_arbitrary_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / "MEMORY.DMP").write_bytes(pagedu64_bytes())
            (out / "System.evtx").write_bytes(evtx_bytes())
            (out / "recovery.log").write_text("fixture\n", encoding="utf-8")
            (out / "recovery-metadata.json").write_text('{"ok":true}\n', encoding="utf-8")
            (out / "checksums.sha256").write_text("fixture\n", encoding="utf-8")
            errors = out / "stage-errors.jsonl"
            errors.write_text("", encoding="utf-8")
            result = run_helper(
                "write-summary", "--out", str(out), "--stage-errors", str(errors),
                "--mode", "rhov-snapshot-recovery", "--vm", "fixture", "--namespace", "fixture",
            )
            self.assertNotEqual(result.returncode, 0)
            body = json.loads(result.stdout)
            self.assertIn("json:events.json", body["missingRequiredArtifactTypes"])
            self.assertIn("json:parse-dump-header.json", body["missingRequiredArtifactTypes"])

    def test_disk_target_maps_to_exact_vmi_pvc(self):
        vmi = {
            "spec": {"volumes": [
                {"name": "rootdisk", "persistentVolumeClaim": {"claimName": "root-pvc"}},
                {"name": "tools", "containerDisk": {"image": "example.invalid/tools"}},
                {"name": "data", "dataVolume": {"name": "data-pvc"}},
            ]}
        }
        xml = """<domain><devices>
          <disk><target dev='vda'/><alias name='ua-rootdisk'/></disk>
          <disk><target dev='vdb'/><alias name='ua-tools'/></disk>
          <disk><target dev='vdc'/><alias name='ua-data'/></disk>
        </devices></domain>"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "vmi.json").write_text(json.dumps(vmi), encoding="utf-8")
            (root / "domain.xml").write_text(xml, encoding="utf-8")
            selected = run_helper("map-disk", "--vmi-json", str(root / "vmi.json"), "--domain-xml", str(root / "domain.xml"), "--target", "vda")
            self.assertEqual(selected.returncode, 0, selected.stdout)
            self.assertEqual(json.loads(selected.stdout)["guestPvc"], "root-pvc")
            ambiguous = run_helper("map-disk", "--vmi-json", str(root / "vmi.json"), "--domain-xml", str(root / "domain.xml"))
            self.assertNotEqual(ambiguous.returncode, 0)
            wrong = run_helper("map-disk", "--vmi-json", str(root / "vmi.json"), "--domain-xml", str(root / "domain.xml"), "--target", "vdb")
            self.assertNotEqual(wrong.returncode, 0)


class UnexpectedCall(BaseException):
    '''Raised by the fakes for an unanticipated call; a BaseException so the agent's `except Exception` cannot absorb it.'''


class RawStdout(str):
    '''A FakeOC reply printed verbatim with exit status 0 (e.g. a non-JSON virsh reply).'''


class FakeOC:
    '''Inert stand-in for the guest agent's subprocess.run: answers `oc get` reads and qemu-agent-command calls from fixtures.

    `replies` maps a QMP `execute` name to replies consumed in order (the last one repeats). A dict is the
    `return` payload, a RawStdout is printed as is, another str is a failed virsh call with that stderr text,
    and an exception instance is raised. Any other call raises UnexpectedCall.
    '''

    def __init__(self, pods=(), vmiRows=(), replies=None):
        self.calls = []
        self.pods = list(pods)
        self.vmiRows = list(vmiRows)
        self.replies = {execute: list(queue) for execute, queue in (replies or {}).items()}

    def Run(self, argv, **kwargs):
        '''Record `argv` and answer it like `oc` would, from the fixtures only.'''
        self.calls.append(list(argv))
        ocArgs = argv[2:]  # Drop 'oc' and '--request-timeout=...'.
        if ocArgs[:2] == ['get', 'pod']:
            return subprocess.CompletedProcess(argv, 0, '\n'.join('pod/' + podName for podName in self.pods), '')
        if ocArgs[:2] == ['get', 'vmi']:
            return subprocess.CompletedProcess(argv, 0, '\n'.join(self.vmiRows), '')
        execute = json.loads(argv[-1])['execute'] if ocArgs[0] == 'exec' else ''
        if execute not in self.replies:
            raise UnexpectedCall(f'unexpected oc call: {argv}')
        queue = self.replies[execute]
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, RawStdout):
            return subprocess.CompletedProcess(argv, 0, str(reply), '')
        if isinstance(reply, str):
            return subprocess.CompletedProcess(argv, 1, '', reply)
        return subprocess.CompletedProcess(argv, 0, json.dumps({'return': reply}), '')

    def Lookups(self):
        '''Return the `oc get <kind>` pairs issued for target resolution.'''
        return [call[2:4] for call in self.calls if call[2] == 'get']

    def AgentCalls(self):
        '''Return (namespace, pod, domain, execute) for every qemu-agent-command call.'''
        return [(call[4], call[5], call[-2], json.loads(call[-1])['execute']) for call in self.calls if call[2] == 'exec']

    def Arguments(self, execute):
        '''Return the QMP `arguments` of every call to `execute`.'''
        return [json.loads(call[-1]).get('arguments') for call in self.calls
                if call[2] == 'exec' and json.loads(call[-1])['execute'] == execute]


class FakeClock:
    '''Deterministic replacement for the guest agent's time module: sleep() advances time instantly.'''

    def __init__(self):
        self.now = 1000.0

    def Now(self):
        '''Serve both time() and monotonic().'''
        return self.now

    def Sleep(self, seconds):
        '''Advance the clock without waiting.'''
        self.now += seconds


def B64(text):
    '''Encode `text` the way qemu-guest-agent returns captured output.'''
    return base64.b64encode(text.encode()).decode()


explicitTarget = types.MappingProxyType({'BSOD_DET__NAMESPACE': 'ns-a', 'BSOD_DET__VM__NAME': 'vm-a', 'BSOD_DET__POD__NAME': 'pod-a'})


class GuestAgentExitTests(unittest.TestCase):
    '''guest-agent.py, fully mocked: no `oc`, cluster, guest or crash action is ever reached.'''

    @staticmethod
    def LoadModule():
        '''Load guest-agent.py as a module; loading has no side effects.'''
        spec = importlib.util.spec_from_file_location('guest_agent', HOST / 'guest-agent.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @classmethod
    def setUpClass(cls):
        cls.module = cls.LoadModule()

    def setUp(self):
        # Fail closed: any subprocess call not answered by a FakeOC errors the test instead of running.
        self.UseOC(None)
        self.clock = FakeClock()
        patcher = mock.patch.object(self.module, 'time', types.SimpleNamespace(
            time=self.clock.Now, monotonic=self.clock.Now, sleep=self.clock.Sleep))
        patcher.start()
        self.addCleanup(patcher.stop)

    def UseOC(self, fakeOC):
        '''Route the module's subprocess.run to `fakeOC` (None blocks every call) for this test only.'''
        def Blocked(argv, **kwargs):
            raise UnexpectedCall(f'unmocked subprocess call: {argv}')
        patcher = mock.patch.object(self.module, 'subprocess', types.SimpleNamespace(
            run=fakeOC.Run if fakeOC else Blocked, TimeoutExpired=subprocess.TimeoutExpired))
        patcher.start()
        self.addCleanup(patcher.stop)
        return fakeOC

    def RunMain(self, *cliArgs, environ=None):
        '''Run Main() with an explicit environment and return (status, stdout, stderr).'''
        with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            status = self.module.Main(['guest-agent.py', *cliArgs], {} if environ is None else environ)
        return status, stdout.getvalue(), stderr.getvalue()

    def test_Main_ExecPropagatesNonzeroGuestExit(self):
        with mock.patch.object(self.module.GuestAgent, 'GuestExec', return_value={'exitcode': 7, 'stdout': 'out', 'stderr': 'err'}):
            status, stdout, stderr = self.RunMain('exec', 'fixture.exe')
        self.assertEqual((status, stdout, stderr), (7, 'out\n', 'err\n'))

    def test_Main_ExecCrashPropagatesImmediateGuestExit(self):
        exited = {'exited': True, 'exitcode': 9, 'err-data': B64('failed')}
        with mock.patch.object(self.module.GuestAgent, 'SendCommand', side_effect=[{'pid': 42}, exited]):
            status, stdout, stderr = self.RunMain('exec-crash', 'fixture.exe', environ={'BSOD_TRIGGER_CONFIRM_TIMEOUT': '2'})
        self.assertEqual((status, stdout, stderr), (9, '', 'failed\n'))

    def test_Main_ExecCrashConfirmedLaunchThenDisconnectSucceeds(self):
        with mock.patch.object(self.module.GuestAgent, 'SendCommand', side_effect=[{'pid': 42}, RuntimeError('transport lost')]):
            status, stdout, _ = self.RunMain('exec-crash', 'fixture.exe', environ={'BSOD_TRIGGER_CONFIRM_TIMEOUT': '2'})
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(stdout), {'pid': 42, 'disconnected': True, 'message': 'transport lost'})

    def test_ParsePSfileArgs_CompanionContract(self):
        companions, arguments = self.module.ParsePSfileArgs(['--companion', 'local.json', r'C:\Windows\Temp\local.json', '--', '-VerifyOnly'])
        self.assertEqual(companions, [('local.json', r'C:\Windows\Temp\local.json')])
        self.assertEqual(arguments, ['-VerifyOnly'])
        self.assertEqual(self.module.ParsePSfileArgs(['-VerifyOnly']), ([], ['-VerifyOnly']))
        for malformed in (['--companion', 'local.json'], ['--companion', 'a', 'b', 'stray']):
            with self.assertRaises(ValueError):
                self.module.ParsePSfileArgs(malformed)

    def test_Main_ExecCrashLaunchFailureIsNotReportedAsDisconnect(self):
        fakeOC = self.UseOC(FakeOC(replies={'guest-exec': ['error: fixture launch refused']}))
        with self.assertRaisesRegex(RuntimeError, 'fixture launch refused'), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.module.Main(['guest-agent.py', 'exec-crash', r'C:\fixture\inert.exe'], explicitTarget)
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual([call[3] for call in fakeOC.AgentCalls()], ['guest-exec'])

    def test_Main_ExecCrashWithoutCrashInWindowExits124(self):
        fakeOC = self.UseOC(FakeOC(replies={'guest-exec': [{'pid': 42}], 'guest-exec-status': [{'exited': False}]}))
        status, stdout, stderr = self.RunMain('exec-crash', r'C:\fixture\inert.exe',
                                              environ=dict(explicitTarget, BSOD_TRIGGER_CONFIRM_TIMEOUT='3'))
        self.assertEqual((status, stdout, stderr), (124, '', 'crash command remained observable for 3s\n'))
        self.assertEqual([call[3] for call in fakeOC.AgentCalls()], ['guest-exec'] + ['guest-exec-status'] * 3)

    def test_Main_ExecCrashUnresolvableTargetFailsBeforeLaunch(self):
        fakeOC = self.UseOC(FakeOC(vmiRows=[]))
        status, stdout, stderr = self.RunMain('exec-crash', r'C:\fixture\inert.exe')
        self.assertEqual((status, stdout), (1, ''))
        self.assertIn('guest-agent: no VirtualMachineInstance found', stderr)
        self.assertEqual(fakeOC.AgentCalls(), [])

    def test_Main_ExecCrashInvalidConfirmTimeoutNeverLaunches(self):
        with mock.patch.object(self.module.GuestAgent, 'SendCommand') as sendCommand, self.assertRaises(ValueError):
            self.RunMain('exec-crash', r'C:\fixture\inert.exe', environ={'BSOD_TRIGGER_CONFIRM_TIMEOUT': 'soon'})
        sendCommand.assert_not_called()

    def test_SendCommand_TransportFailuresBecomeRuntimeError(self):
        guestAgent = self.module.GuestAgent(namespace='ns-a', vmName='vm-a', podName='pod-a')
        for reply, expected in ((subprocess.TimeoutExpired('oc', 15), 'oc exec timed out after 15s'),
                                (OSError('fixture: no oc client'), 'oc exec failed: fixture: no oc client'),
                                ('error: fixture virsh failure', r'virsh failed \(timeout=10\): error: fixture virsh failure'),
                                (RawStdout('not json'), 'invalid response from virsh: not json'),
                                (RawStdout('{"error": {}}'), 'invalid response from virsh')):
            with self.subTest(expected=expected):
                self.UseOC(FakeOC(replies={'guest-ping': [reply]}))
                with self.assertRaisesRegex(RuntimeError, expected):
                    guestAgent.SendCommand({'execute': 'guest-ping'}, timeout=10)
        # A status poll that hangs after an acknowledged launch is the crash signal, not an error.
        self.UseOC(FakeOC(replies={'guest-exec': [{'pid': 42}], 'guest-exec-status': [subprocess.TimeoutExpired('oc', 10)]}))
        self.assertEqual(guestAgent.GuestExecCrash(r'C:\fixture\inert.exe', pollTimeout=3),
                         {'pid': 42, 'disconnected': True, 'message': 'oc exec timed out after 10s: '
                          + str(subprocess.TimeoutExpired('oc', 10))})

    def test_Main_UsageErrorsAndUnknownCommandsNeverCallOC(self):
        status, stdout, _ = self.RunMain()
        self.assertEqual(status, 2)
        self.assertEqual(stdout, self.module.__doc__ + '\n')
        for usage in ('ping', 'exec <program>', 'exec-crash <program>', 'put <localPath> <guestPath>', 'psfile <local.ps1>'):
            self.assertIn('guest-agent.py ' + usage, stdout)
        for cliArgs, expectedStdout in ((['get', r'C:\remote', 'local'], 'unknown cmd get\n'),
                                        (['exec-nowait', 'fixture.exe'], 'unknown cmd exec-nowait\n'),
                                        (['bogus'], 'unknown cmd bogus\n'),
                                        (['exec'], ''), (['exec-crash'], ''), (['psfile'], ''),
                                        (['put'], ''), (['put', 'local-only'], ''),
                                        (['psfile', 'script.ps1', '--companion', 'local.json'], '')):
            with self.subTest(cliArgs=cliArgs):
                status, stdout, stderr = self.RunMain(*cliArgs)
                self.assertEqual((status, stdout), (2, expectedStdout))
                self.assertEqual(bool(stderr), not expectedStdout)

    def test_ResolveTarget_ExplicitTargetNeedsNoLookups(self):
        fakeOC = self.UseOC(FakeOC(replies={'guest-ping': [{}]}))
        status, stdout, _ = self.RunMain('ping', environ=dict(explicitTarget, BSOD_DET__DOMAIN__NAME='custom-domain'))
        self.assertEqual((status, stdout), (0, '{}\n'))
        self.assertEqual(fakeOC.Lookups(), [])
        self.assertEqual(fakeOC.AgentCalls(), [('ns-a', 'pod-a', 'custom-domain', 'guest-ping')])

    def test_ResolveTarget_ResolvesOncePerInstance(self):
        fakeOC = self.UseOC(FakeOC(pods=['virt-launcher-vm-a2-xyz', 'virt-launcher-vm-a-abcde'], replies={'guest-ping': [{}]}))
        guestAgent = self.module.GuestAgent(namespace='ns-a', vmName='vm-a')
        guestAgent.SendCommand({'execute': 'guest-ping'})
        guestAgent.SendCommand({'execute': 'guest-ping'})
        self.assertEqual(fakeOC.Lookups(), [['get', 'pod']])
        self.assertEqual(fakeOC.AgentCalls(), [('ns-a', 'virt-launcher-vm-a-abcde', 'ns-a_vm-a', 'guest-ping')] * 2)

    def test_ResolveTarget_InstancesAndInvocationsDoNotShareTargetState(self):
        fakeOC = self.UseOC(FakeOC(pods=['virt-launcher-vm-a-abcde', 'virt-launcher-vm-b-fghij'], replies={'guest-ping': [{}]}))
        agentA = self.module.GuestAgent(namespace='ns-a', vmName='vm-a')
        agentB = self.module.GuestAgent(namespace='ns-b', vmName='vm-b')
        self.assertEqual(agentA.ResolveTarget().podName, 'virt-launcher-vm-a-abcde')
        self.assertEqual(agentB.ResolveTarget().podName, 'virt-launcher-vm-b-fghij')
        self.assertEqual(agentA.ResolveTarget(), ('ns-a', 'vm-a', 'virt-launcher-vm-a-abcde', 'ns-a_vm-a'))
        for namespace, vmName in (('ns-a', 'vm-a'), ('ns-b', 'vm-b')):
            status, stdout, _ = self.RunMain('ping', environ={'BSOD_DET__NAMESPACE': namespace, 'BSOD_DET__VM__NAME': vmName})
            self.assertEqual((status, stdout), (0, '{}\n'))
        self.assertEqual([call[:3] for call in fakeOC.AgentCalls()],
                         [('ns-a', 'virt-launcher-vm-a-abcde', 'ns-a_vm-a'), ('ns-b', 'virt-launcher-vm-b-fghij', 'ns-b_vm-b')])

    def test_ResolveTarget_DerivationRules(self):
        fakeOC = self.UseOC(FakeOC(vmiRows=['ns-v vm-v'], pods=['virt-launcher-vm-v-abcde']))
        self.assertEqual(self.module.GuestAgent(domainName='ns-d_vm-d', podName='pod-d').ResolveTarget(),
                         ('ns-d', 'vm-d', 'pod-d', 'ns-d_vm-d'))
        self.assertEqual(fakeOC.calls, [])
        with self.assertRaisesRegex(self.module.TargetError, 'namespace unknown'):
            self.module.GuestAgent(vmName='vm-v').ResolveTarget()
        self.assertEqual(fakeOC.calls, [])
        self.assertEqual(self.module.GuestAgent().ResolveTarget(), ('ns-v', 'vm-v', 'virt-launcher-vm-v-abcde', 'ns-v_vm-v'))
        self.assertIn('-A', fakeOC.calls[0])
        fakeOC.calls.clear()
        self.assertEqual(self.module.GuestAgent(namespace='ns-v').ResolveTarget().vmName, 'vm-v')
        self.assertEqual(fakeOC.calls[0][2:6], ['get', 'vmi', '-n', 'ns-v'])
        fakeOC.vmiRows = ['ns-v vm-v', 'ns-w vm-w']
        with self.assertRaisesRegex(self.module.TargetError, 'multiple VMs found'):
            self.module.GuestAgent().ResolveTarget()
        with self.assertRaisesRegex(self.module.TargetError, "no running virt-launcher pod for VM 'vm-z'"):
            self.module.GuestAgent(namespace='ns-v', vmName='vm-z').ResolveTarget()

    def test_GuestExec_StatusErrorsRetryUntilTheLastTenSeconds(self):
        exited = {'exited': True, 'exitcode': 0, 'out-data': B64('ok')}
        with mock.patch.object(self.module.GuestAgent, 'SendCommand', side_effect=[{'pid': 5}, RuntimeError('blip'), {'exited': False}, exited]):
            result = self.module.GuestAgent().GuestExec('fixture.exe', pollTimeout=600)
        self.assertEqual(result, {'pid': 5, 'exitcode': 0, 'stdout': 'ok', 'stderr': ''})
        with mock.patch.object(self.module.GuestAgent, 'SendCommand', side_effect=[{'pid': 6}, RuntimeError('blip')]), \
                self.assertRaisesRegex(RuntimeError, 'guest-exec timed out waiting for pid 6: blip'):
            self.module.GuestAgent().GuestExec('fixture.exe', pollTimeout=10)
        with mock.patch.object(self.module.GuestAgent, 'SendCommand', side_effect=[{'pid': 7}] + [{'exited': False}] * 3):
            self.assertEqual(self.module.GuestAgent().GuestExec('fixture.exe', pollTimeout=9),
                             {'pid': 7, 'timeout': True, 'message': 'waited 9s without exit'})

    def test_PrintExecResult_TimeoutAndMissingExitCode(self):
        for result, expected in (({'pid': 1, 'timeout': True, 'message': 'fixture window'}, (124, 'fixture window\n')),
                                 ({'pid': 1, 'stdout': 'partial'}, (125, 'guest command did not report an exit code\n'))):
            with self.subTest(result=result), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual((self.module.PrintExecResult(result), stderr.getvalue()), expected)

    def test_GuestPut_ChunksUploadAndAlwaysAttemptsClose(self):
        with tempfile.TemporaryDirectory() as temporary:
            localPath = Path(temporary) / 'payload.bin'
            payload = bytes(range(256)) * 257  # 65792 bytes: one full 64 KiB chunk plus a remainder.
            localPath.write_bytes(payload)
            fakeOC = self.UseOC(FakeOC(replies={'guest-file-open': [1000], 'guest-file-write': [{'count': 1}], 'guest-file-close': [{}]}))
            guestAgent = self.module.GuestAgent(namespace='ns-a', vmName='vm-a', podName='pod-a')
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(guestAgent.GuestPut(str(localPath), r'C:\Temp\payload.bin'), len(payload))
            self.assertEqual([call[3] for call in fakeOC.AgentCalls()],
                             ['guest-file-open', 'guest-file-write', 'guest-file-write', 'guest-file-close'])
            self.assertEqual(fakeOC.Arguments('guest-file-open'), [{'path': r'C:\Temp\payload.bin', 'mode': 'wb'}])
            writes = fakeOC.Arguments('guest-file-write')
            self.assertEqual(b''.join(base64.b64decode(write['buf-b64']) for write in writes), payload)
            self.assertEqual({write['handle'] for write in writes} | {close['handle'] for close in fakeOC.Arguments('guest-file-close')}, {1000})
            fakeOC.calls.clear()
            localPath.write_bytes(b'')
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(guestAgent.GuestPut(str(localPath), r'C:\Temp\payload.bin'), 0)
            self.assertEqual([call[3] for call in fakeOC.AgentCalls()], ['guest-file-open', 'guest-file-close'])
            fakeOC.calls.clear()
            localPath.write_bytes(payload)
            fakeOC.replies['guest-file-write'] = ['error: fixture write failed']
            with self.assertRaisesRegex(RuntimeError, 'fixture write failed'):
                guestAgent.GuestPut(str(localPath), r'C:\Temp\payload.bin')
            self.assertEqual([call[3] for call in fakeOC.AgentCalls()], ['guest-file-open', 'guest-file-write', 'guest-file-close'])

    def test_Main_PSfileUploadsToWindowsTempThenRunsScript(self):
        callOrder = []
        with mock.patch.object(self.module.GuestAgent, 'GuestPut', side_effect=lambda local, guest: callOrder.append(guest) or 3) as guestPut, \
                mock.patch.object(self.module.GuestAgent, 'GuestExec',
                                  side_effect=lambda *args, **kwargs: callOrder.append('exec') or {'exitcode': 0}) as guestExec:
            status, _, stderr = self.RunMain('psfile', 'scripts/configure-dumps.ps1',
                                             '--companion', 'crash-control.json', r'C:\Windows\Temp\crash-control.json', '--', '-VerifyOnly')
        self.assertEqual(status, 0)
        self.assertEqual(callOrder, [r'C:\Windows\Temp\configure-dumps.ps1', r'C:\Windows\Temp\crash-control.json', 'exec'])
        self.assertEqual(guestPut.call_args_list, [mock.call('scripts/configure-dumps.ps1', r'C:\Windows\Temp\configure-dumps.ps1'),
                                                   mock.call('crash-control.json', r'C:\Windows\Temp\crash-control.json')])
        guestExec.assert_called_once_with('powershell.exe', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                                                             r'C:\Windows\Temp\configure-dumps.ps1', '-VerifyOnly'], pollTimeout=600)
        self.assertIn(r'uploaded 3 bytes -> C:\Windows\Temp\configure-dumps.ps1', stderr)

    def test_GuestAgentScript_HoldsNoMutableStateAndHintsEvaluate(self):
        module = self.LoadModule()  # Unpatched copy: setUp() swaps this test's `subprocess` and `time`.
        for name, value in vars(module).items():
            if name.startswith('__') or value is __future__.annotations:
                continue
            with self.subTest(name=name):
                self.assertTrue(inspect.ismodule(value) or inspect.isclass(value) or inspect.isfunction(value))
        # Annotations stay evaluable at runtime on the oldest supported Python (3.9): no PEP 604 `X | None`.
        callables = [value for value in vars(module).values() if inspect.isfunction(value)]
        callables += [value for value in vars(module.GuestAgent).values() if inspect.isfunction(value)]
        callables += [module.GuestAgent.FromEnvironment, module.GuestTarget]
        for annotated in callables:
            with self.subTest(callable=annotated.__qualname__):
                typing.get_type_hints(annotated, vars(module))


if __name__ == "__main__":
    unittest.main()
