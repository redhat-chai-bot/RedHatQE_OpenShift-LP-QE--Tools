'''Evidence summary metadata from reliability.py write-summary, built from a synthetic run directory.'''
import json

import pytest

from bsod_fixtures import GUARD_FIXTURES
from bsod_fixtures.artifacts import EvtxBytes, MemoryTargzBytes, PngBytes

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

# One valid artifact per kind that intentional-rhov requires.
INTENTIONAL_ARTIFACTS = {
    'screenshot': ('bsod-screenshot.png', PngBytes()),
    'memory': ('vm-memory.elf.tar.gz', MemoryTargzBytes()),
    'log': ('watcher.log', 'watcher armed\n'),
    'json': ('recovery-metadata.json', '{"runId": "fixture-run-001"}'),
}
# rhov-snapshot-recovery: memory, evtx, json and checksums are required (no log or screenshot, as pull request #2
#   left it), plus a passing events.json result, the only stage result still required.
SNAPSHOT_ARTIFACTS = {
    'memory': INTENTIONAL_ARTIFACTS['memory'],
    'evtx': ('System.evtx', EvtxBytes()),
    'json': INTENTIONAL_ARTIFACTS['json'],
}
SNAPSHOT_RESULTS = ('events.json',)
# The obsolete dump-header result: no longer part of the summary contract, so neither required nor interpreted.
OBSOLETE_RESULT = 'parse-dump-header.json'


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


def test_WriteSummary_AcceptsCompleteIntentionalEvidence(fxtReliability, fxtRunReliability, fxtArtifacts):
    paths = {kind: fxtArtifacts.Write(name, data) for (kind, (name, data)) in INTENTIONAL_ARTIFACTS.items()}
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'intentional-rhov')
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes']) == (0, True, [])
    assert (summary['mode'], summary['vm'], summary['namespace'], summary['runId']) == \
        ('intentional-rhov', 'fixture-vm', 'fixture-ns', 'fixture-run-001')
    records = {record['type']: record for record in summary['artifacts']}
    assert set(records) == set(INTENTIONAL_ARTIFACTS)
    for (kind, path) in paths.items():
        assert records[kind]['sha256'] == fxtReliability.Sha256File(path)
        assert records[kind]['valid'] is True
    # The file on disk is the same summary as the one printed.
    assert json.loads((fxtArtifacts.root / 'evidence-summary.json').read_text(encoding='utf-8')) == summary


@pytest.mark.parametrize('missingKind', sorted(INTENTIONAL_ARTIFACTS))
def test_WriteSummary_ListsEachMissingRequiredKind(fxtRunReliability, fxtArtifacts, missingKind):
    for (kind, (name, data)) in INTENTIONAL_ARTIFACTS.items():
        if kind != missingKind:
            fxtArtifacts.Write(name, data)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'intentional-rhov')
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes']) == (1, False, [missingKind])


def WriteNaturalEvidence(artifacts, events: str | None) -> None:
    '''Write the natural-rhov evidence (intentional kinds plus EVTX) and `events` as events.json unless it is None.'''
    for (name, data) in INTENTIONAL_ARTIFACTS.values():
        artifacts.Write(name, data)
    artifacts.Write('System.evtx', EvtxBytes())
    if events is not None:
        artifacts.Write('events.json', events)


@pytest.mark.parametrize('case', [
    'complete', 'failed-result', 'malformed-result', 'hash-mismatch', 'not-in-manifest', 'orphan-entry',
    'missing-results',
])
def test_WriteSummary_NaturalModeChecksResultsAndManifest(fxtReliability, fxtRunReliability, fxtArtifacts, case):
    events = {'failed-result': '{"ok": false}', 'malformed-result': 'not json', 'missing-results': None}
    WriteNaturalEvidence(fxtArtifacts, events.get(case, '{"ok": true}'))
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
        'failed-result': (False, {'events.json': 'stage-result-reports-failure'}, [], []),
        # Malformed JSON fails structural validation, so the stage-result check is not reached.
        'malformed-result': (False, {'events.json': None}, [], []),
        # The only screenshot is now invalid, so the required kind is missing as well.
        'hash-mismatch': (False, {'bsod-screenshot.png': 'manifest-hash-mismatch'}, [], ['screenshot']),
        'not-in-manifest': (False, {'late.json': 'manifest-entry-missing'}, [], []),
        'orphan-entry': (False, {}, [{'stage': 'checksum', 'error': 'manifest entry without file: gone.json'}], []),
        'missing-results': (False, {}, [], ['json:events.json']),
    }[case]
    assert (summary['ok'], invalid, summary['stageErrors'], summary['missingRequiredArtifactTypes']) == expected
    assert status == (0 if expected[0] else 1)
    if case == 'malformed-result':
        assert [record['format'] for record in summary['invalidArtifacts']] == ['invalid-json']


def test_WriteSummary_RecordsStageErrorsAndUnreadableLines(fxtReliability, fxtRunReliability, fxtArtifacts):
    for (name, data) in INTENTIONAL_ARTIFACTS.values():
        fxtArtifacts.Write(name, data)
    stageFile = fxtArtifacts.Write(STAGE_ERRORS_NAME, '{"stage": "memory", "error": "synthetic"}\n\nnot json\n')
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'intentional-rhov')
    assert (status, summary['ok']) == (1, False)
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
    for (name, data) in INTENTIONAL_ARTIFACTS.values():
        fxtArtifacts.Write(name, data)
    screenshotHash = fxtReliability.Sha256File(fxtArtifacts.root / INTENTIONAL_ARTIFACTS['screenshot'][0])
    WriteManifest(fxtReliability, fxtArtifacts, [entry.format(screenshotHash=screenshotHash)])
    # The extra entry is the manifest's last line.
    line = len((fxtArtifacts.root / 'checksums.sha256').read_text(encoding='utf-8').splitlines())
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'intentional-rhov')
    assert (status, summary['ok'], summary['invalidArtifacts'], summary['missingRequiredArtifactTypes']) == \
        (1, False, [], [])
    assert summary['stageErrors'] == [{'stage': 'checksum', 'error': error.format(line=line)}]


def test_WriteSummary_SkipsSymlinkedArtifacts(fxtRunReliability, fxtArtifacts, tmp_path):
    for (name, data) in INTENTIONAL_ARTIFACTS.values():
        fxtArtifacts.Write(name, data)
    outside = tmp_path / 'outside-screenshot.png'
    outside.write_bytes(PngBytes())
    (fxtArtifacts.root / 'linked-screenshot.png').symlink_to(outside)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'intentional-rhov')
    assert (status, summary['ok']) == (0, True)
    assert 'linked-screenshot.png' not in {record['path'] for record in summary['artifacts']}


def test_WriteSummary_RejectsAnUnknownMode(fxtRunReliability, fxtArtifacts):
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'no-such-mode')
    assert (status, summary['ok']) == (1, False)
    assert summary['stageErrors'] == [{'stage': 'summary', 'error': 'unknown summary mode: no-such-mode'}]


def WriteSnapshotEvidence(reliability, artifacts, omit: tuple[str, ...] = ()) -> None:
    '''Write snapshot-recovery evidence and its checksum manifest, leaving out the kinds and result files in `omit`.'''
    for (kind, (name, data)) in SNAPSHOT_ARTIFACTS.items():
        if kind not in omit:
            artifacts.Write(name, data)
    for name in SNAPSHOT_RESULTS:
        if name not in omit:
            artifacts.Write(name, '{"ok": true}')
    if 'checksums' not in omit:
        WriteManifest(reliability, artifacts)


def test_WriteSummary_SnapshotRecoveryNeedsNoLogOrScreenshot(fxtReliability, fxtRunReliability, fxtArtifacts):
    WriteSnapshotEvidence(fxtReliability, fxtArtifacts)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'rhov-snapshot-recovery')
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes'], summary['invalidArtifacts']) == \
        (0, True, [], [])
    assert {record['type'] for record in summary['artifacts']} == {'memory', 'evtx', 'json', 'checksums'}


@pytest.mark.parametrize(('omit', 'missing'), [
    pytest.param(('memory',), ['memory'], id='memory'),
    pytest.param(('evtx',), ['evtx'], id='evtx'),
    pytest.param(('checksums',), ['checksums'], id='checksums'),
    pytest.param(('events.json',), ['json:events.json'], id='events-result'),
    # Without any JSON file the kind itself is missing too, not only the events.json result.
    pytest.param(('json', *SNAPSHOT_RESULTS), ['json', 'json:events.json'], id='all-json'),
])
def test_WriteSummary_SnapshotRecoveryListsEachMissingRequirement(fxtReliability, fxtRunReliability, fxtArtifacts,
                                                                  omit, missing):
    WriteSnapshotEvidence(fxtReliability, fxtArtifacts, omit)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, 'rhov-snapshot-recovery')
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes']) == (1, False, missing)


@pytest.mark.parametrize('obsolete', [
    pytest.param(None, id='absent'),
    pytest.param('{"ok": false}', id='stale-reporting-failure'),
])
@pytest.mark.parametrize('mode', ['natural-rhov', 'rhov-snapshot-recovery', 'intentional-rhov'])
def test_WriteSummary_NeitherRequiresNorInterpretsTheObsoleteDumpHeaderResult(fxtReliability, fxtRunReliability,
                                                                              fxtArtifacts, mode, obsolete):
    # Written before any checksum manifest, so a stale copy is covered by it like any other artifact.
    if obsolete is not None:
        fxtArtifacts.Write(OBSOLETE_RESULT, obsolete)
    if mode == 'natural-rhov':
        WriteNaturalEvidence(fxtArtifacts, '{"ok": true}')
        WriteManifest(fxtReliability, fxtArtifacts)
    elif mode == 'rhov-snapshot-recovery':
        WriteSnapshotEvidence(fxtReliability, fxtArtifacts)
    else:
        # intentional-rhov needs no stage result and no manifest; a stale copy used to fail it as well.
        for (name, data) in INTENTIONAL_ARTIFACTS.values():
            fxtArtifacts.Write(name, data)
    (status, summary) = Summarize(fxtRunReliability, fxtArtifacts.root, mode)
    assert (status, summary['ok'], summary['missingRequiredArtifactTypes'], summary['invalidArtifacts']) == \
        (0, True, [], [])
    records = {record['path']: record for record in summary['artifacts']}
    if obsolete is None:
        assert OBSOLETE_RESULT not in records
    else:
        # Inventoried and checksummed as an ordinary JSON artifact; its `ok: false` is not read as a stage failure.
        assert (records[OBSOLETE_RESULT]['type'], records[OBSOLETE_RESULT]['valid']) == ('json', True)
        assert 'error' not in records[OBSOLETE_RESULT]
