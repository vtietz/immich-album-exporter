"""Journaled file moves inside one export tree.

A move is written to the state journal before the file is touched and closed in
the same transaction that updates the tracked paths. If the process stops in
between, `resume_pending_moves` finishes or abandons the move on the next start,
so a file is never lost, never downloaded again, and never duplicated.
"""

from __future__ import annotations

import ctypes
import ctypes.util
from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path
import shutil
import sys

from .state import PendingMove, StateStore


# Hard links are not supported everywhere (some SMB/FAT mounts); fall back to an
# atomic no-replace rename there.
_NO_HARDLINK_ERRNOS = {errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS}
_NO_RENAMEAT2_ERRNOS = {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1


class NoReplaceMoveUnsupported(OSError):
    """The filesystem supports neither hard links nor an atomic no-replace rename."""


class HardLinkUnsupported(OSError):
    """The filesystem cannot create a hard link between these two paths."""


def link_without_overwrite(source: Path, destination: Path) -> None:
    """Create `destination` as a hard link to `source`; never replace anything there.

    Raises `FileExistsError` when the destination is taken (in any form, including a
    dangling symlink) and `HardLinkUnsupported` when the filesystem cannot link the
    two paths (no hard link support, or different filesystems). Nothing is changed
    in either case.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError as error:
        if error.errno in _NO_HARDLINK_ERRNOS or error.errno == errno.EXDEV:
            raise HardLinkUnsupported(error.errno, error.strerror, str(destination)) from error
        raise


@dataclass(slots=True)
class ResumeResult:
    completed: int = 0
    abandoned: int = 0


def move_without_overwrite(source: Path, destination: Path) -> None:
    """Move `source` to `destination` on the same filesystem; never replace anything there.

    Uses link + unlink, or an atomic `renameat2(RENAME_NOREPLACE)` where hard links
    are unavailable. Both fail atomically if `destination` exists in any form,
    including a dangling symlink. Raises `FileExistsError` when the destination is
    taken and `NoReplaceMoveUnsupported` when neither operation is available; in
    both cases nothing was changed. If unlinking the source fails after the link was
    created, both names refer to the same file and the error is raised as is.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError as error:
        if error.errno not in _NO_HARDLINK_ERRNOS:
            raise
        _rename_noreplace(source, destination)
        return
    os.unlink(source)


def place_without_overwrite(temporary: Path, destination: Path) -> None:
    """Put a finished temporary file at `destination`; never replace anything there.

    Moves it atomically (`move_without_overwrite`). On filesystems that support
    neither hard links nor `renameat2`, the content is copied into a destination
    created with O_EXCL instead, which also never replaces an existing name. Raises
    `FileExistsError` when the destination is taken.
    """
    try:
        move_without_overwrite(temporary, destination)
        return
    except NoReplaceMoveUnsupported:
        pass
    with open(temporary, "rb") as source, open(destination, "xb") as target:
        try:
            shutil.copyfileobj(source, target)
        except BaseException:
            target.close()
            os.unlink(destination)
            raise
    shutil.copystat(temporary, destination)
    os.unlink(temporary)


def _rename_noreplace(source: Path, destination: Path) -> None:
    renameat2 = _load_renameat2()
    if renameat2 is None:
        raise NoReplaceMoveUnsupported(
            errno.ENOTSUP, "Hard links and atomic no-replace renames are unavailable", str(destination)
        )
    result = renameat2(_AT_FDCWD, os.fsencode(source), _AT_FDCWD, os.fsencode(destination), _RENAME_NOREPLACE)
    if result == 0:
        return
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        raise FileExistsError(code, os.strerror(code), str(destination))
    if code in _NO_RENAMEAT2_ERRNOS:
        raise NoReplaceMoveUnsupported(code, "The filesystem supports no atomic no-replace rename", str(destination))
    raise OSError(code, os.strerror(code), str(source))


def _load_renameat2():  # type: ignore[no-untyped-def]
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        function = libc.renameat2
    except (OSError, AttributeError):
        return None
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    return function


def remove_empty_parents(directory: Path, root: Path) -> None:
    """Remove now-empty directories up to (not including) `root`. Never removes files."""
    root = root.resolve()
    current = directory.resolve()
    while current != root and root in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def finish_move(state: StateStore, target_root: Path, move: PendingMove, library_scope_id: str) -> None:
    """Move the file of a journaled `move` (if not moved yet) and record its new path."""
    old_path = target_root / move.old_relpath
    new_path = target_root / move.new_relpath
    if old_path.exists() and _same_file(old_path, new_path):
        # Interrupted (or failed) between link and unlink.
        old_path.unlink()
    elif old_path.exists():
        move_without_overwrite(old_path, new_path)
    elif not new_path.exists():
        raise FileNotFoundError(errno.ENOENT, "Neither the old nor the new file exists", str(old_path))
    state.complete_move(move, library_scope_id)
    remove_empty_parents(old_path.parent, target_root)


def _same_file(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second) and not second.is_symlink()
    except OSError:
        return False


def resume_pending_moves(
    state: StateStore,
    target_root: Path,
    library_scope_id: str,
    log: logging.Logger | logging.LoggerAdapter,
) -> ResumeResult:
    """Finish moves that an interrupted migration left in the journal."""
    result = ResumeResult()
    for move in state.pending_moves():
        try:
            finish_move(state, target_root, move, library_scope_id)
        except FileExistsError:
            # Something else now occupies the destination; the file stays where it is tracked.
            log.warning(
                "Not resuming move of asset %s: %s already exists; it stays at %s",
                move.asset_id, move.new_relpath, move.old_relpath,
            )
            state.abandon_move(move)
            result.abandoned += 1
            continue
        except FileNotFoundError:
            log.warning(
                "Not resuming move of asset %s: neither %s nor %s exists; the next sync downloads it again",
                move.asset_id, move.old_relpath, move.new_relpath,
            )
            state.abandon_move(move)
            result.abandoned += 1
            continue
        except OSError as error:
            log.error("Could not resume move of asset %s to %s: %s", move.asset_id, move.new_relpath, error)
            continue
        log.info("Resumed move of asset %s -> %s", move.asset_id, move.new_relpath)
        result.completed += 1
    return result
