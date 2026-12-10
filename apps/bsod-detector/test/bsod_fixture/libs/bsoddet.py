'''
BSOD Detector (BSODdet) fixture: one passive watch run of the pipeline against an explicitly authorized test VM.

`fxtBSODdet` gives a test a `BSODdet` object. Nothing runs when this module is imported, when tests are collected, or
when the fixture is set up or torn down. Only an explicit `fxtBSODdet.bsodDet.Watch()` call starts a process, and only
when the operator's opt-in (the BSOD_DET__FXT__WATCH_TARGET environment variable) names exactly the configured
`<namespace>/<vm>`. That process is always the fixed entry point src/scripts/bsod-pipeline/bsod-runner.sh with
`--mode watch`. The runner and its helpers then do the work as documented for the runner; the fixture adds no command,
option, credential, guest call or VM lifecycle action of its own.

Guide: apps/bsod-detector/test/bsod_fixture/README.md.
'''
import dataclasses
import json
import logging
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from bsod_fixture.libs.components import APP_DIR

logs = logging.getLogger(__name__)

# The only process the fixture starts, and its only arguments.
RUNNER_SCRIPT = APP_DIR / 'src' / 'scripts' / 'bsod-pipeline' / 'bsod-runner.sh'
RUNNER_ARGS = ('--mode', 'watch')
# The operator's opt-in: it must name exactly the `<namespace>/<vm>` a test watches.
WATCH_TARGET_ENV = 'BSOD_DET__FXT__WATCH_TARGET'
# Inherited variables with this prefix never reach the runner; only the settings below are passed.
RUNNER_ENV_PREFIX = 'BSOD_'
# Inherited variables that make bash run or change code when the runner or the watcher starts; never passed.
SHELL_STARTUP_ENV = frozenset({'BASH_ENV', 'ENV', 'SHELLOPTS', 'BASHOPTS'})
SHELL_FUNCTION_ENV_PREFIX = 'BASH_FUNC_'
# A Kubernetes DNS label, the form bsod-runner.sh requires for the namespace and the VM name.
DNS_LABEL_RE = re.compile(r'[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?')
# A recovery image pinned by digest, as bsod-runner.sh requires for BSOD_DET__RECOVERY__IMAGE.
DIGEST_PINNED_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/:-]*@sha256:[0-9a-fA-F]{64}')
MAX_ARMED_TIMEOUT_SEC = 86400
# Default extra wait after the armed deadline. The runner and the watcher bound their later steps (preflight 1800 s,
#   readiness 300 s, capture, VM stop, extraction 3600 s, archive check and summary 900 s each) well below this; only
#   the watcher's memory-dump download has no hard limit, so a slow one can outlast it.
RUNNER_OVERHEAD_SEC = 10800
MAX_TIMEOUT_SEC = MAX_ARMED_TIMEOUT_SEC + RUNNER_OVERHEAD_SEC
# After the fixture's wait expires it sends TERM to the runner, whose own handler stops preflight or the watcher, and
#   waits this long before it sends KILL. The watcher acts on TERM after its current step, the longest of which is the
#   offline extraction (BSOD_DET__TIMEOUT__RECOVERY, 3600 s, plus a 5 s kill grace).
TERMINATE_GRACE_SEC = 3900
# The summary is a few KB; a larger file is not read.
MAX_SUMMARY_BYTES = 16 * 1024 * 1024


class WatchRefused(Exception):
    '''Watch() did not start the runner: the opt-in, the target or a setting is missing or invalid.'''


@dataclasses.dataclass(frozen=True)
class CfgBSODdet:
    '''
    Fixture Configuration, set by indirect parametrization (a dict with these keys). Nothing is discovered: the target
    and the evidence directory must be given.
      - ns, vmName:     The target VM's namespace and name (Kubernetes DNS labels).
      - evidenceDir:    An existing, absolute, non-symlink, readable and writable evidence directory, a str or
                        Path (BSOD_DET__EVIDENCE__DIR).
      - armedTimeoutSec: The runner's watch deadline (BSOD_DET__ARMED__TIMEOUT), 1 to MAX_ARMED_TIMEOUT_SEC.
      - timeoutSec:     The fixture's own bound for the whole run, more than armedTimeoutSec and at most
                        MAX_TIMEOUT_SEC (default: armedTimeoutSec + RUNNER_OVERHEAD_SEC).
      - recoveryImage:  Optional digest-pinned recovery image (BSOD_DET__RECOVERY__IMAGE); empty: the runner's
                        default lookup.
    '''
    ns: str = ''
    vmName: str = ''
    evidenceDir: str | os.PathLike = ''
    armedTimeoutSec: int = 3600
    timeoutSec: int | None = None
    recoveryImage: str = ''


@dataclasses.dataclass(frozen=True)
class WatchResultBSODdet:
    '''
    The outcome of one Watch() call.
      - exitCode:   The runner's exit status (negative: ended by that signal).
      - isTimedOut: The fixture's bound expired, so it signalled the runner.
      - isKilled:   The runner outlasted TERMINATE_GRACE_SEC after TERM and was killed; its preflight or watcher may
                    still be running, until their own bounds.
      - runId:      This run's ID, from the run directory the runner created; None when it created none, or when
                    more than one directory matches.
      - outDir:     `<evidenceDir>/<runId>`, or None.
      - summary:    The parsed `evidence-summary.json` of this run, or None when absent or unreadable.
      - logPath:    The runner's combined output.
    '''
    exitCode: int
    isTimedOut: bool
    isKilled: bool
    runId: str | None
    outDir: Path | None
    summary: dict | None
    logPath: Path

    @property
    def isPassed(self) -> bool:
        '''The runner exited 0 within the bound and this run's summary reports ok.'''
        return (self.exitCode == 0 and not self.isTimedOut and isinstance(self.summary, dict)
                and self.summary.get('ok') is True and self.summary.get('runId') == self.runId)


def IsBoundedInt(value, maximum: int) -> bool:
    '''An int (not a bool) from 1 to `maximum`.'''
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= maximum


def CheckWatchCfg(cfg: CfgBSODdet, watchTarget: str) -> None:
    '''Raise WatchRefused unless the opt-in names this exact target and every setting is valid (reads only).'''
    if not watchTarget:
        raise WatchRefused(f'{WATCH_TARGET_ENV} is not set: watching is opt-in for one named <namespace>/<vm>')
    for (name, value) in (('ns', cfg.ns), ('vmName', cfg.vmName)):
        if not (isinstance(value, str) and DNS_LABEL_RE.fullmatch(value)):
            raise WatchRefused(f'{name} must be a Kubernetes DNS label (got: {value!r})')
    if watchTarget != f'{cfg.ns}/{cfg.vmName}':
        raise WatchRefused(f'{WATCH_TARGET_ENV} ({watchTarget!r}) does not name the target {cfg.ns}/{cfg.vmName}')
    if not IsBoundedInt(cfg.armedTimeoutSec, MAX_ARMED_TIMEOUT_SEC):
        raise WatchRefused(f'armedTimeoutSec must be an int from 1 to {MAX_ARMED_TIMEOUT_SEC} '
                           f'(got: {cfg.armedTimeoutSec!r})')
    if cfg.timeoutSec is not None and not (IsBoundedInt(cfg.timeoutSec, MAX_TIMEOUT_SEC)
                                           and cfg.timeoutSec > cfg.armedTimeoutSec):
        raise WatchRefused(f'timeoutSec must be an int above armedTimeoutSec ({cfg.armedTimeoutSec}) and at most '
                           f'{MAX_TIMEOUT_SEC} (got: {cfg.timeoutSec!r})')
    pathValue = os.fspath(cfg.evidenceDir) if isinstance(cfg.evidenceDir, (str, os.PathLike)) else None
    evidenceDir = Path(pathValue) if isinstance(pathValue, str) and pathValue else None
    if (evidenceDir is None or not evidenceDir.is_absolute() or evidenceDir.is_symlink() or not evidenceDir.is_dir()
            or not os.access(evidenceDir, os.R_OK | os.W_OK | os.X_OK)):
        raise WatchRefused(f'evidenceDir must be an existing, absolute, non-symlink, readable and writable directory '
                           f'(got: {cfg.evidenceDir!r})')
    if cfg.recoveryImage and not (isinstance(cfg.recoveryImage, str) and DIGEST_PINNED_RE.fullmatch(cfg.recoveryImage)):
        raise WatchRefused(f'recoveryImage must be digest-pinned (IMAGE[:TAG]@sha256:<64 hex digits>) or empty '
                           f'(got: {cfg.recoveryImage!r})')
    if not (RUNNER_SCRIPT.is_file() and os.access(RUNNER_SCRIPT, os.X_OK)):
        raise WatchRefused(f'the runner is missing or not executable: {RUNNER_SCRIPT}')


def RunnerEnv(cfg: CfgBSODdet) -> dict[str, str]:
    '''
    The inherited environment without any BSOD_* variable or bash startup setting (BASH_ENV, ENV, SHELLOPTS,
    BASHOPTS, exported functions), plus exactly the runner settings of `cfg`.
    '''
    env = {
        name: value for (name, value) in os.environ.items()
        if not (name.startswith((RUNNER_ENV_PREFIX, SHELL_FUNCTION_ENV_PREFIX)) or name in SHELL_STARTUP_ENV)
    }
    env.update({
        'BSOD_DET__NAMESPACE': cfg.ns,
        'BSOD_DET__VM__NAME': cfg.vmName,
        'BSOD_DET__ARMED__TIMEOUT': str(cfg.armedTimeoutSec),
        'BSOD_DET__EVIDENCE__DIR': str(Path(cfg.evidenceDir)),
    })
    if cfg.recoveryImage:
        env['BSOD_DET__RECOVERY__IMAGE'] = cfg.recoveryImage
    return env


def RunDirs(evidenceDir: Path, pid: int) -> set[str]:
    '''Names of the run directories in `evidenceDir` that the runner with process ID `pid` would create.'''
    runIdRe = re.compile(rf'[0-9]{{8}}T[0-9]{{6}}Z-watch-{pid}-[0-9]+')
    try:
        return {
            entry.name for entry in evidenceDir.iterdir()
            if runIdRe.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink()
        }
    except OSError:
        return set()


def ReadSummary(outDir: Path) -> dict | None:
    '''The parsed `evidence-summary.json` in `outDir`, or None when it is absent, a symlink, too large or not JSON.'''
    path = outDir / 'evidence-summary.json'
    try:
        # O_NOFOLLOW: a symlink is refused when it is opened, not only when it was checked.
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SUMMARY_BYTES:
                return None
            summary = json.loads(stream.read(MAX_SUMMARY_BYTES + 1).decode('utf-8'))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return summary if isinstance(summary, dict) else None


class BSODdet:
    '''Runs bsod-runner.sh in watch mode for the configured target, only when Watch() is called.'''

    def __init__(self, cfg: CfgBSODdet, logDir: Path, *, popen=None) -> None:
        '''
        :param cfg:     The Fixture Configuration.
        :param logDir:  Directory for the runner's output files (the fixture uses the test's `tmp_path`).
        :param popen:   Process factory; None uses subprocess.Popen at call time. The offline tests pass an inert
                        stand-in.
        '''
        self.cfg = cfg
        self.logDir = logDir
        self.popen = popen
        self.watchCount = 0

    def Watch(self, **cfgOverrides) -> WatchResultBSODdet:
        '''
        Check the opt-in, the target and the settings (`cfgOverrides` replace Fixture Configuration fields for this
        call), then run `bsod-runner.sh --mode watch` and block until it exits or `timeoutSec` expires.

        :raises WatchRefused: Before anything is started, when a check fails.
        :raises TypeError:    For an unknown configuration field.
        '''
        cfg = dataclasses.replace(self.cfg, **cfgOverrides)
        CheckWatchCfg(cfg, os.environ.get(WATCH_TARGET_ENV, ''))
        evidenceDir = Path(cfg.evidenceDir)
        timeoutSec = cfg.armedTimeoutSec + RUNNER_OVERHEAD_SEC if cfg.timeoutSec is None else cfg.timeoutSec
        self.watchCount += 1
        logPath = self.logDir / f'bsod-runner--{self.watchCount}.log'
        existingRunDirs = {entry.name for entry in evidenceDir.iterdir()}
        popen = self.popen or subprocess.Popen
        (isTimedOut, isKilled) = (False, False)
        with logPath.open('xb') as logFile:
            process = popen(
                [str(RUNNER_SCRIPT), *RUNNER_ARGS], stdin=subprocess.DEVNULL, stdout=logFile,
                stderr=subprocess.STDOUT, env=RunnerEnv(cfg), close_fds=True,
            )
            try:
                exitCode = process.wait(timeout=timeoutSec)
            except subprocess.TimeoutExpired:
                isTimedOut = True
                (exitCode, isKilled) = self.StopRunner(process)
            except BaseException:
                self.StopRunner(process)
                raise
        newRunDirs = RunDirs(evidenceDir, process.pid) - existingRunDirs
        runId = newRunDirs.pop() if len(newRunDirs) == 1 else None
        outDir = evidenceDir / runId if runId else None
        result = WatchResultBSODdet(
            exitCode=exitCode, isTimedOut=isTimedOut, isKilled=isKilled, runId=runId, outDir=outDir,
            summary=ReadSummary(outDir) if outDir else None, logPath=logPath,
        )
        logs.info('bsod-runner.sh exited (%s, timed out: %s, killed: %s); run %s, log %s', exitCode, isTimedOut,
                  isKilled, runId, logPath)
        return result

    @staticmethod
    def StopRunner(process) -> tuple[int, bool]:
        '''
        End the fixture's own runner process and return (exit status, whether it was killed): TERM (the runner's
        handler stops preflight or the watcher, which remove only their own temporary state), then KILL after
        TERMINATE_GRACE_SEC. A KILL can leave preflight or the watcher running until their own bounds. The VM and its
        disks are not touched.
        '''
        process.terminate()
        try:
            return (process.wait(timeout=TERMINATE_GRACE_SEC), False)
        except subprocess.TimeoutExpired:
            process.kill()
            return (process.wait(), True)


@dataclasses.dataclass(frozen=True)
class FxtObjBSODdet:
    '''
    Fixture Object.
      - cfg:        The Fixture Configuration.
      - bsodDet:    The `BSODdet` instance; call `bsodDet.Watch()` to run the pipeline.
    '''
    cfg: CfgBSODdet
    bsodDet: BSODdet


@pytest.fixture
def fxtBSODdet(request, tmp_path) -> FxtObjBSODdet:
    '''
    A `BSODdet` for one test, configured by indirect parametrization, for example:
        @pytest.mark.parametrize('fxtBSODdet', [{'ns': 'bsod-test', 'vmName': 'win-test-vm',
                                                 'evidenceDir': '/srv/bsod-evidence'}], indirect=True)
    See `CfgBSODdet` for the keys. Setup only builds the object, and there is no teardown: nothing is started,
    stopped, restored or deleted by the fixture itself.
    '''
    cfg = CfgBSODdet(**getattr(request, 'param', {}))
    return FxtObjBSODdet(cfg=cfg, bsodDet=BSODdet(cfg, logDir=tmp_path))
