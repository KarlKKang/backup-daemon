import subprocess
import threading
from typing import Optional
import sys
import os
from .log import log
from .platform import IS_WINDOWS
from . import signal
from .network_cost import should_limit_network_usage, get_network_cost

__all__ = [
    "run_command",
    "uninterruptible_wait",
]

_running_subprocesses: dict[subprocess.Popen, list[threading.Thread]] = {}


def run_command(
    command: list[str],
    stdout: Optional[list[str]] = None,
    stderr: Optional[list[str]] = None,
    network_heavy: bool = False,
    circuit_breaker: Optional[callable[[int, str], bool]] = None,
    ignore_shutdown: bool = False,
) -> None:
    """
    Run a subprocess command.

    Args:
        command (list[str]): The command to run.
        stdout (Optional[list[str]]): A list to capture stdout lines. If None, lines are logged to the console.
        stderr (Optional[list[str]]): A list to capture stderr lines. If None, lines are logged to the console.
        network_heavy (bool): If True, the command is considered network heavy. If the network condition changed such that network usage should be limited, the command will be killed.
        circuit_breaker (Optional[callable[[int, str], bool]]): A callable to trigger circuit breaker. The first argument is the file number (1 for stdout, 2 for stderr), the second argument is the line of output. Return True to trigger the circuit breaker.
        ignore_shutdown (bool): If True, the subprocess will not be terminated on shutdown signals. Other termination conditions, such as network limits or circuit breaker triggers, may still kill the subprocess.
    """

    kwargs = {}
    if IS_WINDOWS:
        # NOTE: a Windows process group is only a TARGETING mechanism for
        # GenerateConsoleCtrlEvent -- unlike a POSIX foreground process group,
        # it does not filter delivery. Keyboard events still go to every
        # process attached to the console. What this flag actually buys:
        #   * pid becomes a group id that CTRL_BREAK_EVENT can target
        #   * an implicit SetConsoleCtrlHandler(NULL, TRUE), whose only effect
        #     is that Ctrl+C handlers are not invoked. The event is still
        #     delivered; the child could re-enable it with (NULL, FALSE).
        # Ctrl+BREAK has no such opt-out and ALWAYS invokes handlers, and
        # CTRL_CLOSE_EVENT still fans out too. So a console-sharing child has
        # two unavoidable extra delivery paths.
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        # setsid(): new session, new process group, no controlling terminal.
        # Terminal-generated SIGINT/SIGQUIT/SIGHUP can no longer reach it.
        # Being a group leader also lets killpg() sweep up its descendants.
        kwargs["start_new_session"] = True

    p = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )
    global _running_subprocesses
    io_threads = []
    _running_subprocesses[p] = io_threads

    circuit_breaker_triggered = False

    def print_output(pipe, file, output_list, file_number):
        nonlocal circuit_breaker_triggered
        try:
            for line in iter(pipe.readline, ""):
                if output_list is None:
                    log(line, file=file)
                else:
                    output_list.append(line)
                circuit_breaker_triggered = circuit_breaker_triggered or (
                    circuit_breaker is not None and circuit_breaker(file_number, line)
                )
        finally:
            pipe.close()

    io_threads.append(
        threading.Thread(
            target=print_output,
            args=(p.stdout, sys.stdout, stdout, 1),
        )
    )
    io_threads.append(
        threading.Thread(
            target=print_output,
            args=(p.stderr, sys.stderr, stderr, 2),
        )
    )
    for t in io_threads:
        t.start()

    terminating = False  # To prevent repeatedly sending termination signals

    while (rc := p.poll()) is None:
        if not ignore_shutdown and signal.stop.is_set():
            if not terminating:
                # this will send a second termination signal for broadcasted signals (mostly relevant on Windows)
                _killpg(p)
            raise signal.StopRequested()
        if not terminating:
            if network_heavy and should_limit_network_usage():
                log(
                    "Killing network-heavy subprocess due to switching to network-limiting mode. Current network cost:",
                    sys.stderr,
                )
                log(get_network_cost(), sys.stderr)
                # Been thinking about suspending the process instead of killing it, but networking is not very amenable to
                # long suspensions. Moreover, suspension could cause the lock of the remote repository to be held for an extended period,
                # which could prevent other clients from accessing it.
                terminating = True
                _killpg(p)
                # We should not raise an exception here because we want cleanup to proceed normally here, in comparison to
                # the stop request, where the cleanup is handled by the script cleanup routine.
            elif circuit_breaker_triggered:
                log("Circuit breaker triggered, terminating subprocess.", sys.stderr)
                terminating = True
                _killpg(p)
        if ignore_shutdown:
            try:
                p.wait(0.1)
            except subprocess.TimeoutExpired:
                pass
        else:
            signal.stop.wait(0.1)
    for t in io_threads:
        t.join()
    del _running_subprocesses[p]
    if rc != 0:
        raise subprocess.CalledProcessError(rc, command)


def _killpg(p: subprocess.Popen) -> None:
    try:
        if IS_WINDOWS:
            # Works because the child was created with CREATE_NEW_PROCESS_GROUP
            # (pid == process group id) and still shares our console.
            # CTRL_C_EVENT would silently no-op against a specific group.
            from signal import CTRL_BREAK_EVENT

            os.kill(p.pid, CTRL_BREAK_EVENT)
        else:
            from signal import SIGTERM

            os.killpg(os.getpgid(p.pid), SIGTERM)
    except OSError:
        pass


def uninterruptible_wait() -> None:
    global _running_subprocesses
    processes = list(_running_subprocesses.keys())
    for p in processes:
        p.wait()
        for t in _running_subprocesses.get(p, []):
            t.join()
        del _running_subprocesses[p]
