'''
Dump header reports from src/scripts/host/parse-dump-header.sh on synthetic PAGEDU64 headers.

Each test runs the parser through components.RunDumpParser only: files inside the test's own directory, a minimal
environment and refusing stubs for every cluster, guest or network command.
'''
import json

import pytest

from bsod_fixtures import GUARD_FIXTURES
from bsod_fixtures.artifacts import Pagedu64Bytes
from bsod_fixtures.components import DATA_DIR, RunDumpParser

pytestmark = [pytest.mark.parser, pytest.mark.usefixtures(*GUARD_FIXTURES)]

KNOWN_CODES = sorted(json.loads((DATA_DIR / 'bugcheck-codes.json').read_text(encoding='utf-8'))['codes'].items())
MINIDUMP_SIGNATURE = b'MDMP\x93\xa7\x00\x00'


def ExpectedParameters(index: int) -> list[str]:
    '''The four synthetic parameters written for the code at `index`, formatted as the parser prints them.'''
    return [f'0x{value:016X}' for value in (index, index + 1, 0xFFFFF80000000000 + index, 0)]


@pytest.fixture(scope='module')
def fxtKnownCodeReport(fxtOfflineModuleGuard, tmp_path_factory):
    '''One --dir run over a synthetic dump per code in bugcheck-codes.json, under the module guard: (exit status,
    report, records by file).'''
    workDir = tmp_path_factory.mktemp('known-codes')
    dumpDir = workDir / 'dumps'
    dumpDir.mkdir()
    for (index, (code, _entry)) in enumerate(KNOWN_CODES):
        parameters = (index, index + 1, 0xFFFFF80000000000 + index, 0)
        (dumpDir / f'{code}.dmp').write_bytes(Pagedu64Bytes(int(code, 16), parameters=parameters))
    (status, report, _stderr) = RunDumpParser(workDir, ['--dir', str(dumpDir)])
    return status, report, {record['file']: record for record in report['dumps']}


def test_ParseDumpHeader_ReportsEveryKnownCodeAsOk(fxtKnownCodeReport):
    (status, report, _records) = fxtKnownCodeReport
    assert (status, report['ok'], report['totalDumps'], report['warnings']) == (0, True, len(KNOWN_CODES), [])


@pytest.mark.parametrize(('index', 'code', 'name'), [
    pytest.param(index, code, entry['name'], id=code) for (index, (code, entry)) in enumerate(KNOWN_CODES)
])
def test_ParseDumpHeader_ResolvesTheCodeNameAndParameters(fxtKnownCodeReport, index, code, name):
    record = fxtKnownCodeReport[2][f'{code}.dmp']
    assert record == {
        'file': f'{code}.dmp', 'bugCheckCode': code, 'bugCheckName': name,
        'parameters': ExpectedParameters(index), 'valid': True,
    }


@pytest.mark.parametrize(('data', 'record', 'warning'), [
    pytest.param(Pagedu64Bytes(0x0A, signature=MINIDUMP_SIGNATURE),
                 {'bugCheckCode': None, 'bugCheckName': None, 'valid': False, 'error': 'not a PAGEDU64 dump'},
                 'sample.dmp: not a PAGEDU64 dump (sig=4d444d5093a70000), skipped', id='not-pagedu64'),
    pytest.param(Pagedu64Bytes(0x12345678),
                 {'bugCheckCode': '0x12345678', 'bugCheckName': None, 'valid': True},
                 'sample.dmp: code 0x12345678 not in bugcheck-codes.json', id='unknown-code'),
])
def test_ParseDumpHeader_FlagsInvalidOrUnknownDumps(fxtDumpParser, fxtArtifacts, data, record, warning):
    path = fxtArtifacts.Write('sample.dmp', data)
    (status, report, _stderr) = fxtDumpParser([str(path)])
    assert (status, report['ok'], report['warnings']) == (1, False, [warning])
    assert {key: report['dumps'][0][key] for key in record} == record


@pytest.mark.parametrize('size', [
    pytest.param(0x20, id='shorter-than-the-code'),
    pytest.param(0x48, id='shorter-than-the-parameters'),
])
def test_ParseDumpHeader_FailsWithoutAReportOnATruncatedHeader(fxtDumpParser, fxtArtifacts, size):
    path = fxtArtifacts.Write('sample.dmp', Pagedu64Bytes(0x0A, size=size))
    (status, report, stderr) = fxtDumpParser([str(path)])
    assert (status, report) == (1, None)
    assert 'short dump header' in stderr


@pytest.mark.parametrize(('argList', 'message'), [
    pytest.param([], 'no dump files specified', id='no-arguments'),
    pytest.param(['missing.dmp'], 'file not found: missing.dmp', id='missing-file'),
    pytest.param(['--dir', 'no-such-dir'], 'directory not found: no-such-dir', id='missing-directory'),
])
def test_ParseDumpHeader_RejectsUsageErrorsWithStatusTwo(fxtDumpParser, argList, message):
    (status, report, stderr) = fxtDumpParser(argList)
    assert (status, report) == (2, None)
    assert f'parse-dump-header: {message}' in stderr


def test_ParseDumpHeader_ReadsCodeNamesFromTheConfiguredFile(fxtDumpParser, fxtArtifacts, tmp_path):
    codesFile = tmp_path / 'codes.json'
    codesFile.write_text('{"codes": {"0x000000AA": {"name": "SYNTHETIC_CODE", "description": "Test only."}}}',
                         encoding='utf-8')
    path = fxtArtifacts.Write('sample.dmp', Pagedu64Bytes(0xAA))
    (status, report, _stderr) = fxtDumpParser([str(path)], codesFile=codesFile)
    assert (status, report['dumps'][0]['bugCheckName']) == (0, 'SYNTHETIC_CODE')
    (status, report, stderr) = fxtDumpParser([str(path)], codesFile=tmp_path / 'absent.json')
    assert (status, report) == (2, None)
    assert 'bugcheck-codes.json not found' in stderr
