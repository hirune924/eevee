"""Manage only the working directories created by this service instance."""

import asyncio
import os
import shutil
from pathlib import Path
from tempfile import mkdtemp


class Workspaces:
    def __init__(self, socket: Path, snapshots, history, notify):
        self.root = socket.parent / f"{socket.stem}-work"
        self.snapshots = snapshots
        self.history = history
        self.notify = notify
        self.owned = {}

    async def prepare(self, run_id, name, digest, *, commit=None):
        if any(not s or s in {".", ".."} or Path(s).name != s for s in (run_id, name)):
            raise ValueError("Invalid study workspace name")
        directory = self.root / run_id
        if self.root.is_symlink() or directory.is_symlink():
            raise ValueError("Unexpected link in study workspace path")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / name
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            if name == "coordinator":
                if not path.is_dir() or path.is_symlink():
                    raise ValueError("Invalid Coordinator workspace")
                return path
            # Never reuse, overwrite or claim a directory left by another session.
            path = Path(mkdtemp(prefix=f"{name}-", dir=directory))
        self.owned[path] = (directory.stat(), path.stat())

        def materialize():
            self.snapshots.restore(digest, path)
            if commit:
                try:
                    self.history.attach(path, commit)
                except OSError as exc:
                    # Only this service has accessed the new directory so far.
                    if (path / ".git").is_dir():
                        shutil.rmtree(path / ".git")
                    return str(exc)

        restore = asyncio.create_task(asyncio.to_thread(materialize))
        try:
            if error := await asyncio.shield(restore):
                self.notify(run_id, "history.unavailable", {"id": name, "error": error})
        except BaseException:
            await asyncio.gather(restore, return_exceptions=True)
            await self.release(path)
            raise
        if name == "coordinator":
            # Preserve the Coordinator's notes and session across pauses.
            self.owned.pop(path)
        return path

    async def release(self, path):
        identity = self.owned.pop(path, None)
        if not identity:
            return
        directory, original = identity

        def remove():
            if (self.root.is_symlink() or not os.path.samestat(directory, path.parent.lstat())
                    or not os.path.samestat(original, path.lstat())):
                raise OSError("The workspace was replaced; leaving it untouched.")
            shutil.rmtree(path)

        try:
            await asyncio.to_thread(remove)
        except OSError as exc:
            self.retained(path, str(exc))

    def retained(self, path, reason):
        self.owned.pop(path, None)
        self.notify(path.parent.name, "workspace.retained", {"path": str(path), "reason": reason})
