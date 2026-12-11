'''Artifact classification, structural validation and metadata in reliability.py, on synthetic files only.'''
import hashlib
import io
import re
import tarfile

import pytest

from bsod_fixture.libs import GUARD_FIXTURES
from bsod_fixture.libs.artifacts import (
    EXTRACTION_APPLICATION_EVTX,
    EXTRACTION_MEMORY,
    EXTRACTION_SYSTEM_EVTX,
    PAGEDU64_HEADER_SIZE,
    REPRESENTATIVE_RUN_FILES,
    ElfCoreBytes,
    EvtxBytes,
    ExtractionArchiveBytes,
    ExtractionFiles,
    MemoryTargzBytes,
    Pagedu64Bytes,
    PngBytes,
)
from bsod_fixture.libs.components import APP_DIR, HOST_DIR

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

MINIDUMP_SIGNATURE = b'MDMP\x93\xa7\x00\x00'
EXTRACTOR_SCRIPT = HOST_DIR / 'extract--guest-os--crash-info.sh'


@pytest.mark.parametrize(('name', 'kind'), [
    ('bsod-screenshot.png', 'screenshot'),
    ('vm-memory.elf.tar.gz', 'memory'),
    ('vm-memory.elf', 'memory'),
    ('MEMORY.DMP', 'dump'),
    ('System.evtx', 'evtx'),
    ('recovery-metadata.json', 'json'),
    ('watcher.log', 'log'),
    ('domain-bsod.xml', 'log'),
    ('checksums.sha256', 'checksums'),
    ('guest-fs--crash-info--sda3.tgz', 'archive'),
    ('other-archive.tgz', None),
    ('notes.txt', None),
    ('screenshot.jpg', None),
    ('memory.bin', None),
])
def test_Classify_MapsEvidenceFileNamesToKinds(fxtReliability, tmp_path, name, kind):
    assert fxtReliability.Classify(tmp_path / name) == kind


@pytest.mark.parametrize(('name', 'kind', 'data', 'expected'), [
    pytest.param('bsod-screenshot.png', 'screenshot', PngBytes(), (True, 'png'), id='png'),
    pytest.param('MEMORY.DMP', 'dump', Pagedu64Bytes(), (True, 'dump'), id='pagedu64-dump'),
    pytest.param('vm-memory.elf', 'memory', ElfCoreBytes(), (True, 'elf'), id='elf-core'),
    pytest.param('vm-memory.elf', 'memory', ElfCoreBytes(trailing=bytes(16)), (True, 'elf'), id='elf-zero-padded'),
    pytest.param('vm-memory.elf.tar.gz', 'memory', MemoryTargzBytes(), (True, 'tar.gz[elf]'), id='memory-targz'),
    pytest.param('System.evtx', 'evtx', EvtxBytes(), (True, 'evtx'), id='evtx'),
    pytest.param('recovery-metadata.json', 'json', '{"runId": "fixture-run-001"}', (True, 'json'), id='json'),
    pytest.param('watcher.log', 'log', 'line one\nline two\n', (True, 'text'), id='log'),
])
def test_ArtifactType_AcceptsWellFormedSyntheticArtifacts(fxtReliability, fxtArtifacts, name, kind, data, expected):
    assert fxtReliability.ArtifactType(fxtArtifacts.Write(name, data), kind) == expected


@pytest.mark.parametrize(('name', 'kind', 'data', 'expected'), [
    pytest.param('bsod-screenshot.png', 'screenshot', PngBytes(isCrcCorrupt=True), (False, 'png'), id='png-bad-crc'),
    pytest.param('bsod-screenshot.png', 'screenshot', PngBytes(width=0), (False, 'png'), id='png-zero-width'),
    pytest.param('bsod-screenshot.png', 'screenshot', b'P6\n1 1\n255\n\x00\x00\x00', (False, 'unknown'), id='not-png'),
    pytest.param('MEMORY.DMP', 'dump', Pagedu64Bytes(size=16), (False, 'dump[truncated]'), id='truncated-dump'),
    pytest.param('MEMORY.DMP', 'dump', Pagedu64Bytes(signature=MINIDUMP_SIGNATURE),
                 (False, 'dump[invalid-signature]'), id='minidump-signature'),
    pytest.param('vm-memory.elf', 'memory', ElfCoreBytes(elfType=2), (False, 'elf'), id='elf-not-core'),
    pytest.param('vm-memory.elf', 'memory', ElfCoreBytes(trailing=b'\x01'), (False, 'elf'), id='elf-trailing-data'),
    pytest.param('vm-memory.elf', 'memory', ElfCoreBytes(programCount=10), (False, 'elf'), id='elf-table-beyond-file'),
    pytest.param('vm-memory.elf.tar.gz', 'memory', MemoryTargzBytes(payload=b'\x7fELF'), (False, 'tar.gz[elf-too-small]'),
                 id='targz-elf-too-small'),
    pytest.param('vm-memory.elf.tar.gz', 'memory', MemoryTargzBytes(payload=ElfCoreBytes(programCount=10)),
                 (False, 'tar.gz[elf-phdr-outside-member]'), id='targz-phdr-outside-member'),
    pytest.param('vm-memory.elf.tar.gz', 'memory', MemoryTargzBytes(members=('a.memory.dump', 'b.memory.dump')),
                 (False, 'tar.gz[expected-1-dump-member,got-2]'), id='targz-two-dumps'),
    pytest.param('vm-memory.elf.tar.gz', 'memory', MemoryTargzBytes(payload=bytes(64)), (False, 'tar.gz[not-elf]'),
                 id='targz-not-elf'),
    pytest.param('vm-memory.elf.tar.gz', 'memory', b'\x1f\x8b' + bytes(30), (False, 'tar.gz-corrupt'),
                 id='targz-corrupt'),
    pytest.param('System.evtx', 'evtx', EvtxBytes(size=1024), (False, 'evtx'), id='evtx-short'),
    pytest.param('recovery-metadata.json', 'json', '{not json', (False, 'invalid-json'), id='json-invalid'),
    pytest.param('watcher.log', 'log', b'binary\x00log', (False, 'text'), id='log-with-nul'),
])
def test_ArtifactType_RejectsMalformedSyntheticArtifacts(fxtReliability, fxtArtifacts, name, kind, data, expected):
    assert fxtReliability.ArtifactType(fxtArtifacts.Write(name, data), kind) == expected


# A complete extraction archive with one member replaced (or, with None, left out).
def ArchiveWith(name: str, data: bytes | None) -> bytes:
    files = ExtractionFiles()
    if data is None:
        del files[name]
    else:
        files[name] = data
    return ExtractionArchiveBytes(files)


ARCHIVE_NAME = 'guest-fs--crash-info--sda3.tgz'


@pytest.mark.parametrize(('data', 'expected'), [
    pytest.param(ExtractionArchiveBytes(), (True, 'archive'), id='complete'),
    pytest.param(ExtractionArchiveBytes(prefix=''), (True, 'archive'), id='complete-without-dot-prefix'),
    *(pytest.param(ArchiveWith(name, None), (False, 'archive[incomplete]'), id=f'missing-{name.rsplit("/", 1)[-1]}')
      for name in (EXTRACTION_MEMORY, EXTRACTION_SYSTEM_EVTX, EXTRACTION_APPLICATION_EVTX)),
    pytest.param(ArchiveWith(EXTRACTION_MEMORY, b''), (False, 'archive[incomplete]'), id='empty-page-file-copy'),
    pytest.param(ArchiveWith(EXTRACTION_SYSTEM_EVTX, b''), (False, 'archive[incomplete]'), id='empty-evtx'),
    pytest.param(ArchiveWith(EXTRACTION_SYSTEM_EVTX, b'not an event log'), (False, 'archive[bad-member-signature]'),
                 id='evtx-without-signature'),
    pytest.param(ExtractionArchiveBytes({'../escape.txt': b'x'}, prefix=''), (False, 'archive[unsafe-path]'),
                 id='parent-path'),
    pytest.param(ExtractionArchiveBytes({'/abs.txt': b'x'}, prefix=''), (False, 'archive[unsafe-path]'),
                 id='absolute-path'),
    pytest.param(ExtractionArchiveBytes(links=('Windows/link',)), (False, 'archive[unsupported-member]'), id='symlink'),
    pytest.param(b'not a gzip stream', (False, 'archive[corrupt]'), id='not-gzip'),
    pytest.param(ExtractionArchiveBytes()[:-40], (False, 'archive[corrupt]'), id='truncated'),
    # Every member is intact; only the gzip trailer (CRC and length) is cut, which a tar scan alone would not notice.
    pytest.param(ExtractionArchiveBytes()[:-4], (False, 'archive[corrupt]'), id='truncated-gzip-trailer'),
    pytest.param(ExtractionArchiveBytes({}), (False, 'archive[incomplete]'), id='empty-archive'),
])
def test_ArtifactType_ChecksTheExtractionArchiveWithoutExtracting(fxtReliability, fxtArtifacts, tmp_path, data,
                                                                 expected):
    path = fxtArtifacts.Write(ARCHIVE_NAME, data)
    before = sorted(item.name for item in tmp_path.rglob('*'))
    assert fxtReliability.ArtifactType(path, 'archive') == expected
    # Read-only: the check writes nothing next to the archive or anywhere under the test's directory.
    assert sorted(item.name for item in tmp_path.rglob('*')) == before


def test_ExtractionArchiveMembers_MatchTheExtractorFileMap(fxtReliability):
    '''
    The archive check requires exactly the files the extractor copies, so the two cannot drift apart. The extractor's
    fileArr maps each guest path to its path in the archive (an empty value keeps the guest path); the script is only
    read as text.
    '''
    script = EXTRACTOR_SCRIPT.read_text(encoding='utf-8')
    block = re.search(r'^typeset -A fileArr=\(\n(.*?)^\)$', script, re.MULTILINE | re.DOTALL)
    assert block, f'no fileArr in {EXTRACTOR_SCRIPT.name}'
    lines = block.group(1).splitlines()
    entries = [re.fullmatch(r"\s*\[(/[^]]+)\]='([^']*)'", line) for line in lines]
    assert lines and all(entries), f'unexpected fileArr entries: {lines}'
    members = {(entry.group(2) or entry.group(1)).strip('/') for entry in entries}
    assert members == set(fxtReliability.EXTRACTION_ARCHIVE_MEMBERS)
    assert members == {EXTRACTION_MEMORY, EXTRACTION_SYSTEM_EVTX, EXTRACTION_APPLICATION_EVTX}


@pytest.mark.parametrize(('kind', 'name', 'data', 'exitCode', 'expected'), [
    pytest.param('dump', 'MEMORY.DMP', Pagedu64Bytes(), 0, {'ok': True, 'format': 'dump'}, id='valid-dump'),
    pytest.param('screenshot', 'bsod-screenshot.png', PngBytes(), 0, {'ok': True, 'format': 'png'}, id='valid-png'),
    pytest.param('dump', 'MEMORY.DMP', b'', 1, {'ok': False, 'error': 'missing-or-empty'}, id='empty-file'),
    pytest.param('dump', 'MEMORY.DMP', Pagedu64Bytes(size=64), 1,
                 {'ok': False, 'error': 'invalid-signature', 'format': 'dump[truncated]'}, id='truncated-dump'),
    pytest.param('archive', ARCHIVE_NAME, ExtractionArchiveBytes(), 0, {'ok': True, 'format': 'archive'},
                 id='complete-archive'),
    pytest.param('archive', ARCHIVE_NAME, ArchiveWith(EXTRACTION_APPLICATION_EVTX, None), 1,
                 {'ok': False, 'error': 'invalid-signature', 'format': 'archive[incomplete]'}, id='partial-archive'),
])
def test_ValidateArtifact_EmitsMetadataOrAStructuredError(fxtRunReliability, fxtArtifacts, kind, name, data, exitCode,
                                                          expected):
    path = fxtArtifacts.Write(name, data)
    (status, output) = fxtRunReliability(['validate-artifact', '--type', kind, '--path', str(path)])
    assert status == exitCode
    assert output['path'] == str(path)
    assert {key: output[key] for key in expected} == expected
    if output['ok']:
        assert (output['size'], output['sha256']) == (len(data), hashlib.sha256(data).hexdigest())


# The requested inventory of the representative run directory, a fixture contract (not a claim that every real run
#   writes all 13 entries or nothing else): each top-level name with the artifact kind reliability.py classifies it as
#   and the format its structural check reports. None: not an evidence artifact (the summary's own stage-error input
#   and the readiness marker).
RUN_INVENTORY = {
    'bsod-screenshot.png': ('screenshot', 'png'),
    'domain-bsod.xml': ('log', 'text'),
    'evidence-summary.json': ('json', 'json'),
    'guest-fs--crash-info--sda3.tgz': ('archive', 'archive'),
    'host-signals.json': ('json', 'json'),
    'launcher-compute.log': ('log', 'text'),
    'pre-bsod-domain.xml': ('log', 'text'),
    'recovery-metadata.json': ('json', 'json'),
    'stage-errors.jsonl': (None, None),
    'vmi-spec.json': ('json', 'json'),
    'vm-memory.elf.tar.gz': ('memory', 'tar.gz[elf]'),
    'watcher.log': ('log', 'text'),
    'watcher-ready': (None, None),
}
# The extraction archive's members as `tar zc -C <dir> ./` lists them (tarfile reads directories without the slash).
EXTRACTION_ARCHIVE_LAYOUT = {
    '.', './MEMORY.DMP', './Windows', './Windows/System32', './Windows/System32/winevt',
    './Windows/System32/winevt/Logs', './Windows/System32/winevt/Logs/System.evtx',
    './Windows/System32/winevt/Logs/Application.evtx',
}
SCRIPT_DIR = APP_DIR / 'src' / 'scripts'
# Where each inventory entry is written: (script, a line or fragment of it), read as text only. Every `outDir` is the
#   run directory <evidence mount>/<run ID>: the runner creates it, preflight records it as outputDir, and the watcher
#   and the extractor write there.
PRODUCER_LINES = {
    'bsod-screenshot.png': ('host/bsod-watcher.sh', 'target="${outDir}/bsod-screenshot.${format}"'),
    'domain-bsod.xml': ('host/bsod-watcher.sh', 'typeset target="${outDir}/domain-bsod.xml"'),
    'evidence-summary.json': ('host/bsod-watcher.sh', '--run-id "${runId}" --filename evidence-summary.json'),
    'guest-fs--crash-info--sda3.tgz': ('host/extract--guest-os--crash-info.sh',
                                       '1> "${outDir}/guest-fs--crash-info--${ntfsPart##*/}.tgz"'),
    'host-signals.json': ('host/bsod-watcher.sh', '> "${outDir}/host-signals.json"'),
    'launcher-compute.log': ('host/bsod-watcher.sh', 'typeset launcherLog="${outDir}/launcher-compute.log"'),
    'pre-bsod-domain.xml': ('bsod-pipeline/bsod-runner.sh', '1> "${outDir}/pre-bsod-domain.xml"'),
    'recovery-metadata.json': ('bsod-pipeline/bsod-runner.sh', 'metadataFile="${outDir}/recovery-metadata.json"'),
    'stage-errors.jsonl': ('host/bsod-watcher.sh', 'stageErrors="${outDir}/stage-errors.jsonl"; : > "${stageErrors}"'),
    'vmi-spec.json': ('bsod-pipeline/bsod-runner.sh', '1> "${outDir}/vmi-spec.json"'),
    'vm-memory.elf.tar.gz': ('host/bsod-watcher.sh', 'typeset target="${outDir}/vm-memory.elf.tar.gz"'),
    'watcher.log': ('host/bsod-watcher.sh', 'pipelineLog="${outDir}/watcher.log"; : > "${pipelineLog}"'),
    'watcher-ready': ('bsod-pipeline/bsod-runner.sh', 'readyFile="${outDir}/watcher-ready"'),
}


def WriteRunSummary(runReliability, runDir) -> tuple[int, dict]:
    '''Run the watcher's summary writer (write-summary, natural-rhov) on `runDir` in-process, as the watcher would.'''
    return runReliability([
        'write-summary', '--out', str(runDir), '--stage-errors', str(runDir / 'stage-errors.jsonl'),
        '--mode', 'natural-rhov', '--vm', 'fixture-vm', '--namespace', 'fixture-ns', '--run-id', runDir.name,
        '--filename', 'evidence-summary.json',
    ])


def ArchiveMembers(path) -> dict[str, tarfile.TarInfo]:
    '''The members of the gzip tar at `path`, read in memory (nothing is extracted).'''
    with tarfile.open(fileobj=io.BytesIO(path.read_bytes()), mode='r:gz') as archive:
        return {member.name: member for member in archive.getmembers()}


def ArchiveMemberBytes(path, name: str) -> bytes:
    '''The content of member `name` of the gzip tar at `path`, read in memory.'''
    with tarfile.open(fileobj=io.BytesIO(path.read_bytes()), mode='r:gz') as archive:
        return archive.extractfile(name).read()


def test_RepresentativeRun_HoldsExactlyTheRequestedTopLevelEntries(fxtReliability, fxtRunReliability, fxtArtifacts):
    runDir = fxtArtifacts.RepresentativeRun()
    assert sorted(path.name for path in runDir.iterdir()) == sorted(REPRESENTATIVE_RUN_FILES)
    (status, summary) = WriteRunSummary(fxtRunReliability, runDir)
    assert (status, summary['ok'], summary['runId']) == (0, True, runDir.name)
    assert summary['stageErrors'] == summary['invalidArtifacts'] == summary['missingRequiredArtifactTypes'] == []
    entries = sorted(runDir.iterdir())
    # Exactly the 13 requested names (hidden and temporary files included), each a regular file, not a directory or a
    #   symlink: no extra top-level dump, loose event log or checksum manifest.
    assert [entry.name for entry in entries] == sorted(RUN_INVENTORY)
    assert [entry.name for entry in entries if not entry.is_file() or entry.is_symlink()] == []
    assert {entry.name: fxtReliability.Classify(entry) for entry in entries} == {
        name: kind for (name, (kind, _format)) in RUN_INVENTORY.items()
    }
    assert {entry.name: fxtReliability.ArtifactType(entry, RUN_INVENTORY[entry.name][0]) for entry in entries
            if RUN_INVENTORY[entry.name][0]} == {
        name: (True, artifactFormat) for (name, (kind, artifactFormat)) in RUN_INVENTORY.items() if kind
    }
    # The summary lists every evidence artifact but itself, the stage-error input and the readiness marker.
    assert {record['path']: record['type'] for record in summary['artifacts']} == {
        name: kind for (name, (kind, _format)) in RUN_INVENTORY.items() if kind and name != 'evidence-summary.json'
    }


def test_RepresentativeRun_KeepsTheDumpInsideTheExtractionArchiveAndMemorySeparate(fxtArtifacts):
    runDir = fxtArtifacts.RepresentativeRun()
    archive = runDir / 'guest-fs--crash-info--sda3.tgz'
    # The producer's layout, with the Windows dump copy as small inert PAGEDU64 header bytes (not a minidump).
    members = ArchiveMembers(archive)
    assert set(members) == EXTRACTION_ARCHIVE_LAYOUT
    assert {name for (name, member) in members.items() if member.isdir()} == {
        '.', './Windows', './Windows/System32', './Windows/System32/winevt', './Windows/System32/winevt/Logs',
    }
    dump = ArchiveMemberBytes(archive, './MEMORY.DMP')
    assert (dump[:8], len(dump)) == (b'PAGEDU64', PAGEDU64_HEADER_SIZE)
    assert not dump.startswith(b'MDMP')
    # The memory capture is its own archive: one member holding a synthetic ELF core (ET_CORE).
    memory = runDir / 'vm-memory.elf.tar.gz'
    [memoryMember] = ArchiveMembers(memory).values()
    core = ArchiveMemberBytes(memory, memoryMember.name)
    assert (memoryMember.name, core[:4], core[16]) == ('vm.memory.dump', b'\x7fELF', 4)
    assert sorted(runDir.glob('*.DMP')) == []


def test_RepresentativeRun_KeepsThePipelineLogAndTheReadinessMarkerInTheRunDirectory(fxtArtifacts):
    runDir = fxtArtifacts.RepresentativeRun()
    readiness = runDir / 'watcher-ready'
    # A regular file holding this run's ID, beside the artifacts; not a directory.
    assert (readiness.parent, readiness.is_file(), readiness.is_dir()) == (runDir, True, False)
    assert readiness.read_text(encoding='utf-8') == f'{runDir.name}\n'
    log = (runDir / 'watcher.log').read_text(encoding='utf-8').splitlines()
    assert log and all(re.fullmatch(r'\[[0-9]{2}:[0-9]{2}:[0-9]{2}\] \S.*', line) for line in log)


def test_ProducerContract_EveryInventoryEntryIsWrittenIntoTheRunDirectory():
    # Read as text only: the names are the producers' own, and the pipeline log and readiness marker are files in the
    #   run directory, written as the fixture builds them.
    assert set(PRODUCER_LINES) == set(RUN_INVENTORY)
    sources = {}
    for (name, (script, line)) in PRODUCER_LINES.items():
        source = sources.setdefault(script, (SCRIPT_DIR / script).read_text(encoding='utf-8'))
        assert line in source, name
    (runner, watcher) = (sources['bsod-pipeline/bsod-runner.sh'], sources['host/bsod-watcher.sh'])
    extractor = sources['host/extract--guest-os--crash-info.sh']
    assert 'typeset outDir="${evidenceRoot}/${runId}"' in runner
    assert 'watchArgArr=("${commonArgArr[@]}" --ready-file "${readyFile}")' in runner
    assert ("printf '%s\\n' \"${runId}\" > \"${readyTmp}\"; chmod 0600 \"${readyTmp}\"; "
            'mv -f "${readyTmp}" "${cfgArr[readyFile]}"') in watcher
    logFunction = "function Log () { printf '[%s] %s\\n' \"$(date -u +%H:%M:%S)\" \"$*\" | tee -a \"${pipelineLog}\""
    assert logFunction in watcher
    assert 'python3 "${scriptDir}/reliability.py" write-summary --out "${outDir}"' in watcher
    assert 'tar zc -C "${podTmp}/" ./ \\\n' in extractor
    assert "[outDir]=.outputDir" in extractor


@pytest.mark.parametrize('size', [0, 1, 1024 * 1024 + 3], ids=['empty', 'one-byte', 'over-one-read-chunk'])
def test_Sha256File_MatchesHashlibForSyntheticContent(fxtReliability, fxtArtifacts, size):
    data = (bytes(range(256)) * (size // 256 + 1))[:size]
    assert fxtReliability.Sha256File(fxtArtifacts.Write('blob.bin', data)) == hashlib.sha256(data).hexdigest()
