'''Evidence summary metadata from reliability.py write-summary, built from a synthetic run directory.'''
import json

import pytest

from bsod_fixture.libs import GUARD_FIXTURES
from bsod_fixture.libs.artifacts import (
    EXTRACTION_SYSTEM_EVTX,
    EvtxBytes,
    ExtractionArchiveBytes,
    MemoryTargzBytes,
    PngBytes,
)

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

# One valid artifact per kind natural-rhov (the passive watcher's summary) requires: what a real run writes, including
#   the offline extraction archive. No loose EVTX file, checksum manifest or stage result is required.
NATURAL_ARTIFACTS = {
    'screenshot': ('bsod-screenshot.png', PngBytes()),
    'memory': ('vm-memory.elf.tar.gz', MemoryTargzBytes()),
    'log': ('watcher.log', 'watcher armed\n'),
    'json': ('recovery-metadata.json', '{"runId": "fixture-run-001"}'),
    'archive': ('guest-fs--crash-info--sda3.tgz', ExtractionArchiveBytes()),
}
# Optional kinds: written by some runs (or by hand), never required, validated when present.
EVTX_ARTIFACT = ('System.evtx', EvtxBytes())
# rhov-snapshot-recovery requires only memory and json (no log or screenshot, as pull request #2 left it).
SNAPSHOT_ARTIFACTS = {kind: NATURAL_ARTIFACTS[kind] for kind in ('memory', 'json')}
# Results of tooling the pipeline no longer runs: neither required nor interpreted.
OBSOLETE_RESULTS = ('parse-dump-header.json', 'events.json')


# The stage error file, inside the run directory; its name classifies as a log, so the summary must skip it explicitly.
STAGE_ERRORS_NAME = 'stage-errors.log'


def Summarize(runReliability, evidenceDir, mode: str) -> tuple[int, dict]:
    '''Run write-summary on `evidenceDir` for `mode` and return (exit status, summary).'''
    return runReliability([
        'write-summary', '--out', str(evidenceDir), '--stage-errors', str(evidenceDir / STAGE_ERRORS_NAME),
        '--mode', mode, '--vm', 'fixture-vm', '--namespace', 'fixture-ns', '--run-id', 'fixture-run-001',
    ])


def WriteManifest(reliability, artifacts, extraEntries=()) -> None:
    '''Write checksums.sha256 for every artifact the summary must find in it (all but logs), plus `extraEntries`.'''
    root = artifacts.root
    lines = [
        f'{reliability.Sha256File(path)}  {path.relative_to(root)}'
        for path in sorted(root.rglob('*'))
        if path.is_file() and reliability.Classify(path) not in {None, 'log'}
    ]
    artifacts.Write('checksums.sha256', '\n'.join([*lines, *extraEntries]) + '\n')


def WriteNaturalEvidence(artifacts, omit: tuple[str, ...] = ()) -> None:
    '''Write the natural-rhov artifacts except the kinds in `omit`.'''
    for (kind, (name, data)) in NATURAL_ARTIFACTS.items():
        if kind not in omit:
            artifacts.Write(name, data)


@pytest.mark.parametrize('withManifest', [False, True], ids=['as-a-run-writes-it', 'with-checksum-manifest'])
def test_WriteSummary_AcceptsCompleteNaturalEvidence(fxtReliability, fxtRunReliability, fxtArtifacts, withManifest):
    # A real run leaves no loose EVTX file, checksum manifest or stage result; none is required.
    WriteNaturalEvidence(fxtArtifacts)
    if withManifest:
        WriteManifest(fxtReliability, fxtArtifacts)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'natural-rhov')
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes'], summary['invalidArtifacts']) == \
        (0, True, [], [])
    assert (summary['mode'], summary['vm'], summary['namespace'], summary['runId']) == \
        ('natural-rhov', 'fixture-vm', 'fixture-ns', 'fixture-run-001')
    records = {record['path']: record for record in summary['artifacts']}
    expected = {name: kind for (kind, (name, _data)) in NATURAL_ARTIFACTS.items()}
    if withManifest:
        expected['checksums.sha256'] = 'checksums'
    assert {path: record['type'] for (path, record) in records.items()} == expected
    for path in expected:
        assert records[path]['sha256'] == fxtReliability.Sha256File(fxtArtifacts.root / path)
        assert records[path]['valid'] is True
    # The file on disk is the same summary as the one printed.
    assert json.loads((fxtArtifacts.root / 'evidence-summary.json').read_text(encoding='utf-8')) == summary


@pytest.mark.parametrize('missingKind', sorted(NATURAL_ARTIFACTS))
def test_WriteSummary_ListsEachMissingRequiredKind(fxtRunReliability, fxtArtifacts, missingKind):
    WriteNaturalEvidence(fxtArtifacts, (missingKind,))
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'natural-rhov')
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes']) == (1, False, [missingKind])


@pytest.mark.parametrize('partialArchive', [
    pytest.param(ExtractionArchiveBytes({EXTRACTION_SYSTEM_EVTX: EvtxBytes()}), id='missing-members'),
    pytest.param(ExtractionArchiveBytes()[:-40], id='truncated'),
])
def test_WriteSummary_NaturalModeRejectsAPartialExtractionArchive(fxtRunReliability, fxtArtifacts, partialArchive):
    WriteNaturalEvidence(fxtArtifacts)
    archiveName = NATURAL_ARTIFACTS['archive'][0]
    fxtArtifacts.Write(archiveName, partialArchive)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'natural-rhov')
    # The only archive is invalid, so the required kind is missing and the summary fails; the file stays listed.
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes']) == (1, False, ['archive'])
    assert [record['path'] for record in summary['invalidArtifacts']] == [archiveName]


@pytest.mark.parametrize('case', [
    'complete', 'malformed-json', 'invalid-evtx', 'hash-mismatch', 'not-in-manifest', 'orphan-entry',
])
def test_WriteSummary_NaturalModeValidatesPresentFilesAndAnyManifest(fxtReliability, fxtRunReliability, fxtArtifacts,
                                                                     case):
    WriteNaturalEvidence(fxtArtifacts)
    # An optional EVTX file is validated when present, but its kind is not required.
    fxtArtifacts.Write(EVTX_ARTIFACT[0], b'not an evtx file' if case == 'invalid-evtx' else EVTX_ARTIFACT[1])
    if case == 'malformed-json':
        fxtArtifacts.Write('host-signals.json', 'not json')
    extraEntries = [f'{"0" * 64}  gone.json'] if case == 'orphan-entry' else []
    WriteManifest(fxtReliability, fxtArtifacts, extraEntries)
    if case == 'hash-mismatch':
        fxtArtifacts.Write('bsod-screenshot.png', PngBytes(width=2))
    if case == 'not-in-manifest':
        fxtArtifacts.Write('late.json', '{}')
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'natural-rhov')
    invalid = {record['path']: record.get('error') for record in summary['invalidArtifacts']}
    expected = {
        'complete': (True, {}, [], []),
        # Malformed JSON fails structural validation, and json is a required kind, so the summary fails.
        'malformed-json': (False, {'host-signals.json': None}, [], []),
        # Listed as invalid, but evtx is not a required kind, so it does not fail the summary.
        'invalid-evtx': (True, {'System.evtx': None}, [], []),
        # The only screenshot is now invalid, so the required kind is missing as well.
        'hash-mismatch': (False, {'bsod-screenshot.png': 'manifest-hash-mismatch'}, [], ['screenshot']),
        'not-in-manifest': (False, {'late.json': 'manifest-entry-missing'}, [], []),
        'orphan-entry': (False, {}, [{'stage': 'checksum', 'error': 'manifest entry without file: gone.json'}], []),
    }[case]
    assert (summary['ok'], invalid, summary['stageErrors'], summary['missingRequiredArtifactTypes']) == expected
    assert status == (0 if expected[0] else 1)
    if case == 'malformed-json':
        assert [record['format'] for record in summary['invalidArtifacts']] == ['invalid-json']


def test_WriteSummary_RecordsStageErrorsAndUnreadableLines(fxtReliability, fxtRunReliability, fxtArtifacts):
    WriteNaturalEvidence(fxtArtifacts)
    WriteManifest(fxtReliability, fxtArtifacts)
    stageFile = fxtArtifacts.Write(STAGE_ERRORS_NAME, '{"stage": "memory", "error": "synthetic"}\n\nnot json\n')
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'natural-rhov')
    # Complete evidence otherwise: only the stage errors fail it.
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes'], summary['invalidArtifacts']) == \
        (1, False, [], [])
    assert summary['stageErrors'] == [
        {'stage': 'memory', 'error': 'synthetic'},
        {'stage': 'summary', 'error': 'invalid stage error line 3'},
    ]
    # The stage error file would classify as a log, but is not reported as an artifact.
    assert fxtReliability.Classify(stageFile) == 'log'
    assert STAGE_ERRORS_NAME not in {record['path'] for record in summary['artifacts']}


@pytest.mark.parametrize(('entry', 'error'), [
    pytest.param('not-a-hash  bsod-screenshot.png', 'malformed manifest entry at line {line}', id='malformed'),
    pytest.param(f'{"a" * 64}  ./', 'empty path in manifest at line {line}', id='empty-path'),
    pytest.param('{screenshotHash}  bsod-screenshot.png', 'duplicate manifest entry: bsod-screenshot.png',
                 id='duplicate'),
])
def test_WriteSummary_RecordsMalformedManifestLines(fxtReliability, fxtRunReliability, fxtArtifacts, entry, error):
    WriteNaturalEvidence(fxtArtifacts)
    screenshotHash = fxtReliability.Sha256File(fxtArtifacts.root / NATURAL_ARTIFACTS['screenshot'][0])
    WriteManifest(fxtReliability, fxtArtifacts, [entry.format(screenshotHash=screenshotHash)])
    # The extra entry is the manifest's last line.
    line = len((fxtArtifacts.root / 'checksums.sha256').read_text(encoding='utf-8').splitlines())
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'natural-rhov')
    assert (status, summary['ok'], summary['invalidArtifacts'], summary['missingRequiredArtifactTypes']) == \
        (1, False, [], [])
    assert summary['stageErrors'] == [{'stage': 'checksum', 'error': error.format(line=line)}]


def test_WriteSummary_SkipsSymlinkedArtifacts(fxtReliability, fxtRunReliability, fxtArtifacts, tmp_path):
    WriteNaturalEvidence(fxtArtifacts)
    WriteManifest(fxtReliability, fxtArtifacts)
    # Linked after the manifest is written, so only the summary's own skipping keeps it out.
    outside = tmp_path / 'outside-screenshot.png'
    outside.write_bytes(PngBytes())
    (fxtArtifacts.root / 'linked-screenshot.png').symlink_to(outside)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'natural-rhov')
    assert (status, summary['ok']) == (0, True)
    assert 'linked-screenshot.png' not in {record['path'] for record in summary['artifacts']}


# A mode the summary does not know, including one it no longer provides, is refused.
@pytest.mark.parametrize('mode', ['no-such-mode', 'intentional-rhov'])
def test_WriteSummary_RejectsAnUnknownMode(fxtRunReliability, fxtArtifacts, mode):
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, mode)
    assert (status, summary['ok']) == (1, False)
    assert summary['stageErrors'] == [{'stage': 'summary', 'error': f'unknown summary mode: {mode}'}]


def WriteSnapshotEvidence(artifacts, omit: tuple[str, ...] = ()) -> None:
    '''Write snapshot-recovery evidence, leaving out the kinds in `omit`.'''
    for (kind, (name, data)) in SNAPSHOT_ARTIFACTS.items():
        if kind not in omit:
            artifacts.Write(name, data)


def test_WriteSummary_SnapshotRecoveryNeedsOnlyMemoryAndJson(fxtRunReliability, fxtArtifacts):
    WriteSnapshotEvidence(fxtArtifacts)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'rhov-snapshot-recovery')
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes'], summary['invalidArtifacts']) == \
        (0, True, [], [])
    assert {record['type'] for record in summary['artifacts']} == {'memory', 'json'}


@pytest.mark.parametrize('missingKind', sorted(SNAPSHOT_ARTIFACTS))
def test_WriteSummary_SnapshotRecoveryListsEachMissingRequirement(fxtRunReliability, fxtArtifacts, missingKind):
    WriteSnapshotEvidence(fxtArtifacts, (missingKind,))
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'rhov-snapshot-recovery')
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes']) == (1, False, [missingKind])


@pytest.mark.parametrize('obsolete', [
    pytest.param(None, id='absent'),
    pytest.param('{"ok": false}', id='stale-reporting-failure'),
])
@pytest.mark.parametrize('name', OBSOLETE_RESULTS)
@pytest.mark.parametrize('mode', ['natural-rhov', 'rhov-snapshot-recovery'])
def test_WriteSummary_NeitherRequiresNorInterpretsObsoleteStageResults(fxtReliability, fxtRunReliability, fxtArtifacts,
                                                                       mode, name, obsolete):
    # Written before the checksum manifest, so a stale copy is covered by it like any other artifact.
    if obsolete is not None:
        fxtArtifacts.Write(name, obsolete)
    if mode == 'natural-rhov':
        WriteNaturalEvidence(fxtArtifacts)
    else:
        WriteSnapshotEvidence(fxtArtifacts)
    WriteManifest(fxtReliability, fxtArtifacts)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, mode)
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes'], summary['invalidArtifacts']) == \
        (0, True, [], [])
    records = {record['path']: record for record in summary['artifacts']}
    if obsolete is None:
        assert name not in records
    else:
        # Inventoried and checksummed as an ordinary JSON artifact; its `ok: false` is not read as a stage failure.
        assert (records[name]['type'], records[name]['valid']) == ('json', True)
        assert 'error' not in records[name]
