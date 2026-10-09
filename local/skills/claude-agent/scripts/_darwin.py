import ctypes
import errno
from functools import lru_cache


PROC_PGRP_ONLY = 2
PROC_PIDT_SHORTBSDINFO = 13
SZOMB = 5


class _BSDShortInfo(ctypes.Structure):
    # https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/proc_info.h
    _fields_ = [
        ("pid", ctypes.c_uint32),
        ("ppid", ctypes.c_uint32),
        ("pgid", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
        ("comm", ctypes.c_char * 16),
        ("flags", ctypes.c_uint32),
        ("uid", ctypes.c_uint32),
        ("gid", ctypes.c_uint32),
        ("ruid", ctypes.c_uint32),
        ("rgid", ctypes.c_uint32),
        ("svuid", ctypes.c_uint32),
        ("svgid", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
    ]


@lru_cache(maxsize=1)
def _libproc():
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    library.proc_listpids.argtypes = [
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    library.proc_listpids.restype = ctypes.c_int
    library.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    library.proc_pidinfo.restype = ctypes.c_int
    return library


def _members(library, pgid):
    for capacity in (32, 128, 512, 2048, 8192, 32768):
        pids = (ctypes.c_int * capacity)()
        ctypes.set_errno(0)
        size = library.proc_listpids(PROC_PGRP_ONLY, pgid, pids, ctypes.sizeof(pids))
        if (
            size < 0
            or ctypes.get_errno()
            or size > ctypes.sizeof(pids)
            or size % ctypes.sizeof(ctypes.c_int)
        ):
            return None
        if size < ctypes.sizeof(pids):
            members = set(pids[: size // ctypes.sizeof(ctypes.c_int)])
            return members if all(pid > 0 for pid in members) else None
    return None


def group_is_finished(pgid):
    try:
        library = _libproc()
        members = _members(library, pgid)
        if members is None:
            return False
        zombies = set()
        for pid in members:
            info = _BSDShortInfo()
            ctypes.set_errno(0)
            # arg=1 includes zombies
            # https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/proc_info.c
            size = library.proc_pidinfo(
                pid, PROC_PIDT_SHORTBSDINFO, 1, ctypes.byref(info), ctypes.sizeof(info)
            )
            if size <= 0 and ctypes.get_errno() == errno.ESRCH:
                continue
            if (
                size != ctypes.sizeof(info)
                or ctypes.get_errno()
                or info.pid != pid
                or info.pgid != pgid
                or info.status != SZOMB
            ):
                return False
            zombies.add(pid)
        current = _members(library, pgid)
        return current is not None and current <= zombies
    except (OSError, AttributeError):
        return False
