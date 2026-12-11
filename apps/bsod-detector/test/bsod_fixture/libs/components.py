'''
The component under test and how the offline suite reaches it.

reliability.py is imported from its file and its commands run in-process; the suite starts no child process.
'''
import contextlib
import functools
import importlib.util
import io
import json
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[3]
REPO_DIR = APP_DIR.parents[1]
HOST_DIR = APP_DIR / 'src' / 'scripts' / 'host'
GUEST_DIR = APP_DIR / 'src' / 'scripts' / 'guest'
DATA_DIR = APP_DIR / 'src' / 'data'
SAMPLE_DIR = APP_DIR / 'test' / 'fixtures'
RELIABILITY_SCRIPT = HOST_DIR / 'reliability.py'


def LoadModule(path: Path, name: str):
    '''Import the Python file at `path` as a fresh module named `name`.'''
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def RunReliability(module, argList: list[str]) -> tuple[int, dict | None]:
    '''
    Run one reliability.py command in-process, as its CLI would (BuildParser, then the command function), and
    return (exit status, parsed JSON output). The commands print one JSON object and raise SystemExit.
    '''
    args = module.BuildParser().parse_args(argList)
    stdout = io.StringIO()
    exitCode = 0
    with contextlib.redirect_stdout(stdout):
        try:
            args.func(args)
        except SystemExit as exitRequest:
            exitCode = exitRequest.code or 0
    output = stdout.getvalue().strip()
    return exitCode, (json.loads(output) if output else None)


@pytest.fixture(scope='module')
def fxtReliability(fxtOfflineModuleGuard):
    '''src/scripts/host/reliability.py imported as a module, under the module guard (nothing runs at import).'''
    return LoadModule(RELIABILITY_SCRIPT, 'bsod_detector_reliability')


@pytest.fixture
def fxtRunReliability(fxtReliability):
    '''Callable(argList) -> (exit status, JSON output) running one reliability.py command in-process.'''
    return functools.partial(RunReliability, fxtReliability)


@pytest.fixture
def fxtSampleFile():
    '''Callable(name) -> path of a read-only sample input in test/fixtures (shared with the Bats suites).'''
    def SampleFile(name: str) -> Path:
        path = SAMPLE_DIR / name
        assert path.is_file(), f'missing sample input {path}'
        return path
    return SampleFile
