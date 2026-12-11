"""Cancellation that closes once an installation starts writing."""

from threading import Lock


class InstallCancelled(Exception):
    pass


class Cancellation:
    def __init__(self):
        self.lock = Lock()
        self.cancelled = False
        self.committed = False

    def cancel(self):
        with self.lock:
            if not self.committed:
                self.cancelled = True

    def check(self):
        with self.lock:
            if self.cancelled:
                raise InstallCancelled()

    def commit(self):
        with self.lock:
            if self.cancelled:
                raise InstallCancelled()
            self.committed = True

    def available(self):
        with self.lock:
            return not self.committed and not self.cancelled
