import logging
import threading
import time
from collections import deque
from typing import Callable, Deque, Optional

log = logging.getLogger('featurehub_sdk')


class _Told:
    def __init__(self, tell: Callable[[], None]):
        self.tell = tell
        self.done = False


# calls a repository's listeners, in order, on a thread of its own, so that nothing else is ever left waiting for one to
# finish: a listener may be waiting for that very thing (featurehub-protocol.yaml repository.connection_events.no_locks).
# whoever brought a change waits for its listeners, so that quick ones have been called by the time it carries on, but
# only for LIMIT seconds. the thread ends once there has been nothing to tell for a while
class ListenerThread:
    LIMIT = 0.5
    IDLE = 5.0

    def __init__(self):
        self._cond = threading.Condition()
        self._waiting: Deque[_Told] = deque()
        self._thread: Optional[threading.Thread] = None
        # when it began what it is telling now, or None if it is telling nothing
        self._began: Optional[float] = None

    # it is told after everything given here before it. returns what to wait() for
    def add(self, tell: Callable[[], None]) -> _Told:
        told = _Told(tell)
        with self._cond:
            if self._thread is not None and not self._thread.is_alive():
                # threads don't survive a fork: what it was telling is for the parent's listeners
                self._thread, self._began = None, None
                for left in self._waiting:
                    left.done = True
                self._waiting.clear()
            self._waiting.append(told)
            if self._thread is None:
                thread = threading.Thread(target=self._run, name='featurehub-listeners', daemon=True)
                self._thread = thread
                try:
                    thread.start()
                except Exception:  # no more threads, or the process is ending: wait() tells it instead
                    self._thread = None
            self._cond.notify_all()
        return told

    # waits until it has been told, but not for a listener that takes longer than LIMIT. must not be called holding a lock
    # that a listener needs
    def wait(self, told: _Told) -> None:
        with self._cond:
            here = self._thread is threading.current_thread() or self._thread is None
        if here:  # a listener has changed something, and it is told at once, or there is no thread
            while not told.done:
                with self._cond:
                    if not self._waiting:
                        return  # another thread is telling it
                    following = self._waiting.popleft()
                self._tell(following)
            return
        with self._cond:
            started = time.monotonic()
            while not told.done:
                began = started if self._began is None else min(started, self._began)
                left = began + self.LIMIT - time.monotonic()
                if left <= 0:
                    return
                self._cond.wait(left)

    # waits, as wait() does, for everything there is to tell now
    def settle(self) -> None:
        with self._cond:
            idle = not self._waiting and self._began is None
        if not idle and threading.current_thread() is not self._thread:
            self.wait(self.add(lambda: None))

    def _tell(self, told: _Told) -> None:
        try:
            told.tell()
        except BaseException as err:  # a listener that exits, say: the others are still told of what comes next
            log.error("telling featurehub repository listeners failed: %s", type(err).__name__)
        finally:
            with self._cond:
                told.done = True
                self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                self._began = None
                if not self._cond.wait_for(lambda: self._waiting, self.IDLE):
                    self._thread = None
                    return
                told = self._waiting.popleft()
                self._began = time.monotonic()
            self._tell(told)
