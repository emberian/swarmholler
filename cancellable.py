"""Run a transfer's subprocesses so that another thread can stop them."""

import subprocess
import threading
from time import monotonic

current = threading.local()  # .stop is an Event while a web download is running


class Cancelled(Exception):
    """Not an OSError or ValueError, so that retry loops do not swallow it."""


def run(command, *, timeout, check=False, capture_output=False, **options):
    """Like subprocess.run, but give up as soon as the current download is stopped."""
    stop = getattr(current, "stop", None)
    if stop is None:
        return subprocess.run(
            command,
            timeout=timeout,
            check=check,
            capture_output=capture_output,
            **options,
        )
    if capture_output:
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    end = monotonic() + timeout
    with subprocess.Popen(command, **options) as process:
        try:
            while True:
                if stop.is_set():
                    raise Cancelled()
                try:
                    out, err = process.communicate(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    if monotonic() > end:
                        raise
        finally:
            if process.poll() is None:
                process.kill()
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command)
    return subprocess.CompletedProcess(command, process.returncode, out, err)
