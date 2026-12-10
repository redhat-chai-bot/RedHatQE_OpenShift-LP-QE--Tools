#!/usr/bin/env python3
'''
bridge--host-guest.py -- Drive a KubeVirt Windows guest through the
qemu-guest-agent.

Every agent command runs in the virt-launcher Pod's compute container as
    oc -n <ns> exec <virt-launcher-pod> -c compute -- \\
        virsh qemu-agent-command --timeout <s> <ns>_<vm> '<qmp-json>'
so no SSH, guest network access or guest credentials are needed; guest-exec
runs with the agent service's privileges (`nt authority\\system` on Windows).

USAGE
    bridge--host-guest.py -h | --help
        Print this text.
    bridge--host-guest.py ping
        Agent liveness check; prints the reply ({}).
    bridge--host-guest.py exec <program> [args...]
        Run, poll up to 600s for exit, relay output and exit code.
    bridge--host-guest.py put <localPath> <guestPath>
        Upload a file.
    bridge--host-guest.py psfile <local.ps1> [args...]
    bridge--host-guest.py psfile <local.ps1>
            [--companion <localPath> <guestPath>]... [-- args...]
        Upload a PowerShell script to C:\\Windows\\Temp and run it under
        the guest's configured execution policy (no override).

TARGET
    BSOD_DET__NS, BSOD_DET__VM__NAME, BSOD_DET__POD__NAME
        The actual target: its Namespace, VirtualMachine name and running
        virt-launcher Pod. Each must be set, non-empty and a lower-case
        Kubernetes (DNS-1123) name; nothing is discovered or looked up. The
        libvirt domain is always '<ns>_<vm>'.
    BSOD_DET__NAMESPACE
        Accepted in place of BSOD_DET__NS (preflight-rhov.sh exports this
        name and bsod-runner.sh reads it); if both are set they must match.
    BSOD_DET__DOMAIN__NAME
        Optional; if set and non-empty it must equal '<ns>_<vm>'.
    A missing, empty, malformed or inconsistent setting is reported as one
    `bridge--host-guest: <reason>` line (exit 1) before any `oc` call. The
    target is read once per run and reused for every agent command in it.

CALLERS
    bsod-watcher.sh runs this file for its arming and watch pings.
    preflight-rhov.sh runs this file for every guest call of a passive run
    (no --require-trigger and no BSOD_DET__GUEST_AGENT__BIN): the agent
    ping, the crash-settings validation and its fixed read-only checks. It
    runs guest-agent.py for every call of a --require-trigger run, and the
    file BSOD_DET__GUEST_AGENT__BIN names for every call when it is set.
    guest-agent.py stays next to this file: preflight-rhov.sh requires it
    in its helper check except in such a passive run, and
    bsod-pipeline/bsod-runner.sh runs it for its intentional-mode guest
    commands. The runner reads BSOD_DET__GUEST_AGENT__BIN too, so an
    intentional run must not point it at this file, which has no crash
    launcher. Unlike guest-agent.py, psfile adds no execution-policy
    override: a guest policy that blocks the script fails psfile with
    PowerShell's exit code, while the bridge's own errors carry the
    `bridge--host-guest:` prefix.

EXIT STATUS
    The exec and psfile subcommands exit with the low 8 bits of the guest
    exit code (256 becomes 0). Otherwise: 0 success (and -h), 1 error
    (target setting, local file, agent or transport failure, or an agent
    reply without the expected fields, reported as
    `bridge--host-guest: <reason>`), 2 usage or unknown command (reported
    before the TARGET settings are read), 124 not exited in time, 125 no
    exit code.
'''
import base64
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Optional

# Longest error reason Main() reports, in characters.
errorLimit = 500


def Log(message: str) -> None:
    '''Write one diagnostic line to STDERR, keeping STDOUT for results.'''
    # STDERR is line-buffered on Python 3.9+, so the line is not held back.
    print(message, file=sys.stderr)


class TargetError(ValueError):
    '''A missing, empty, malformed or inconsistent TARGET setting.'''


def ReadTargetSetting(*keys: str) -> str:
    '''
    Return the value of the first of the environment `keys` (the rest are
    accepted aliases).

    Raises TargetError if none of the keys is set, a set one is empty, or
    set ones differ.
    '''
    found = {key: os.environ[key] for key in keys if (key in os.environ)}
    if not found:
        raise TargetError(f'{" or ".join(keys)} is not set.')
    for (key, value) in found.items():
        if not value:
            raise TargetError(f'{key} is empty.')
    if (len(set(found.values())) > 1):
        raise TargetError(f'{" and ".join(found)} differ.')
    return next(iter(found.values()))


def CheckTargetName(value: str, label: str, isDNSlabel: bool = False) -> str:
    '''
    Return `value` if it is a lower-case DNS-1123 subdomain (at most 253
    characters) or, with `isDNSlabel`, label (at most 63); raise TargetError
    naming `label` otherwise.

    Such a name has no '_', so the '<ns>_<vm>' domain stays unambiguous, and
    cannot start with '-', so `oc` never reads it as an option.
    '''
    dnsLabel = '[a-z0-9]([-a-z0-9]*[a-z0-9])?'
    (pattern, maxLength) = (
        (dnsLabel, 63) if isDNSlabel else (rf'{dnsLabel}(\.{dnsLabel})*', 253)
    )
    if ((len(value) > maxLength) or (re.fullmatch(pattern, value) is None)):
        raise TargetError(f'The {label} {value!r} is not a Kubernetes name.')
    return value


def ExitedResult(
    pid: int,
    status: dict[str, Any],
) -> dict[str, Any]:
    '''
    Convert an exited guest-exec-status reply into
    {pid, exitcode, stdout, stderr}; undecodable bytes are replaced.
    '''
    (stdout, stderr) = (
        base64.b64decode(status.get(key, '')).decode('utf-8', 'replace')
        for key in ('out-data', 'err-data')
    )
    return {
        'pid': pid,
        'exitcode': status.get('exitcode'),
        'stdout': stdout,
        'stderr': stderr,
    }


class GuestAgent:
    '''
    The `qemu-guest-agent` client for one guest.

    The target is fixed at construction and kept on this instance only;
    create a new instance to address a different guest.
    '''

    def __init__(
        self,
        ns: Optional[str] = None,
        vmName: Optional[str] = None,
        podName: Optional[str] = None,
    ) -> None:
        '''
        Take the whole target from the three arguments, or, when none is
        given, from the BSOD_DET__* keys in `os.environ`, read here (see
        TARGET in the module docstring); derive the libvirt domain
        '<ns>_<vm>'.

        Raises TargetError if only some arguments are given or for the first
        missing, empty, malformed or inconsistent field. Arguments never mix
        with the environment, whose BSOD_DET__DOMAIN__NAME then describes
        some other target and is not checked.
        '''
        arguments = (ns, vmName, podName)
        if (any(arguments) and not all(arguments)):
            raise TargetError(
                'Give all of the Namespace, VM name and virt-launcher Pod '
                'name, or none of them.'
            )
        if all(arguments):
            callerDomain = ''
        else:
            ns = ReadTargetSetting('BSOD_DET__NS', 'BSOD_DET__NAMESPACE')
            vmName = ReadTargetSetting('BSOD_DET__VM__NAME')
            podName = ReadTargetSetting('BSOD_DET__POD__NAME')
            callerDomain = os.environ.get('BSOD_DET__DOMAIN__NAME', '')
        self.ns = CheckTargetName(ns, 'Namespace', isDNSlabel=True)
        self.vmName = CheckTargetName(vmName, 'VM name')
        self.podName = CheckTargetName(podName, 'virt-launcher Pod name')
        self.domain = f'{self.ns}_{self.vmName}'
        if (callerDomain and (callerDomain != self.domain)):
            raise TargetError(
                f'BSOD_DET__DOMAIN__NAME {callerDomain!r} is not the target '
                f'domain {self.domain!r}.'
            )

    def SendCommand(
        self,
        qmpCommand: dict[str, Any],
        timeout: int = 300,
    ) -> Any:
        '''
        Send one QMP command and return the reply's `return` payload.

        The `timeout` bounds the virsh wait (the subprocess gets 5s more).
        Raises RuntimeError on a transport or virsh failure, non-JSON output,
        or a JSON object without `return`.
        '''
        processTimeout = timeout + 5
        try:
            completed = subprocess.run(
                [
                    'oc', '-n', self.ns,
                    'exec', self.podName, '-c', 'compute', '--',
                    'virsh', 'qemu-agent-command', '--timeout', str(timeout),
                    self.domain, json.dumps(qmpCommand),
                ],
                capture_output=True,
                timeout=processTimeout,
                check=False,
                text=True,
            )
        except subprocess.TimeoutExpired as err:
            # The exception text repeats the whole argv (up to 85 KiB).
            raise RuntimeError(
                f'The `oc exec` of {qmpCommand["execute"]} timed out after '
                f'{processTimeout}s.'
            ) from err
        except Exception as err:
            raise RuntimeError(f'The `oc exec` failed: {err}') from err
        if completed.returncode:
            failure = (
                completed.stderr.strip() or
                completed.stdout.strip() or
                'unknown error'
            )
            raise RuntimeError(
                f'The `virsh` failed (timeout={timeout}): {failure}'
            )
        try: return json.loads(completed.stdout)['return']
        except (json.JSONDecodeError, KeyError) as err:
            raise RuntimeError(
                f'Invalid response from `virsh`: {completed.stdout}: {err}'
            ) from err

    def LaunchProgram(self, path: str, args: list[str], timeout: int) -> int:
        '''
        Start a guest program with captured output; return its guest PID.

        Raises RuntimeError if the reply has no integer `pid`.
        '''
        arguments = {'path': path, 'arg': args, 'capture-output': True}
        launched = self.SendCommand(
            {'execute': 'guest-exec', 'arguments': arguments},
            timeout=timeout,
        )
        pid = launched.get('pid') if isinstance(launched, dict) else None
        if ((not isinstance(pid, int)) or isinstance(pid, bool)):
            raise RuntimeError(
                f'The `guest-exec` reply has no pid: {launched}'
            )
        return pid

    def GetExecStatus(self, pid: int, timeout: int) -> dict[str, Any]:
        '''
        Return the guest-exec-status reply for a guest PID; raise
        RuntimeError if it is not a JSON object.
        '''
        status = self.SendCommand(
            {'execute': 'guest-exec-status', 'arguments': {'pid': pid}},
            timeout=timeout,
        )
        if not isinstance(status, dict):
            raise RuntimeError(
                f'The `guest-exec-status` reply is not an object: {status}'
            )
        return status

    def GuestExec(
        self,
        path: str,
        args: list[str],
        pollTimeout: int = 600,
    ) -> dict[str, Any]:
        '''
        Run a guest program and poll for up to `pollTimeout` seconds until it
        exits.

        Returns ExitedResult() or a {'pid', 'timeout': True, 'message'}
        record. Status-poll errors are retried every 3s until 10s or less of
        the window remain, then raised as RuntimeError. A launch failure is
        raised immediately.
        '''
        pid = self.LaunchProgram(path, args, timeout=300)
        deadline = time.monotonic() + pollTimeout
        while (time.monotonic() < deadline):
            try:
                status = self.GetExecStatus(pid, timeout=300)
                if status.get('exited'):
                    return ExitedResult(pid, status)
            except RuntimeError as err:
                if ((deadline - time.monotonic()) <= 10):
                    raise RuntimeError(
                        'The `guest-exec` timed out waiting for '
                        f'pid {pid}: {err}'
                    ) from err
            time.sleep(3)
        return {
            'pid': pid,
            'timeout': True,
            'message': f'Waited {pollTimeout}s without exit.',
        }

    def GuestPut(self, localPath: str, guestPath: str) -> int:
        '''
        Upload a local file to `guestPath` in 64 KiB chunks; return its size.

        The local file is read before any agent call, and closing the guest
        handle is always attempted. The `count` that guest-file-write reports
        is not checked.
        '''
        with open(localPath, 'rb') as localFile:
            fileData = localFile.read()
        fileSize = len(fileData)
        # About 85 KiB of base64 keeps each `oc exec` argument under Linux's
        # 128 KiB per-argument limit.
        chunkSize = 64 * 1024
        mebibyte = 1024 * 1024
        progressStep = 50 * mebibyte
        handle = self.SendCommand(
            {
                'execute': 'guest-file-open',
                'arguments': {'path': guestPath, 'mode': 'wb'},
            },
            timeout=300,
        )
        try:
            for offset in range(0, fileSize, chunkSize):
                chunk = fileData[offset:(offset + chunkSize)]
                self.SendCommand(
                    {
                        'execute': 'guest-file-write',
                        'arguments': {
                            'handle': handle,
                            'buf-b64': base64.b64encode(chunk).decode(),
                        },
                    },
                    timeout=600,
                )
                uploadedSize = offset + chunkSize
                if ((uploadedSize // progressStep) > (offset // progressStep)):
                    Log(f'  Uploaded {(uploadedSize // mebibyte)} MB...')
        finally:
            self.SendCommand(
                {
                    'execute': 'guest-file-close',
                    'arguments': {'handle': handle},
                },
                timeout=300,
            )
        fileMiB = fileSize // mebibyte
        Log(f'Wrote {fileSize} bytes -> {guestPath} ({fileMiB} MB).')
        return fileSize


def PrintExecResult(result: dict[str, Any]) -> int:
    '''
    Relay a guest command's output; return its exit code, 124 on timeout or
    125 without an exit code.

    The process exit status keeps only the low 8 bits of the returned code.
    '''
    for (stream, key) in ((sys.stdout, 'stdout'), (sys.stderr, 'stderr')):
        if result.get(key): print(result[key].removesuffix('\n'), file=stream)
    if result.get('timeout'):
        Log(result['message'])
        return 124
    exitCode = result.get('exitcode')
    if (exitCode is None):
        Log('Guest command did not report an exit code.')
        return 125
    return int(exitCode)


def ParsePSfileArgs(
    arguments: list[str],
) -> tuple[list[tuple[str, str]], list[str]]:
    '''
    Split psfile arguments into (companion uploads, script arguments).

    Without a leading `--companion` or `--` every argument belongs to the
    script; otherwise `--companion <localPath> <guestPath>` entries repeat
    until `--`. Raises ValueError on a malformed companion entry.
    '''
    if (arguments and (arguments[0] not in {'--companion', '--'})):
        return ([], arguments)
    companions: list[tuple[str, str]] = []
    remaining = arguments
    while remaining:
        if (remaining[0] == '--'): return (companions, remaining[1:])
        if ((remaining[0] != '--companion') or (len(remaining) < 3)):
            raise ValueError(
                'The `psfile` expects --companion <local> <guest-path> '
                'entries followed by -- and PowerShell args.'
            )
        companions.append((remaining[1], remaining[2]))
        remaining = remaining[3:]
    return (companions, [])


def RunSubCmd(
    guestAgent: GuestAgent,
    argv: list[str],
    psfileArgs: tuple[list[tuple[str, str]], list[str]],
) -> int:
    '''
    Run the already validated subcommand `argv[1]` against `guestAgent` and
    return its exit status; `psfileArgs` is ParsePSfileArgs() of a psfile's
    arguments.
    '''
    subCmd = argv[1]
    if (subCmd == 'ping'):
        pingCommand = {'execute': 'guest-ping'}
        print(guestAgent.SendCommand(pingCommand, timeout=10))
        return 0
    if (subCmd == 'exec'):
        return PrintExecResult(guestAgent.GuestExec(argv[2], argv[3:]))
    if (subCmd == 'put'):
        fileSize = guestAgent.GuestPut(argv[2], argv[3])
        print(f'Wrote {fileSize} bytes: {argv[3]}')
        return 0
    if (subCmd == 'psfile'):
        # The script goes to the Windows system temporary directory, which
        #   always exists.
        localPath = argv[2]
        scriptName = localPath.replace('\\', '/').split('/')[-1]
        guestPath = 'C:\\Windows\\Temp\\' + scriptName
        (companions, psArgs) = psfileArgs
        uploads = [(localPath, guestPath), *companions]
        for (uploadLocal, uploadGuest) in uploads:
            uploadSize = guestAgent.GuestPut(uploadLocal, uploadGuest)
            Log(f'Uploaded {uploadSize} bytes: {uploadGuest}')
        # No -ExecutionPolicy: the guest's configured policy applies, and a
        #   script it blocks fails like any other guest command.
        psCommand = ['-NoProfile', '-File', guestPath, *psArgs]
        return PrintExecResult(
            guestAgent.GuestExec('powershell.exe', psCommand)
        )
    raise ValueError(f'Unsupported subcommand: {subCmd}')


def Main(argv: list[str]) -> int:
    '''
    Run one subcommand and return its exit status (see EXIT STATUS in the
    module docstring).

    The `argv` includes the program name. Help, usage errors, unknown
    commands and malformed psfile companions return before the TARGET
    settings are read and before any `oc` call. Each call builds its own
    GuestAgent, so no target state outlives the call. A TargetError, an agent
    or transport RuntimeError, a local file OSError and any other ValueError
    are reported as one `bridge--host-guest: <reason>` line (whitespace
    collapsed, at most errorLimit characters) and return 1; other exceptions
    propagate.
    '''
    if (len(argv) < 2):
        print(__doc__)
        return 2
    subCmd = argv[1]
    if (subCmd in {'-h', '--help'}):
        print(__doc__)
        return 0
    # subCmd -> (argCount, argText) for every supported subcommand.
    requiredArgs = {
        'ping': (0, ''),
        'exec': (1, 'a program'),
        'put': (2, 'a local path and a guest path'),
        'psfile': (1, 'a local PowerShell file'),
    }
    if (subCmd not in requiredArgs):
        Log(f'Unknown cmd: {subCmd}')
        return 2
    (argCount, argText) = requiredArgs[subCmd]
    if (len(argv) < (2 + argCount)):
        Log(f'The `{subCmd}` requires {argText}.')
        return 2
    psfileArgs: tuple[list[tuple[str, str]], list[str]] = ([], [])
    if (subCmd == 'psfile'):
        try: psfileArgs = ParsePSfileArgs(argv[3:])
        except ValueError as err:
            Log(str(err))
            return 2
    try:
        return RunSubCmd(GuestAgent(), argv, psfileArgs)
    except (RuntimeError, OSError, ValueError) as err:
        # TargetError is a ValueError. One line, at most errorLimit
        #   characters, even for multi-line or very long `oc`/`virsh` output.
        reason = ' '.join(str(err).split())
        if (len(reason) > errorLimit):
            reason = reason[:(errorLimit - 3)] + '...'
        Log(f'bridge--host-guest: {reason}')
        return 1


if (__name__ == '__main__'):
    sys.exit(Main(sys.argv))
