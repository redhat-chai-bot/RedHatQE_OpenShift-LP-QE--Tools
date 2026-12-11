'''
configure--OS.ps1, the golden-image entry point of merged pull requests #60 and #10, read as text only: nothing here
runs PowerShell. Its CrashControl values, page-file rule and documented interface must agree with crash-control.json,
which the read-only validate-crash-settings.ps1 and preflight enforce, so a golden image it prepares passes preflight.
'''
import json
import re

import pytest

from bsod_fixture.libs import GUARD_FIXTURES
from bsod_fixture.libs.components import DATA_DIR, GUEST_DIR

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

CONFIGURE_SCRIPT = GUEST_DIR / 'configure--OS.ps1'
VALIDATOR_SCRIPT = GUEST_DIR / 'validate-crash-settings.ps1'
GUEST_README = GUEST_DIR / 'README.md'
CRASH_CONTROL = DATA_DIR / 'crash-control.json'
# The page-file size rule both guest scripts implement: physical RAM plus 257 MB, rounded to whole MB.
PAGE_FILE_RULE_RE = re.compile(r'\[math\]::Round\(\(?\(\$memoryBytes \+ 257MB\) / 1MB\)?, 0\)')


@pytest.fixture(scope='module')
def fxtGuestSources() -> dict:
    '''The two guest scripts and the guest README as text, and crash-control.json parsed; all read-only.'''
    return {
        'configure': CONFIGURE_SCRIPT.read_text(encoding='utf-8'),
        'validator': VALIDATOR_SCRIPT.read_text(encoding='utf-8'),
        'readme': GUEST_README.read_text(encoding='utf-8'),
        'control': json.loads(CRASH_CONTROL.read_text(encoding='utf-8')),
    }


def CrashSettings(script: str) -> dict[str, tuple[int | str, str]]:
    '''The `$crashSettings` table of configure--OS.ps1: value name -> (value, registry type).'''
    block = re.search(r'^ *\$crashSettings = @\{\n(.*?)^ *\}\n', script, re.MULTILINE | re.DOTALL)
    assert block, 'no $crashSettings table in configure--OS.ps1'
    text = ' '.join(block.group(1).split())
    entries = re.findall(r"(\w+) = @\( ?([0-9]+|'[^']*'), '(\w+)' ?\)", text)
    assert entries and len(entries) == text.count('@('), f'unexpected $crashSettings entries: {text}'
    return {
        name: ((value.strip("'") if value.startswith("'") else int(value)), kind) for (name, value, kind) in entries
    }


def ConcatenatedString(script: str, variable: str) -> str:
    '''The value of `$variable = ('part' + 'part' ...)` in a PowerShell script.'''
    match = re.search(rf'\${variable} = \(\s*((?:\'[^\']*\'\s*\+?\s*)+)\)', script)
    assert match, f'no ${variable} in the script'
    return ''.join(re.findall(r"'([^']*)'", match.group(1)))


def test_ConfigureOs_SetsExactlyTheRecommendedCrashControlValues(fxtGuestSources):
    control = fxtGuestSources['control']
    settings = CrashSettings(fxtGuestSources['configure'])
    recommended = control['recommended']
    assert {name: value for (name, (value, _kind)) in settings.items()} == recommended['values']
    # The dump type it sets is the recommended one, so validate-crash-settings.ps1 compares against the same value.
    dumpType = control['crashDumpTypes'][recommended['crashDumpType']]
    assert settings['CrashDumpEnabled'][0] == dumpType['CrashDumpEnabled']
    # Registry types as the validator derives them: a string is ExpandString, a number DWord.
    assert "if ($value -is [string]) { 'ExpandString' } else { 'DWord' }" in fxtGuestSources['validator']
    assert {name: kind for (name, (_value, kind)) in settings.items()} == {
        name: ('ExpandString' if isinstance(value, str) else 'DWord') for (name, value) in recommended['values'].items()
    }


def test_ConfigureOs_UsesTheRegistryKeysAndPageFileRuleOfCrashControl(fxtGuestSources):
    (configure, validator, control) = (fxtGuestSources['configure'], fxtGuestSources['validator'],
                                       fxtGuestSources['control'])
    assert f"$cc = '{control['registryPath']}'" in configure
    assert ConcatenatedString(configure, 'mmKey') == control['pageFile']['path']
    assert f"GetValue('{control['pageFile']['value']}'" in configure
    assert f"-Name '{control['pageFile']['value']}'" in configure
    # The validator reads the same keys from crash-control.json and sizes the page file by the same rule.
    assert '$cfg.registryPath' in validator and '$cfg.pageFile.path $cfg.pageFile.value' in validator
    assert PAGE_FILE_RULE_RE.search(configure) and PAGE_FILE_RULE_RE.search(validator)
    assert 'RAM plus 257 MB' in control['pageFile']['notes']


def test_ConfigureOs_RemovesEveryValueCrashControlRequiresAbsent(fxtGuestSources):
    absentValues = fxtGuestSources['control']['recommended']['absentValues']
    assert absentValues
    for name in absentValues:
        assert re.search(rf'Remove-ItemProperty `\s+-Path \$cc `\s+-Name {name} `', fxtGuestSources['configure']), name


def test_ConfigureOs_ExposesTheDocumentedTaskBitsAndResult(fxtGuestSources):
    (configure, readme) = (fxtGuestSources['configure'], fxtGuestSources['readme'])
    assert 'param([int]$task = 0x00)' in configure
    assert '$wantDrivers =  ($task -band 0x01) -ne 0' in configure
    assert '$wantAgent   =  ($task -band 0x02) -ne 0' in configure
    assert '`-task` is an integer bit map (default `0x00`)' in readme
    assert re.search(r'^\| `0x01` +\| Install the `viostor`', readme, re.MULTILINE)
    assert re.search(r'^\| `0x02` +\| Install `guest-agent', readme, re.MULTILINE)
    # One JSON result line with the documented fields, and exit status 1 when a step failed.
    result = re.search(r'Write-Host \(@\{\n(.*?)\n\s*\} \| ConvertTo-Json -Compress\)', configure, re.DOTALL)
    assert result and re.findall(r'^\s*(\w+)\s+=', result.group(1), re.MULTILINE) == ['success', 'needReboot', 'note']
    assert configure.rstrip().endswith('if (-not $success) {exit 1}')
    for field in ('success', 'needReboot', 'note'):
        assert re.search(rf'^\| `{field}` +\|', readme, re.MULTILINE), field


def test_ConfigureOs_NeverRestartsWindows(fxtGuestSources):
    # needReboot only reports a needed restart; the operator restarts and runs the script again.
    assert 'The script never restarts Windows.' in fxtGuestSources['readme']
    restartRe = re.compile(r'Restart-Computer|Stop-Computer|shutdown(\.exe)?\s', re.IGNORECASE)
    assert not restartRe.search(fxtGuestSources['configure'])
