"""Shared primitives: race-free abort handle + exception types.

Why the old abort crashed with  'NoneType' object has no attribute 'peek':
  http.client.HTTPResponse.close() sets `self.fp = None`. The stream reader thread was
  blocked in `resp.readline()`, which internally calls `self.peek()` -> `self.fp.peek`.
  Closing the response (or its fp) from the GUI/abort thread therefore blew up inside the
  reader. The fix is to NEVER close the response from another thread: the aborting thread
  only calls `socket.shutdown()` (which wakes the blocked reader with EOF/OSError) and the
  reader thread - the only owner of the response - closes it in its own `finally`.
"""
from __future__ import annotations

import socket
import threading
import time


class GenerationAborted(Exception):
    """Raised when the user aborted the run."""


class LengthTruncatedError(Exception):
    """Model hit finish_reason=length (the ONLY case where max_tokens is escalated)."""


class ServerOOMError(RuntimeError):
    """Server reported memory exhaustion / recovery failure. Never fixed by asking for more tokens."""


class ServerUnavailableError(RuntimeError):
    """Server unreachable or unhealthy after bounded backoff."""


class AbortController:
    """Thread-safe cancellation handle. Safe to call abort() from any thread, any number of times."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._conn = None

    def reset(self) -> None:
        self.stop_event.clear()
        with self._lock:
            self._conn = None

    def attach(self, conn) -> None:
        """Registers the in-flight http.client connection. Aborts immediately if already aborted."""
        with self._lock:
            self._conn = conn
        if self.stop_event.is_set():
            self._shutdown(conn)

    def detach(self, conn=None) -> None:
        with self._lock:
            if conn is None or self._conn is conn:
                self._conn = None

    @staticmethod
    def _shutdown(conn) -> None:
        sock = getattr(conn, "sock", None)
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)  # wakes a blocked recv() in the reader thread
        except Exception:
            pass

    def abort(self) -> None:
        self.stop_event.set()
        with self._lock:
            conn = self._conn
        if conn is not None:
            self._shutdown(conn)  # do NOT close: the reader thread owns/close the response

    @property
    def is_aborted(self) -> bool:
        return self.stop_event.is_set()

    def raise_if_aborted(self) -> None:
        if self.stop_event.is_set():
            raise GenerationAborted("Generation aborted by user.")

    def sleep(self, seconds: float) -> None:
        """Abortable sleep."""
        deadline = time.time() + max(0.0, seconds)
        while True:
            self.raise_if_aborted()
            left = deadline - time.time()
            if left <= 0:
                return
            self.stop_event.wait(min(0.25, left))


def abortable_sleep(seconds: float, abort_ctrl: AbortController | None) -> None:
    if abort_ctrl is None:
        time.sleep(max(0.0, seconds))
    else:
        abort_ctrl.sleep(seconds)
