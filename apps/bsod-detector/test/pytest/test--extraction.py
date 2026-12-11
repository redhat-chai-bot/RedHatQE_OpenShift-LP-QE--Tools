'''
Static contracts of the offline extractor that merged pull requests #2 and #3 introduced
(src/scripts/host/extract--guest-os--crash-info.sh), read as text only: nothing here runs it or touches a disk. Its
helper-Pod lifecycle, file mapping and copies are covered with mocks by the unittest suites test_guestfs_lifecycle.py
and test_recursive_mapping.py; these cases pin what those runs do not: the Stopped check comes before the helper, and
every guestfish call, the partition listing and the Windows probe included, opens the disk read-only.
'''
import re

import pytest

from bsod_fixture.libs import GUARD_FIXTURES
from bsod_fixture.libs.components import HOST_DIR

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

EXTRACTOR_SCRIPT = HOST_DIR / 'extract--guest-os--crash-info.sh'
# The guestfish commands the extractor may use: listing, probing, read-only mounting and copying out.
GUESTFISH_COMMANDS = frozenset({'run', 'list-filesystems', 'set-program', 'mount-ro', 'ls', 'copy-out', 'umount-all'})


@pytest.fixture(scope='module')
def fxtExtractorSource() -> str:
    '''The extractor script as text (never run).'''
    return EXTRACTOR_SCRIPT.read_text(encoding='utf-8')


def GuestfishCalls(script: str) -> list[tuple[list[str], list[list[str]]]]:
    '''Every guestfish call outside comments, with continuation lines joined: (options, commands with arguments).'''
    calls = []
    for line in re.sub(r'\\\n\s*', ' ', script).splitlines():
        if line.lstrip().startswith('#') or not (match := re.search(r'\bguestfish\s+(.*)', line)):
            continue
        tokens = re.split(r'\s*(?:\|\||&&)\s*', match.group(1).strip())[0].split()
        options = []
        while tokens and tokens[0].startswith('-'):
            options.append(tokens.pop(0))
            if options[-1] in {'-a', '-ra'}:
                options.append(tokens.pop(0))
        commands = [command.split() for command in ' '.join(tokens).split(' : ')]
        calls.append((options, commands))
    return calls


def test_Extractor_RequiresAStoppedVmBeforeStartingTheGuestfsHelper(fxtExtractorSource):
    script = fxtExtractorSource
    stoppedCheck = script.index('jq -es \'\n    ((length == 1) and (.[0].status.printableStatus == "Stopped"))\n\'')
    # Fail closed: errexit is on before the check, so a VM that is not Stopped ends the run there.
    assert script.index('set -euxo pipefail; shopt -s inherit_errexit\n') < stoppedCheck
    helper = script.index('exec virtctl -n "${ns}" guestfs')
    partitionScan = script.index('done 0< <(FindNTFS "${hlprPod}" "${helperPodCtr}")')
    assert stoppedCheck < helper < partitionScan


def test_Extractor_OpensTheGuestDiskReadOnlyInEveryGuestfishCall(fxtExtractorSource):
    calls = GuestfishCalls(fxtExtractorSource)
    # The partition listing, the Windows probe and the per-file copy.
    assert [next(command[0] for command in commands if command[0] not in {'run', 'set-program'})
            for (_options, commands) in calls] == ['list-filesystems', 'mount-ro', 'mount-ro']
    for (options, commands) in calls:
        assert '--ro' in options or '-ra' in options, options
        assert '/dev/vda' in options
        names = [command[0] for command in commands]
        assert set(names) <= GUESTFISH_COMMANDS, names
        # Mounted read-only only, and unmounted again whenever something was mounted.
        assert all(name == 'mount-ro' for name in names if name.startswith('mount'))
        assert ('mount-ro' not in names) or names[-1] == 'umount-all'
