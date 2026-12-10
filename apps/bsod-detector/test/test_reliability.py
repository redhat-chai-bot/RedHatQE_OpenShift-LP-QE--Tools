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


def LoadReliability():
    '''Import reliability.py as a fresh module object (its CLI runs only under __main__).'''
    spec = importlib.util.spec_from_file_location('reliability', RELIABILITY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


# Member paths of the offline extraction archive, as extract--guest-os--crash-info.sh lays them out.
EXTRACTION_MEMORY = 'MEMORY.DMP'
EXTRACTION_SYSTEM_EVTX = 'Windows/System32/winevt/Logs/System.evtx'
EXTRACTION_APPLICATION_EVTX = 'Windows/System32/winevt/Logs/Application.evtx'
EXTRACTION_ARCHIVE_NAME = 'guest-fs--crash-info--sda3.tgz'
EXTRACTOR = HOST / 'extract--guest-os--crash-info.sh'


def ExtractionFiles():
    '''The extraction archive's files: an inert PAGEDU64 header as the page file copy, and both EVTX logs.'''
    return {EXTRACTION_MEMORY: Pagedu64Bytes(), EXTRACTION_SYSTEM_EVTX: EvtxBytes(), EXTRACTION_APPLICATION_EVTX: EvtxBytes()}


def ExtractionArchiveBytes(files=None, prefix='./', links=()):
    '''
    A gzip tar laid out like the archive the extractor writes with `tar zc -C <dir> ./`: the `prefix` root and each
    parent directory as directory members ahead of the files under them. `files` maps member paths (under `prefix`)
    to content, by default ExtractionFiles(); each name in `links` is added as a symlink. Built in memory.
    '''
    import tarfile
    from pathlib import PurePosixPath

    files = ExtractionFiles() if files is None else files
    buffer = io.BytesIO()
    directories = set()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        def AddDirectory(name):
            if name not in directories:
                directories.add(name)
                info = tarfile.TarInfo(name)
                (info.type, info.mode) = (tarfile.DIRTYPE, 0o755)
                archive.addfile(info)

        if prefix:
            AddDirectory(prefix)
        for (name, data) in files.items():
            for parent in reversed(PurePosixPath(name).parents[:-1]):
                AddDirectory(f'{prefix}{parent}/')
            info = tarfile.TarInfo(prefix + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for name in links:
            info = tarfile.TarInfo(prefix + name)
            (info.type, info.linkname) = (tarfile.SYMTYPE, 'target')
            archive.addfile(info)
    return buffer.getvalue()


def ExtractionArchiveWith(name, data):
    '''A complete extraction archive with one member replaced or, with None, left out.'''
    files = ExtractionFiles()
    if data is None:
        del files[name]
    else:
        files[name] = data
    return ExtractionArchiveBytes(files)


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

    def test_summary_verifies_a_present_manifest_without_interpreting_stage_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / 'MEMORY.DMP').write_bytes(Pagedu64Bytes())
            (out / 'vm-memory.elf').write_bytes(ElfBytes())
            (out / 'System.evtx').write_bytes(EvtxBytes())
            (out / 'recovery.log').write_text('fixture\n', encoding='utf-8')
            (out / 'recovery-metadata.json').write_text('{"runId":"fixture-run"}\n', encoding='utf-8')
            artifactNames = ['MEMORY.DMP', 'vm-memory.elf', 'System.evtx', 'recovery-metadata.json']

            def WriteManifest():
                rows = [f'{hashlib.sha256((out / name).read_bytes()).hexdigest()}  {name}\n' for name in artifactNames]
                (out / 'checksums.sha256').write_text(''.join(rows), encoding='utf-8')

            def Summarize():
                return RunHelper(
                    'write-summary', '--out', str(out), '--stage-errors', str(errors),
                    '--mode', 'rhov-snapshot-recovery', '--vm', 'fixture-vm', '--namespace', 'fixture-ns',
                    '--run-id', 'fixture-run',
                )

            WriteManifest()
            errors = out / 'stage-errors.jsonl'
            errors.write_text('', encoding='utf-8')
            result = Summarize()
            self.assertEqual(result.returncode, 0, result.stdout)
            summary = json.loads((out / 'evidence-summary.json').read_text(encoding='utf-8'))
            self.assertTrue(summary['ok'])
            self.assertNotIn('screenshot', summary['missingRequiredArtifactTypes'])
            # A present manifest is still verified.
            (out / 'recovery-metadata.json').write_text('{"runId":"fixture-run","extra":1}\n', encoding='utf-8')
            tampered = Summarize()
            self.assertNotEqual(tampered.returncode, 0)
            self.assertIn('manifest-hash-mismatch', tampered.stdout)
            # A stale events.json reporting failure is an ordinary JSON artifact, not a failed stage.
            (out / 'events.json').write_text('{"ok":false}\n', encoding='utf-8')
            artifactNames.append('events.json')
            WriteManifest()
            stale = Summarize()
            self.assertEqual(stale.returncode, 0, stale.stdout)
            self.assertNotIn('stage-result-reports-failure', stale.stdout)

    def test_snapshot_recovery_summary_requires_only_memory_and_json(self):
        # No loose EVTX file, checksum manifest or stage result is needed.
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / 'vm-memory.elf').write_bytes(ElfBytes())
            (out / 'recovery-metadata.json').write_text('{"runId":"fixture-run"}\n', encoding='utf-8')
            errors = out / 'stage-errors.jsonl'
            errors.write_text('', encoding='utf-8')
            result = RunHelper(
                'write-summary', '--out', str(out), '--stage-errors', str(errors),
                '--mode', 'rhov-snapshot-recovery', '--vm', 'fixture-vm', '--namespace', 'fixture-ns',
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            body = json.loads(result.stdout)
            self.assertTrue(body['ok'])
            self.assertEqual(body['missingRequiredArtifactTypes'], [])

    def test_summary_requires_no_stage_result_file(self):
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
            # The malformed manifest still fails the summary, but no stage result (events.json or
            # parse-dump-header.json) is listed as missing.
            self.assertNotEqual(result.returncode, 0)
            body = json.loads(result.stdout)
            self.assertEqual([], [item for item in body['missingRequiredArtifactTypes'] if item.startswith('json:')])
            self.assertEqual([{'stage': 'checksum', 'error': 'malformed manifest entry at line 1'}],
                             body['stageErrors'])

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


class ExtractionArchiveTests(unittest.TestCase):
    '''The read-only check of the offline extraction archive and the evidence summary that requires it.'''

    def ValidateArchive(self, data):
        '''Runs `validate-artifact --type archive` on DATA; returns the result and whether the directory was unchanged.'''
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / EXTRACTION_ARCHIVE_NAME
            path.write_bytes(data)
            before = sorted(str(item) for item in Path(temporary).rglob('*'))
            result = RunHelper('validate-artifact', '--type', 'archive', '--path', str(path))
            return result, sorted(str(item) for item in Path(temporary).rglob('*')) == before

    def test_complete_archive_passes_without_anything_being_extracted(self):
        for prefix in ('./', ''):
            with self.subTest(prefix=prefix):
                (result, isUnchanged) = self.ValidateArchive(ExtractionArchiveBytes(prefix=prefix))
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(json.loads(result.stdout)['format'], 'archive')
                self.assertTrue(isUnchanged)

    def test_incomplete_corrupt_or_unsafe_archive_fails_with_its_reason(self):
        complete = ExtractionArchiveBytes()
        cases = {
            'missing-page-file-copy': (ExtractionArchiveWith(EXTRACTION_MEMORY, None), 'archive[incomplete]'),
            'missing-system-evtx': (ExtractionArchiveWith(EXTRACTION_SYSTEM_EVTX, None), 'archive[incomplete]'),
            'missing-application-evtx': (ExtractionArchiveWith(EXTRACTION_APPLICATION_EVTX, None), 'archive[incomplete]'),
            'empty-page-file-copy': (ExtractionArchiveWith(EXTRACTION_MEMORY, b''), 'archive[incomplete]'),
            'evtx-without-signature': (ExtractionArchiveWith(EXTRACTION_SYSTEM_EVTX, b'not an event log'),
                                       'archive[bad-member-signature]'),
            'empty-archive': (ExtractionArchiveBytes({}), 'archive[incomplete]'),
            'parent-path': (ExtractionArchiveBytes({'../escape.txt': b'x'}, prefix=''), 'archive[unsafe-path]'),
            'absolute-path': (ExtractionArchiveBytes({'/abs.txt': b'x'}, prefix=''), 'archive[unsafe-path]'),
            'symlink': (ExtractionArchiveBytes(links=('Windows/link',)), 'archive[unsupported-member]'),
            'not-gzip': (b'not a gzip stream', 'archive[corrupt]'),
            'truncated': (complete[:-40], 'archive[corrupt]'),
            # Every member is intact; only the gzip trailer (CRC and length) is cut, which a tar scan alone would miss.
            'truncated-gzip-trailer': (complete[:-4], 'archive[corrupt]'),
        }
        for (name, (data, expected)) in cases.items():
            with self.subTest(case=name):
                (result, isUnchanged) = self.ValidateArchive(data)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(json.loads(result.stdout)['format'], expected)
                self.assertTrue(isUnchanged)

    def test_archive_with_more_members_than_the_bound_fails_and_is_left_unchanged(self):
        bound = LoadReliability().EXTRACTION_ARCHIVE_MAX_MEMBERS
        files = {**ExtractionFiles(), **{f'filler/{index:05d}': b'' for index in range(bound)}}
        (result, isUnchanged) = self.ValidateArchive(ExtractionArchiveBytes(files))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout)['format'], 'archive[too-many-members]')
        self.assertTrue(isUnchanged)

    def test_archive_members_match_the_extractor_file_map(self):
        # The extractor's fileArr maps each guest path to its path in the archive (an empty value keeps the guest
        # path); the script is only read as text.
        import re

        module = LoadReliability()
        block = re.search(r'^typeset -A fileArr=\(\n(.*?)^\)$', EXTRACTOR.read_text(encoding='utf-8'), re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(block, f'no fileArr in {EXTRACTOR.name}')
        lines = block.group(1).splitlines()
        entries = [re.fullmatch(r"\s*\[(/[^]]+)\]='([^']*)'", line) for line in lines]
        self.assertTrue(lines and all(entries), lines)
        members = {(entry.group(2) or entry.group(1)).strip('/') for entry in entries}
        self.assertEqual(members, set(module.EXTRACTION_ARCHIVE_MEMBERS))
        self.assertEqual(module.Classify(Path(EXTRACTION_ARCHIVE_NAME)), 'archive')
        self.assertIsNone(module.Classify(Path('other-archive.tgz')))

    def SummarizeNaturalRun(self, archive, mode='natural-rhov'):
        '''Writes a passive-watch run directory (no loose EVTX, no manifest) with ARCHIVE (None: no archive) and
        returns the write-summary result.'''
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / 'bsod-screenshot.png').write_bytes(PngBytes())
            (out / 'vm-memory.elf.tar.gz').write_bytes(KubevirtMemoryTargz())
            (out / 'watcher.log').write_text('fixture\n', encoding='utf-8')
            (out / 'recovery-metadata.json').write_text('{"runId":"fixture-run"}\n', encoding='utf-8')
            if archive is not None:
                (out / EXTRACTION_ARCHIVE_NAME).write_bytes(archive)
            errors = out / 'stage-errors.jsonl'
            errors.write_text('', encoding='utf-8')
            return RunHelper(
                'write-summary', '--out', str(out), '--stage-errors', str(errors), '--mode', mode,
                '--vm', 'fixture-vm', '--namespace', 'fixture-ns', '--run-id', 'fixture-run',
            )

    def test_natural_summary_requires_one_valid_extraction_archive_but_no_loose_evtx_or_manifest(self):
        passed = self.SummarizeNaturalRun(ExtractionArchiveBytes())
        self.assertEqual(passed.returncode, 0, passed.stdout)
        body = json.loads(passed.stdout)
        self.assertTrue(body['ok'])
        self.assertEqual(body['missingRequiredArtifactTypes'], [])
        self.assertIn(('archive', 'archive', True), [(item['type'], item['format'], item['valid']) for item in body['artifacts']])

        missing = self.SummarizeNaturalRun(None)
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(json.loads(missing.stdout)['missingRequiredArtifactTypes'], ['archive'])

        partial = self.SummarizeNaturalRun(ExtractionArchiveWith(EXTRACTION_SYSTEM_EVTX, None))
        self.assertNotEqual(partial.returncode, 0)
        body = json.loads(partial.stdout)
        self.assertEqual([(item['type'], item['format']) for item in body['invalidArtifacts']], [('archive', 'archive[incomplete]')])
        self.assertEqual(body['missingRequiredArtifactTypes'], ['archive'])

    def test_intentional_summary_keeps_its_requirements_without_the_archive(self):
        # watch-crash.sh --intentional on this branch still writes this mode; it does not require the archive.
        result = self.SummarizeNaturalRun(None, mode='intentional-rhov')
        self.assertEqual(result.returncode, 0, result.stdout)
        body = json.loads(result.stdout)
        self.assertTrue(body['ok'])
        self.assertEqual(body['missingRequiredArtifactTypes'], [])

    def test_unknown_summary_mode_fails_the_summary(self):
        result = self.SummarizeNaturalRun(ExtractionArchiveBytes(), mode='fixture-unknown-mode')
        self.assertNotEqual(result.returncode, 0)
        body = json.loads(result.stdout)
        self.assertFalse(body['ok'])
        self.assertEqual(body['stageErrors'], [{'stage': 'summary', 'error': 'unknown summary mode: fixture-unknown-mode'}])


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


if __name__ == '__main__':
    unittest.main()
