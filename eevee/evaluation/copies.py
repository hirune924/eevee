"""Create independent writable files, sharing disk blocks where possible."""

import ctypes
import errno
import os
import shutil
import sys
from pathlib import Path


def _clone(source: Path, target: Path) -> bool:
    if sys.platform == "darwin":
        clone = getattr(ctypes.CDLL(None, use_errno=True), "clonefile", None)
        if not clone:
            return False
        clone.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        clone.restype = ctypes.c_int
        if clone(os.fsencode(source), os.fsencode(target), 0) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), target)
        return True
    if sys.platform.startswith("linux"):
        import fcntl
        with source.open("rb") as src, target.open("xb") as dst:
            try:
                fcntl.ioctl(dst, 0x40049409, src.fileno())  # FICLONE
            except OSError:
                target.unlink()
                raise
        return True
    return False


def copy_private(source: Path, target: Path) -> None:
    """Never hardlink mutable workspaces to immutable snapshot objects."""
    try:
        if _clone(source, target):
            return
    except OSError as exc:
        if exc.errno not in {errno.EXDEV, errno.ENOSYS, errno.ENOTTY, errno.EOPNOTSUPP,
                             errno.ENOTSUP, errno.EINVAL, errno.EPERM, errno.EACCES}:
            raise
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
