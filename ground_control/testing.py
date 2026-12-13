"""Filesystem fixtures for tests running without root privileges."""

import os
import stat
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch


@contextmanager
def file_owner(module, uid=0):
    """Override only the owner reported by the tested module's fstat."""
    if os.geteuid() == uid:
        yield
        return

    def fstat(fd):
        fields = list(os.fstat(fd))
        fields[stat.ST_UID] = uid
        return os.stat_result(fields)

    local_os = SimpleNamespace(**vars(os))
    local_os.fstat = fstat
    with patch.object(module, "os", local_os):
        yield
