"""Cooperative cancellation primitives for active agent runs, approvals, and skills."""

import contextlib
import threading
import uuid


class CancelledError(Exception):
    """Raised cooperatively when an active agent run or action is cancelled."""

    def __init__(self, reason: str = "user_stop"):
        self.reason = reason
        super().__init__(f"Cancelled ({reason})")


class CancellationToken:
    """Thread-safe cooperative cancellation token backed by ``threading.Event``."""

    def __init__(self, run_id: str | None = None):
        self.run_id: str = run_id or uuid.uuid4().hex[:12]
        self._event = threading.Event()
        self._lock = threading.Lock()
        self.reason: str | None = None

    def cancel(self, reason: str = "user_stop") -> bool:
        """Signal cancellation. Returns True on first transition to cancelled."""
        with self._lock:
            if self._event.is_set():
                return False
            self.reason = reason
            self._event.set()
            return True

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def throw_if_cancelled(self) -> None:
        """Raise ``CancelledError`` if this token has been cancelled."""
        if self._event.is_set():
            raise CancelledError(self.reason or "user_stop")

    def wait(self, timeout: float | None = None) -> bool:
        """Block up to ``timeout`` seconds until cancelled. Returns True if cancelled."""
        return self._event.wait(timeout)


_active_lock = threading.Lock()
_active_tokens: dict[str, CancellationToken] = {}
_thread_local = threading.local()


def _token_stack() -> list[CancellationToken]:
    stack = getattr(_thread_local, "stack", None)
    if stack is None:
        stack = []
        _thread_local.stack = stack
    return stack


def _pop_token(token: CancellationToken) -> None:
    stack = getattr(_thread_local, "stack", None)
    if not stack:
        return
    for i in range(len(stack) - 1, -1, -1):
        if stack[i] is token:
            stack.pop(i)
            break


def current_token() -> CancellationToken | None:
    """Return the active ``CancellationToken`` bound to the current thread, or None."""
    stack = getattr(_thread_local, "stack", None)
    if stack:
        return stack[-1]
    return None


@contextlib.contextmanager
def bind_token(token: CancellationToken | None):
    """Temporarily bind ``token`` as ``current_token()`` on the calling thread."""
    if token is None or current_token() is token:
        yield token
        return
    _token_stack().append(token)
    try:
        yield token
    finally:
        _pop_token(token)


def begin_run(run_id: str | None = None) -> CancellationToken:
    """Create, register, and bind a ``CancellationToken`` for an active run."""
    tok = CancellationToken(run_id=run_id)
    with _active_lock:
        _active_tokens[tok.run_id] = tok
    _token_stack().append(tok)
    return tok


def end_run(token: CancellationToken | None) -> None:
    """Unregister and unbind ``token`` when its run completes or aborts."""
    if token is None:
        return
    with _active_lock:
        if _active_tokens.get(token.run_id) is token:
            _active_tokens.pop(token.run_id, None)
    _pop_token(token)


def cancel_active(reason: str = "user_stop") -> bool:
    """Cancel all currently active runs. Returns True if any run was newly cancelled."""
    with _active_lock:
        tokens = list(_active_tokens.values())
    cancelled_any = False
    for tok in tokens:
        if tok.cancel(reason):
            cancelled_any = True
    return cancelled_any
