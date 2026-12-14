"""Atomic, never-replacing publication and per-key locking for build outputs and caches."""

import contextlib
import ctypes
import errno
import fcntl
import os
import sys
from pathlib import Path

RENAME_EXCL = 0x4  # macOS <stdio.h>: renamex_np flag
RENAME_NOREPLACE = 0x1  # Linux <linux/fs.h>: renameat2 flag
AT_FDCWD = -100
# The kernel/filesystem cannot do an exclusive rename: use the portable fallback.
UNSUPPORTED = {errno.ENOSYS, errno.EINVAL, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
               errno.EOPNOTSUPP}  # fmt: skip
EXISTS = {errno.EEXIST, errno.ENOTEMPTY}


def _native():
    """A ``(src_bytes, dst_bytes) -> int`` exclusive rename from libc, or None."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        function = libc.renamex_np
        function.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        return lambda src, dst: function(src, dst, RENAME_EXCL)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        function = libc.renameat2
        function.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                             ctypes.c_uint)  # fmt: skip
        return lambda src, dst: function(AT_FDCWD, src, AT_FDCWD, dst, RENAME_NOREPLACE)
    return None


NATIVE = _native()


def rename_noreplace(src, dst, *, last=("manifest.json",)):
    """Rename ``src`` to ``dst`` atomically, raising FileExistsError if ``dst`` exists.

    Unlike ``os.rename`` this never replaces anything, not even an empty directory. It
    uses the kernel's exclusive rename (macOS ``renamex_np(RENAME_EXCL)``, Linux
    ``renameat2(RENAME_NOREPLACE)``). Where neither is available it falls back to
    claiming ``dst`` with an exclusive ``os.mkdir`` (directories) or ``os.link`` (files),
    both of which fail if ``dst`` exists; a directory's children are then moved in with
    the names in ``last`` moved last, so readers that require e.g. the manifest never
    accept a half-moved directory. Other errors propagate unchanged.
    """
    src, dst = os.fspath(src), os.fspath(dst)
    if NATIVE is not None:
        if NATIVE(os.fsencode(src), os.fsencode(dst)) == 0:
            return
        code = ctypes.get_errno()
        if code in EXISTS:
            raise FileExistsError(code, os.strerror(code), dst)
        if code not in UNSUPPORTED:
            raise OSError(code, os.strerror(code), src)
    _fallback(src, dst, last)


def _fallback(src, dst, last):
    if not os.path.isdir(src):
        os.link(src, dst)  # FileExistsError if dst exists
        os.unlink(src)
        return
    os.mkdir(dst)  # FileExistsError if dst exists, including an empty directory
    names = sorted(os.listdir(src), key=lambda name: (name in last, name))
    for name in names:
        os.rename(os.path.join(src, name), os.path.join(dst, name))
    os.rmdir(src)


@contextlib.contextmanager
def locked(path):
    """Hold an exclusive advisory ``flock`` on ``path`` (created if needed)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
