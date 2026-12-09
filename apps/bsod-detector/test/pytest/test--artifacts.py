'''Artifact classification, structural validation and metadata in reliability.py, on synthetic files only.'''
import hashlib

import pytest

from bsod_fixtures import GUARD_FIXTURES
from bsod_fixtures.artifacts import (
    ElfCoreBytes,
    EvtxBytes,
    MemoryTargzBytes,
    Pagedu64Bytes,
    PngBytes,
)

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

MINIDUMP_SIGNATURE = b'MDMP\x93\xa7\x00\x00'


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
    ('notes.txt', None),
    ('screenshot.jpg', None),
    ('memory.bin', None),
])
def test_Classify_MapsEvidenceFileNamesToKinds(fxtReliability, tmp_path, name, kind):
    assert fxtReliability.Classify(tmp_path / name) == kind


@pytest.mark.parametrize(('name', 'kind', 'data', 'expected'), [
    pytest.param('bsod-screenshot.png', 'screenshot', PngBytes(), (True, 'png'), id='png'),
    pytest.param('MEMORY.DMP', 'dump', Pagedu64Bytes(0x0A), (True, 'dump'), id='pagedu64-dump'),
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
    pytest.param('MEMORY.DMP', 'dump', Pagedu64Bytes(0x0A, size=16), (False, 'dump[truncated]'), id='truncated-dump'),
    pytest.param('MEMORY.DMP', 'dump', Pagedu64Bytes(0x0A, signature=MINIDUMP_SIGNATURE),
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


@pytest.mark.parametrize(('kind', 'name', 'data', 'exitCode', 'expected'), [
    pytest.param('dump', 'MEMORY.DMP', Pagedu64Bytes(0x0A), 0, {'ok': True, 'format': 'dump'}, id='valid-dump'),
    pytest.param('screenshot', 'bsod-screenshot.png', PngBytes(), 0, {'ok': True, 'format': 'png'}, id='valid-png'),
    pytest.param('dump', 'MEMORY.DMP', b'', 1, {'ok': False, 'error': 'missing-or-empty'}, id='empty-file'),
    pytest.param('dump', 'MEMORY.DMP', Pagedu64Bytes(0x0A, size=64), 1,
                 {'ok': False, 'error': 'invalid-signature', 'format': 'dump[truncated]'}, id='truncated-dump'),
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
