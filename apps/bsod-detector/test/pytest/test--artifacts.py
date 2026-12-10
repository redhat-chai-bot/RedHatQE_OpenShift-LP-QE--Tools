'''Artifact classification, structural validation and metadata in reliability.py, on synthetic files only.'''
import hashlib
import re

import pytest

from bsod_fixture.libs import GUARD_FIXTURES
from bsod_fixture.libs.artifacts import (
    EXTRACTION_APPLICATION_EVTX,
    EXTRACTION_MEMORY,
    EXTRACTION_SYSTEM_EVTX,
    ElfCoreBytes,
    EvtxBytes,
    ExtractionArchiveBytes,
    MemoryTargzBytes,
    Pagedu64Bytes,
    PngBytes,
)
from bsod_fixture.libs.components import HOST_DIR

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

MINIDUMP_SIGNATURE = b'MDMP\x93\xa7\x00\x00'
EXTRACTOR_SCRIPT = HOST_DIR / 'extract--guest-os--crash-info.sh'


@pytest.mark.parametrize(('name', 'kind'), [
    ('bsod-screenshot.png', 'screenshot'),
    ('vm-memory.elf.tar.gz', 'memory'),
    ('vm-memory.elf', 'memory'),
    ('MEMORY.DMP', 'dump'),
    ('System.evtx', 'evtx'),
    ('events.json', 'json'),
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
    pytest.param('events.json', 'json', '{"ok": true}', (True, 'json'), id='json'),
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
    pytest.param('events.json', 'json', '{not json', (False, 'invalid-json'), id='json-invalid'),
    pytest.param('watcher.log', 'log', b'binary\x00log', (False, 'text'), id='log-with-nul'),
])
def test_ArtifactType_RejectsMalformedSyntheticArtifacts(fxtReliability, fxtArtifacts, name, kind, data, expected):
    assert fxtReliability.ArtifactType(fxtArtifacts.Write(name, data), kind) == expected


# A complete extraction archive with one member replaced (or, with None, left out).
def ArchiveWith(name: str, data: bytes | None) -> bytes:
    files = {EXTRACTION_MEMORY: b'synthetic page file copy', EXTRACTION_SYSTEM_EVTX: EvtxBytes(),
             EXTRACTION_APPLICATION_EVTX: EvtxBytes()}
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


@pytest.mark.parametrize('size', [0, 1, 1024 * 1024 + 3], ids=['empty', 'one-byte', 'over-one-read-chunk'])
def test_Sha256File_MatchesHashlibForSyntheticContent(fxtReliability, fxtArtifacts, size):
    data = (bytes(range(256)) * (size // 256 + 1))[:size]
    assert fxtReliability.Sha256File(fxtArtifacts.Write('blob.bin', data)) == hashlib.sha256(data).hexdigest()
