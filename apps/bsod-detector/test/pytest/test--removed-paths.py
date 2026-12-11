'''
Cleanup invariants of merged base pull requests, checked against the working tree (read-only): what they removed stays
removed, and no current script, test or data file refers to it. Earlier entries in .AI_HISTORY.md and the guest and
data READMEs' historical notes may still name these paths; only code, tests and data are scanned.
'''
import pytest

from bsod_fixture.libs import GUARD_FIXTURES
from bsod_fixture.libs.components import APP_DIR, REPO_DIR

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

# Removed by each pull request: (pull request, repository-relative path). For #19, its 58 removed files lie under the
#   two listed directories.
REMOVED_PATHS = (
    ('#19', 'apps/bsod-detector/archieve'),
    ('#19', 'image/container/bsod-detector'),
    ('#2', 'apps/bsod-detector/src/scripts/host/extract-crash-info.sh'),
    ('#3', 'apps/bsod-detector/test/fixtures/guestfs-pod-template.yaml'),
    ('#3', 'apps/bsod-detector/test/fixtures/guestfs-resource-override.yaml'),
    ('#60, #10', 'apps/bsod-detector/src/scripts/guest/golden-image-pre-reboot.ps1'),
    ('#60, #10', 'apps/bsod-detector/src/scripts/guest/golden-image-post-reboot.ps1'),
)
# What a reference to a removed path looks like in a current file.
REMOVED_NAMES = ('archieve/', 'image/container/bsod-detector', 'extract-crash-info.sh', 'guestfs-pod-template.yaml',
                 'guestfs-resource-override.yaml', 'golden-image-pre-reboot.ps1', 'golden-image-post-reboot.ps1')
CODE_SUFFIXES = frozenset({'.sh', '.bash', '.bats', '.py', '.ps1', '.json', '.yaml', '.yml'})


@pytest.mark.parametrize(('pullRequest', 'path'), REMOVED_PATHS, ids=[path for (_pr, path) in REMOVED_PATHS])
def test_RemovedPath_StaysRemoved(pullRequest, path):
    target = REPO_DIR / path
    assert not target.exists() and not target.is_symlink(), f'{path}, removed by {pullRequest}, is back'


def test_RemovedPath_IsNotReferencedByCurrentCodeTestsOrData():
    thisFile = __file__.rsplit('/', 1)[-1]
    references = sorted(
        f'{path.relative_to(APP_DIR)}: {name}'
        for path in APP_DIR.rglob('*')
        if path.is_file() and not path.is_symlink() and path.suffix in CODE_SUFFIXES and path.name != thisFile
        for name in REMOVED_NAMES if name in path.read_text(encoding='utf-8', errors='replace')
    )
    assert references == []
