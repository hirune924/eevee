"""Private Git history of experiments. The snapshot ID covers the entire artifact."""

import os
import shutil
import subprocess
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

from ..evaluation.artifacts import Snapshots


# This affects only the convenience Git view, never snapshotting or evaluation.
MAX_GIT_TEXT = 1024 * 1024


def _git(cwd, *args, data=b"", index=None, missing_ok=False):
    # Never reuse the launching shell's repository, hooks, filters, signing or index.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
               GIT_CEILING_DIRECTORIES=str(Path(cwd).resolve().parent),
               GIT_AUTHOR_NAME="Eevee", GIT_COMMITTER_NAME="Eevee",
               GIT_AUTHOR_EMAIL="eevee@localhost", GIT_COMMITTER_EMAIL="eevee@localhost")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=cwd, env=env,
                            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if missing_ok and result.returncode == 1:
        return None
    if result.returncode:
        raise OSError(result.stderr.decode(errors="replace").strip() or "Git history update failed")
    return result.stdout.strip()


class TrialHistory:
    def __init__(self, directory: Path, snapshots: Snapshots):
        self.repo = directory.resolve() / "history.git"
        self.snapshots = snapshots
        self.available = shutil.which("git") is not None
        self._lock = threading.Lock()

    def _tree(self, entries):
        objects = self.snapshots.root / "objects"
        rows, files = [], {}
        for name, entry in entries.items():
            if "link" in entry:
                oid = _git(self.repo, "hash-object", "-w", "--stdin", data=os.fsencode(entry["link"]))
                rows.append(b"120000 " + oid + b"\t" + os.fsencode(name) + b"\0")
            elif "blob" in entry:
                path = objects / entry["blob"]
                if path.stat().st_size > MAX_GIT_TEXT:
                    continue
                with path.open("rb") as stream:
                    if b"\0" in stream.read(8192):
                        continue
                files[name] = entry
        if files:
            # Paths on stdin are trusted SHA-256 names. Git never interprets a
            # project path as an option, nor applies checkout/clean filters.
            digests = dict.fromkeys(entry["blob"] for entry in files.values())
            paths = b"".join(digest.encode() + b"\n" for digest in digests)
            hashes = _git(objects, f"--git-dir={self.repo}", "hash-object", "-w", "--no-filters",
                          "--stdin-paths", data=paths).splitlines()
            ids = dict(zip(digests, hashes, strict=True))
            for name, entry in files.items():
                oid = ids[entry["blob"]]
                mode = b"100755" if entry["mode"] & 0o100 else b"100644"
                rows.append(mode + b" " + oid + b"\t" + os.fsencode(name) + b"\0")
        with TemporaryDirectory(dir=self.repo) as td:
            index = Path(td) / "index"
            _git(self.repo, "update-index", "-z", "--index-info", data=b"".join(rows), index=index)
            return _git(self.repo, "write-tree", index=index).decode()

    def record(self, run_id, key, digest, *, parent=None, title=None):
        """Publish a branch per trial, using the code parent rather than the hypothesis parent."""
        if not self.available:
            return None
        with self._lock:
            if self.repo.is_symlink():
                raise OSError("Expected a private Git directory, found a symbolic link.")
            if not (self.repo / "HEAD").exists():
                _git(self.repo.parent, "init", "--quiet", "--bare", "--template=", str(self.repo))
            ref = f"refs/heads/{run_id}/{key}"
            if not parent:
                # Sibling Executors may concurrently import a pre-Git starting point.
                previous = _git(self.repo, "rev-parse", "--verify", "--quiet", ref, missing_ok=True)
                if previous:
                    message = _git(self.repo, "log", "-1", "--format=%B", previous.decode())
                    if message.splitlines()[-1:] != [f"Eevee-Artifact: {digest}".encode()]:
                        raise OSError("Git history and study snapshot disagree.")
                    return previous.decode()
            tree = self._tree(self.snapshots.manifest(digest))
            subject = (title or key).splitlines()[0]
            body = f"{subject}\n\nEevee-Run: {run_id}\nEevee-Trial: {key}\nEevee-Artifact: {digest}\n"
            args = ("-p", parent) if parent else ()
            oid = _git(self.repo, "commit-tree", tree, *args, data=body.encode()).decode()
            _git(self.repo, "update-ref", ref, oid, "0" * len(oid))
            return oid

    def attach(self, path, commit):
        """An independent HEAD and index; read the starting history through Git alternates."""
        if self.repo.is_symlink():
            raise OSError("Expected a private Git directory, found a symbolic link.")
        _git(path, "init", "--quiet", "--template=")
        alternates = path / ".git/objects/info/alternates"
        alternates.write_bytes(os.fsencode(self.repo / "objects") + b"\n")
        _git(path, "update-ref", "--no-deref", "HEAD", commit)
        # Snapshots already materialized the exact bytes, modes and large data.
        _git(path, "read-tree", commit)
