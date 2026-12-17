"""Atomic, never-replacing publication and per-key locking for build outputs and caches."""

import contextlib
import ctypes
import errno
import fcntl
import os
import sys
import tempfile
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


class ExclusiveRenameUnsupported(OSError):
    """The platform or filesystem cannot rename a directory without replacing."""


def rename_noreplace(src, dst):
    """Rename ``src`` to ``dst`` atomically, raising FileExistsError if ``dst`` exists.

    Unlike ``os.rename`` this never replaces anything, not even an empty directory. It
    uses the kernel's exclusive rename (macOS ``renamex_np(RENAME_EXCL)``, Linux
    ``renameat2(RENAME_NOREPLACE)``).

    Without it (no such libc call, or the filesystem answers ENOSYS/EINVAL/ENOTSUP/
    EOPNOTSUPP):

    - a **directory** is refused with :class:`ExclusiveRenameUnsupported` *before*
      anything is created at ``dst``. There is no fallback, because any non-atomic one
      (create ``dst``, then move children) can leave a half-populated destination that
      blocks every later build;
    - a **file** uses ``os.link`` (atomic, fails if ``dst`` exists) then unlinks ``src``.

    Other errors propagate unchanged.
    """
    src, dst = os.fspath(src), os.fspath(dst)
    directory = os.path.isdir(src)
    code = None
    if NATIVE is not None:
        if NATIVE(os.fsencode(src), os.fsencode(dst)) == 0:
            return
        code = ctypes.get_errno()
        if code in EXISTS:
            raise FileExistsError(code, os.strerror(code), dst)
        if code not in UNSUPPORTED:
            raise OSError(code, os.strerror(code), src)
    if directory:
        reason = os.strerror(code) if code is not None else f"no exclusive rename on {sys.platform}"
        raise ExclusiveRenameUnsupported(
            code or errno.ENOTSUP,
            f"Cannot publish {dst} atomically without replacing ({reason}); build on a local "
            "filesystem that supports renamex_np(RENAME_EXCL) or renameat2(RENAME_NOREPLACE), "
            "e.g. APFS, ext4, xfs or btrfs",
        )
    os.link(src, dst)  # atomic; FileExistsError if dst exists
    os.unlink(src)


def check_directory_support(parent):
    """Fail fast if ``parent`` cannot host an exclusive directory rename.

    Renames a scratch directory to a fresh name inside ``parent`` (both removed
    afterwards) so an unsupported filesystem is reported before hours of work.
    """
    probe = tempfile.mkdtemp(prefix=".exclusive-rename-probe.", dir=parent)
    target = probe + ".renamed"
    try:
        rename_noreplace(probe, target)
    finally:
        for path in (probe, target):
            if os.path.isdir(path):
                os.rmdir(path)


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
