"""Check that nothing else is writing userdata before Ground Control changes it.

StarPilot is stopped while Ground Control runs: the Settings button stops comma.service, factory setup has no
openpilot, and recovery boots neither. This confirms it. Power is not checked: a comma has no battery, so it is
powered whenever this runs, and only resuming from the journal can handle power going away later.
"""

import os
from pathlib import Path

from .release import require

PROC = Path("/proc")
DATA = Path("/data")
WORKER = ".ground-control"  # Only Ground Control writes here.
SHELLS = ("bash", "dash", "less", "nano", "sh", "sshd", "tmux", "tmux: client", "tmux: server", "vi", "vim", "zsh")


def own_processes(proc):
    """This process, everything that started it and everything it started."""
    parents = {}
    for entry in proc.iterdir():
        if entry.name.isdigit():
            try:
                parents[int(entry.name)] = int((entry / "stat").read_text().rpartition(")")[2].split()[1])
            except (OSError, ValueError, IndexError):
                continue
    family = {os.getpid()}
    ancestor = parents.get(os.getpid(), 0)
    while ancestor > 1 and ancestor not in family:
        family.add(ancestor)
        ancestor = parents.get(ancestor, 0)
    grown = True
    descendants = {os.getpid()}
    while grown:
        found = {pid for pid, parent in parents.items() if parent in descendants} - descendants
        descendants |= found
        grown = bool(found)
    return family | descendants


def inside(path, directory):
    return path == directory or path.startswith(directory + "/")


def writes(process, data):
    """Whether a process runs from StarPilot's checkout or holds a userdata file open for writing."""
    if inside(os.readlink(process / "cwd"), f"{data}/openpilot"):
        if (process / "comm").read_text().strip() not in SHELLS:
            return True
    for descriptor in (process / "fd").iterdir():
        try:
            target = os.readlink(descriptor)
            if not inside(target, str(data)) or inside(target, f"{data}/{WORKER}"):
                continue
            flags = next(line.split()[1] for line in (process / "fdinfo" / descriptor.name).read_text().splitlines()
                         if line.startswith("flags:"))
        except (FileNotFoundError, ProcessLookupError, StopIteration):
            continue  # The descriptor closed. Other descriptors may still be active.
        if int(flags, 8) & os.O_ACCMODE != os.O_RDONLY:
            return True
    return False


def userdata_writers(data=DATA, proc=PROC):
    family = own_processes(proc)
    found = []
    for entry in sorted(proc.iterdir()):
        if not entry.name.isdigit() or int(entry.name) in family:
            continue
        try:
            if writes(entry, data):
                found.append(f"{(entry / 'comm').read_text().strip()} ({entry.name})")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue  # It exited, or is a kernel thread.
    return found


def require_writers_stopped(data=DATA):
    writers = userdata_writers(data)
    require(not writers, f"Stop what is still writing userdata: {', '.join(writers[:3])}")
