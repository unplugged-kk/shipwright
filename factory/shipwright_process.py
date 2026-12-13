# SPDX-License-Identifier: Apache-2.0
"""Local process identity and conservative Pi cancellation, not test containment."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def launch(argv, cwd, env, stdout, stderr):
    return subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=stdout,
                            stderr=stderr, start_new_session=True)


def _read_identity(pid):
    try:
        stat = Path(f'/proc/{pid}/stat').read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return None  # A process disappeared after scandir.
    try:
        # comm may contain non-UTF-8 bytes, spaces and right parentheses.
        fields = stat.rsplit(b')', 1)[1].split()
        return (int(fields[19]), int(fields[2]), int(fields[3]), int(fields[1]), fields[0].decode('ascii'))
    except (IndexError, ValueError) as exc:
        raise OSError(f'incomplete process identity for {pid}') from exc


def identity(pid):
    """Linux /proc start time, process group, session, parent, and state."""
    if sys.platform != 'linux':
        return None
    try:
        return _read_identity(pid)
    except OSError:
        return None


def members(pid):
    """Processes still attributable to the launch: session, group and descendants."""
    # shortcut: /proc sees attributable descendants, require a delegated cgroup before allowing daemonizing harnesses.
    rows = {}
    with os.scandir('/proc') as entries:
        for entry in entries:
            if not entry.name.isascii() or not entry.name.isdecimal():
                continue
            if len(rows) >= 32_768:
                raise OSError('process snapshot exceeded limit')
            number = int(entry.name)
            info = _read_identity(number)
            if info is not None:
                rows[number] = info
    linked = {pid}
    # Children inherit the launch session unless they call setsid, so session
    # membership catches a descendant that also changed process group.
    linked |= {number for number, info in rows.items() if info[2] == pid}
    # A bounded ancestry walk also finds descendants which changed process groups.
    for _ in range(64):
        children = {number for number, info in rows.items() if info[2] == pid or info[3] in linked}
        if children <= linked:
            return {number: rows[number][0] for number in linked - {pid} if number in rows}
        linked |= children
    raise OSError('process ancestry exceeded limit')


def still_running(number, start):
    """A watched identity is still the same live (non-zombie) process."""
    current = identity(number)
    return current is not None and current[0] == start and current[4] != 'Z'


def quiescent(pid, watched, settle=0.05):
    """Two consecutive scans must find nothing attributable to the launch.

    A single snapshot cannot prove emptiness: a process can appear or disappear
    around it. Anything unreadable is treated as a survivor.
    """
    for attempt in range(2):
        try:
            remaining = members(pid)
        except OSError:
            return False
        if remaining:
            return False
        if any(still_running(number, start) for number, start in watched.items()):
            return False
        if attempt == 0:
            time.sleep(settle)
    return True


def terminate(process, started, authorize, grace):
    """The caller exclusively owns an unreaped Popen; no journal PID can signal.

    True means the launch session and every watched identity were observed twice
    in a row with nothing left. A leader that merely exited is not proof.
    """
    pid = process.pid
    if started is None or started[1:3] != (pid, pid):
        return False
    try:
        watched = members(pid)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with authorize() as allowed:
                if not allowed:
                    return False
                current = identity(pid)
                if current is not None and current[:3] != started[:3]:
                    return False
                observed = members(pid)
                if current is None and not observed:
                    break  # The leader is reaped and nothing attributable is left.
                try:
                    os.killpg(pid, sig)
                except OSError:
                    return False  # Commit the attempted request, not a quiescence claim.
            end = time.monotonic() + grace
            while time.monotonic() < end:
                current = identity(pid)
                if current is not None and current[:3] != started[:3]:
                    return False
                watched.update(members(pid))
                if current is None or current[4] == 'Z':
                    process.wait(timeout=grace)
                    if quiescent(pid, watched):
                        return True
                    break  # The leader is gone but something else may still be running.
                time.sleep(min(.05, grace))
        process.wait(timeout=grace)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return False  # A group or descendant was not proven quiescent while identity was pinned.
