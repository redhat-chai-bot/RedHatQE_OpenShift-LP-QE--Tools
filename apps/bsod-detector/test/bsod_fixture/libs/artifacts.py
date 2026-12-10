'''
Synthetic evidence artifacts for the offline suite.

Every builder returns bytes shaped only as far as the code under test inspects them (signatures, headers, chunk CRCs,
ELF program headers); nothing is taken from a real guest, dump or cluster. ArtifactFactory writes them into a
per-test evidence directory under pytest's temporary path.
'''
import io
import struct
import tarfile
import zlib
from pathlib import Path

import pytest

PAGEDU64_HEADER_SIZE = 0x2000


def PngBytes(width: int = 1, height: int = 1, isCrcCorrupt: bool = False) -> bytes:
    '''A minimal PNG: signature, one IHDR chunk and IEND, with real chunk CRCs unless `isCrcCorrupt`.'''
    def Chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', crc)
    ihdr = Chunk(b'IHDR', struct.pack('>II5B', width, height, 8, 2, 0, 0, 0))
    if isCrcCorrupt:
        ihdr = ihdr[:-1] + bytes([ihdr[-1] ^ 0xFF])
    return b'\x89PNG\r\n\x1a\n' + ihdr + Chunk(b'IEND', b'')


def Pagedu64Bytes(*, size: int = PAGEDU64_HEADER_SIZE, signature: bytes = b'PAGEDU64') -> bytes:
    '''A Windows kernel dump header as far as ValidateDump reads it: the signature, zero-padded to `size` bytes.'''
    return (signature + bytes(size))[:size]


def ElfCoreBytes(elfType: int = 4, programCount: int = 1, trailing: bytes = b'') -> bytes:
    '''
    A 64-bit little-endian ELF core (ET_CORE unless `elfType` says otherwise) with one 8-byte PT_NOTE segment.
    `programCount` is the program header count the header claims (only one is present); `trailing` is appended.
    '''
    header = bytearray(64)
    header[:7] = b'\x7fELF\x02\x01\x01'
    struct.pack_into('<HHI', header, 0x10, elfType, 0x3E, 1)
    struct.pack_into('<Q', header, 0x20, 64)
    struct.pack_into('<HHH', header, 0x34, 64, 56, programCount)
    programHeader = bytearray(56)
    struct.pack_into('<I', programHeader, 0, 4)
    struct.pack_into('<Q', programHeader, 8, 120)
    struct.pack_into('<Q', programHeader, 32, 8)
    return bytes(header + programHeader) + b'NOTEDATA' + trailing


def MemoryTargzBytes(members=('vm.memory.dump',), payload: bytes | None = None) -> bytes:
    '''A gzip tar like a KubeVirt memory export: each named member holds `payload` (an ELF core by default).'''
    content = ElfCoreBytes() if payload is None else payload
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as tar:
        for name in members:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(content))
    return stream.getvalue()


# Member paths of the offline extraction archive, as extract--guest-os--crash-info.sh lays them out.
EXTRACTION_MEMORY = 'MEMORY.DMP'
EXTRACTION_SYSTEM_EVTX = 'Windows/System32/winevt/Logs/System.evtx'
EXTRACTION_APPLICATION_EVTX = 'Windows/System32/winevt/Logs/Application.evtx'


def ExtractionArchiveBytes(files: dict[str, bytes] | None = None, *, prefix: str = './',
                           links: tuple[str, ...] = ()) -> bytes:
    '''
    A gzip tar laid out like the offline extraction archive (`tar zc -C <dir> ./`): `files` maps member paths (under
    `prefix`) to content, by default a page file copy and both EVTX logs; each name in `links` is added as a symlink.
    '''
    if files is None:
        files = {EXTRACTION_MEMORY: b'synthetic page file copy', EXTRACTION_SYSTEM_EVTX: EvtxBytes(),
                 EXTRACTION_APPLICATION_EVTX: EvtxBytes()}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        for (name, data) in files.items():
            info = tarfile.TarInfo(prefix + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for name in links:
            info = tarfile.TarInfo(prefix + name)
            (info.type, info.linkname) = (tarfile.SYMTYPE, 'target')
            archive.addfile(info)
    return buffer.getvalue()


def EvtxBytes(size: int = 4096) -> bytes:
    '''An EVTX file header: the ElfFile magic followed by zeros up to `size`.'''
    return (b'ElfFile\x00' + bytes(size))[:size]


class ArtifactFactory:
    '''Writes synthetic artifacts into one evidence directory and returns their paths.'''

    def __init__(self, root: Path) -> None:
        self.root = root

    def Write(self, name: str, data: bytes | str) -> Path:
        '''Write `data` to `name` (relative to the evidence directory, parents created) and return the path.'''
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding='utf-8')
        else:
            path.write_bytes(data)
        return path

    def Screenshot(self, name: str = 'bsod-screenshot.png', **options) -> Path:
        return self.Write(name, PngBytes(**options))

    def Dump(self, name: str = 'MEMORY.DMP', **options) -> Path:
        return self.Write(name, Pagedu64Bytes(**options))

    def MemoryElf(self, name: str = 'vm-memory.elf', **options) -> Path:
        return self.Write(name, ElfCoreBytes(**options))

    def MemoryTargz(self, name: str = 'vm-memory.elf.tar.gz', **options) -> Path:
        return self.Write(name, MemoryTargzBytes(**options))

    def Evtx(self, name: str = 'System.evtx', **options) -> Path:
        return self.Write(name, EvtxBytes(**options))


@pytest.fixture
def fxtEvidenceDir(tmp_path) -> Path:
    '''An empty run directory, like <evidence mount>/<run ID>, under the test's temporary path.'''
    path = tmp_path / 'evidence' / 'fixture-run-001'
    path.mkdir(parents=True)
    return path


@pytest.fixture
def fxtArtifacts(fxtEvidenceDir) -> ArtifactFactory:
    '''ArtifactFactory writing into fxtEvidenceDir.'''
    return ArtifactFactory(fxtEvidenceDir)
