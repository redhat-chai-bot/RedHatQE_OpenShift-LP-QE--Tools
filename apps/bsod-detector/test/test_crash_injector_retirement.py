#!/usr/bin/env python3
'''Static contract: the legacy crash-injector is retired.

The legacy ``src/scripts/crash-injector/`` directory, its README and its trigger
script were removed. These tests only read this application's file tree and
file contents; they run no script and touch no cluster, VM or network.

Asserted behavior:

* the legacy directory and both of its files are absent;
* no file of this application, other than Markdown documentation and this
  module, names the retired directory or trigger script, so no script, test or
  data file still depends on them;
* ``test/run-tests.sh`` lists only test files that exist, and lists every
  Python test module in ``test/``, so the suite keeps no stale entry and runs
  these checks.

Run from the repository root with either runner::

    python3 -m unittest -v apps/bsod-detector/test/test_crash_injector_retirement.py
    python3 -m pytest -q apps/bsod-detector/test/test_crash_injector_retirement.py

Limits: Markdown is skipped because the documentation that still describes the
legacy script is updated separately. The scan covers this application only and
skips the git-ignored runtime and cache directories. A reference that builds a
retired name from separate pieces at run time is not caught.
'''

import re
import unittest
from pathlib import Path


appDir = Path(__file__).resolve().parents[1]
testDir = appDir / 'test'
legacyDir = appDir / 'src' / 'scripts' / 'crash-injector'
legacyTrigger = legacyDir / 'trigger-bsod-intentional.sh'
legacyFiles = (legacyDir / 'README.md', legacyTrigger)
retiredNames = (legacyDir.name, legacyTrigger.stem)
skippedDirNames = frozenset(('__pycache__', '.pytest_cache', 'output', 'evidence'))
skippedSuffixes = frozenset(('.md',))
runTestsScript = testDir / 'run-tests.sh'
listedTestPattern = re.compile(r'"\$\{testDir\}/([^"/]+)"')


def ScannedFiles():
    thisFile = Path(__file__).resolve()
    for path in sorted(appDir.rglob('*')):
        relParts = path.relative_to(appDir).parts
        if skippedDirNames.intersection(relParts[:-1]) or path.suffix in skippedSuffixes:
            continue
        if path.is_file() and path != thisFile:
            yield path


def ListedTestFiles():
    return listedTestPattern.findall(runTestsScript.read_text(encoding='utf-8'))


class CrashInjectorRetirementTests(unittest.TestCase):
    def test_CrashInjector_LegacyPathsAreAbsent(self):
        for path in (legacyDir, *legacyFiles):
            with self.subTest(path=str(path.relative_to(appDir))):
                self.assertFalse(path.exists(), 'retired legacy path is present')

    def test_ActiveFiles_DoNotReferenceRetiredPaths(self):
        referencing = {name: [] for name in retiredNames}
        scannedCount = 0
        for path in ScannedFiles():
            scannedCount += 1
            data = path.read_bytes()
            for name in retiredNames:
                if name.encode('utf-8') in data:
                    referencing[name].append(str(path.relative_to(appDir)))
        self.assertGreater(scannedCount, 0, 'the scan found no files')
        for name in retiredNames:
            with self.subTest(name=name):
                self.assertEqual(referencing[name], [], f'files still reference the retired {name}')


class RunTestsSuiteListTests(unittest.TestCase):
    def test_RunTests_ListsOnlyExistingTestFiles(self):
        listed = ListedTestFiles()
        self.assertTrue(listed, f'no test files found in {runTestsScript.name}')
        for name in listed:
            with self.subTest(name=name):
                self.assertTrue((testDir / name).is_file(), f'{runTestsScript.name} lists a missing test file')

    def test_RunTests_ListsEveryPythonTestModule(self):
        listed = set(ListedTestFiles())
        unlisted = [path.name for path in sorted(testDir.glob('test_*.py')) if path.name not in listed]
        self.assertEqual(unlisted, [], f'Python test modules missing from {runTestsScript.name}')


if __name__ == '__main__':
    unittest.main()
