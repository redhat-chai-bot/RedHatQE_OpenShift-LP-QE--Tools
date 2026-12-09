'''
The components under test and how the offline suite reaches them.

reliability.py is imported from its file and its commands run in-process. The only child process the suite starts is
the local dump-header parser, through RunDumpParser: a fixed script, a working directory under the suite's temporary
base, arguments limited to paths inside it, a minimal environment, and a PATH holding only refusing stubs for cluster,
guest and network commands followed by links to the eight tools the parser needs.
'''
import contextlib
import functools
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from bsod_fixtures.isolation import (
    GUARD_STATE,
    ORIGINAL_POPEN,
    AllowProcess,
    ExternalAccessBlocked,
)

APP_DIR = Path(__file__).resolve().parents[3]
HOST_DIR = APP_DIR / 'src' / 'scripts' / 'host'
DATA_DIR = APP_DIR / 'src' / 'data'
SAMPLE_DIR = APP_DIR / 'test' / 'fixtures'
RELIABILITY_SCRIPT = HOST_DIR / 'reliability.py'
PARSER_SCRIPT = HOST_DIR / 'parse-dump-header.sh'
# Tools parse-dump-header.sh runs; links to exactly these form its PATH, after the refusing stubs.
PARSER_TOOLS = ('bash', 'python3', 'jq', 'find', 'sort', 'basename', 'dirname', 'sed')
# Commands that could reach a cluster, a guest or the network; a stub that records and refuses each one comes first.
BLOCKED_COMMANDS = (
    'oc', 'kubectl', 'virtctl', 'virsh', 'guestfish', 'ssh', 'scp', 'sftp',
    'curl', 'wget', 'nc', 'ncat', 'socat', 'pwsh', 'powershell',
)
PARSER_TIMEOUT = 60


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


def CheckParserArgs(workDir: Path, argList: list[str]) -> None:
    '''Raise ExternalAccessBlocked unless every argument is `--dir` or a path inside `workDir`.'''
    for item in argList:
        if item == '--dir':
            continue
        if item.startswith('-'):
            raise ExternalAccessBlocked(f'dump parser option not allowed: {item}')
        path = Path(item) if Path(item).is_absolute() else workDir / item
        if not path.resolve().is_relative_to(workDir):
            raise ExternalAccessBlocked(f'dump parser path outside the test directory: {item}')


def WriteBlockedStubs(stubDir: Path, blockedLog: Path) -> None:
    '''Write one stub per BLOCKED_COMMANDS entry that records its call in `blockedLog` and exits 97.'''
    stubDir.mkdir(exist_ok=True)
    for name in BLOCKED_COMMANDS:
        stub = stubDir / name
        stub.write_text(
            '#!/bin/sh\n'
            f'printf \'%s\\n\' "{name} $*" >> {shlex.quote(str(blockedLog))}\n'
            'exit 97\n',
            encoding='utf-8',
        )
        stub.chmod(0o755)


def RunDumpParser(workDir: Path, argList: list[str], codesFile: Path | None = None) -> tuple[int, dict | None, str]:
    '''
    Run src/scripts/host/parse-dump-header.sh on files inside `workDir` and return (exit status, parsed JSON report,
    stderr). Raises ExternalAccessBlocked outside an active suite guard, for a `workDir` outside the suite's temporary
    base, for an argument outside `workDir` (after resolving symlinks), or if the parser reached a blocked command.
    '''
    workDir = workDir.resolve()
    tempRoot = GUARD_STATE['tempRoot']
    if (not GUARD_STATE['isActive']) or (tempRoot is None) or (not workDir.is_relative_to(tempRoot)):
        raise ExternalAccessBlocked(f'dump parser working directory is not under the suite temporary base: {workDir}')
    CheckParserArgs(workDir, argList)
    if codesFile is not None:
        CheckParserArgs(workDir, [str(codesFile)])
    toolDir = workDir / 'tool-bin'
    toolDir.mkdir(exist_ok=True)
    for tool in PARSER_TOOLS:
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f'{tool} is not installed; the parser tests need it')
        if not (toolDir / tool).exists():
            (toolDir / tool).symlink_to(found)
    stubDir = workDir / 'blocked-bin'
    blockedLog = workDir / 'blocked.log'
    WriteBlockedStubs(stubDir, blockedLog)
    env = {
        'PATH': os.pathsep.join([str(stubDir), str(toolDir)]),
        'HOME': str(workDir),
        'TMPDIR': str(workDir),
        'LC_ALL': 'C.UTF-8',
        'KUBECONFIG': str(workDir / 'no-kubeconfig'),
    }
    if codesFile is not None:
        env['BSOD_DET__CODES__FILE'] = str(codesFile)
    argv = [str(toolDir / 'bash'), str(PARSER_SCRIPT), *argList]
    with AllowProcess(argv), ORIGINAL_POPEN(argv, cwd=workDir, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, text=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=PARSER_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
    if blockedLog.exists():
        raise ExternalAccessBlocked(f'dump parser ran a blocked command: {blockedLog.read_text(encoding="utf-8")}')
    return process.returncode, (json.loads(stdout) if stdout.strip() else None), stderr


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


@pytest.fixture
def fxtDumpParser(tmp_path):
    '''Callable(argList, codesFile=None) running the guarded dump-header parser on files under tmp_path.'''
    return functools.partial(RunDumpParser, tmp_path)
