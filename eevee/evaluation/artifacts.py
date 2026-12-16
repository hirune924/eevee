"""Content-addressed workspace snapshots and protected input hashes."""

import difflib
import json
import os
import stat
from hashlib import file_digest, sha256
from pathlib import Path
from posixpath import dirname, join, normpath
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .copies import copy_private


EXCLUDED = {".git", ".eevee", ".venv", ".uv-cache", "__pycache__", "node_modules", ".pytest_cache", ".mypy_cache"}


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _walk_error(error):
    # An unreadable directory must not silently disappear from a saved trial.
    raise error


class Snapshots:
    def __init__(self, artifacts: Path):
        self.root = artifacts / "project"

    def _save_file(self, source: Path) -> str:
        # Re-saving an unchanged dataset should not require its size in free space.
        digest = file_hash(source)
        obj = self.root / "objects" / digest
        if obj.exists():
            if obj.is_symlink() or file_hash(obj) != digest:
                raise ValueError(f"Corrupt snapshot object for {source}")
            return digest
        staging = obj.with_name(f".pending-{uuid4().hex}")
        try:
            copy_private(source, staging)
            staging.chmod(0o600)
            if file_hash(staging) != digest:
                raise ValueError(f"File changed during snapshot: {source}")
            os.replace(staging, obj)
        finally:
            staging.unlink(missing_ok=True)
        return digest

    def save(self, workspace: Path, *, exclude: Path | None = None) -> str:
        objects, manifests = self.root / "objects", self.root / "manifests"
        objects.mkdir(parents=True, exist_ok=True)
        manifests.mkdir(parents=True, exist_ok=True)
        entries = {}
        for base, dirs, files in os.walk(workspace, followlinks=False, onerror=_walk_error):
            parent = Path(base)
            dirs[:] = [name for name in dirs if name not in EXCLUDED and parent / name != exclude]
            for name in (*dirs, *files):
                path = parent / name
                if name in EXCLUDED or path == exclude:
                    continue
                key = path.relative_to(workspace).as_posix()
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    link = os.readlink(path)
                    if not Path(link).is_absolute() and path.resolve().is_relative_to(workspace.resolve()):
                        entries[key] = {"link": link}
                elif stat.S_ISDIR(mode):
                    entries[key] = {"dir": True}
                elif stat.S_ISREG(mode):
                    entries[key] = {"blob": self._save_file(path), "mode": mode & 0o777}
        data = json.dumps(entries, ensure_ascii=False, sort_keys=True).encode()
        digest = sha256(data).hexdigest()
        with NamedTemporaryFile(dir=manifests, delete=False) as temporary:
            try:
                temporary.write(data)
                temporary.close()
                os.replace(temporary.name, manifests / f"{digest}.json")
            finally:
                Path(temporary.name).unlink(missing_ok=True)
        self.manifest(digest)
        return digest

    def manifest(self, digest: str) -> dict:
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("Invalid project snapshot ID")
        data = (self.root / "manifests" / f"{digest}.json").read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError("Project snapshot manifest was modified")
        return json.loads(data)

    def restore(self, digest: str, workspace: Path) -> None:
        entries = self.manifest(digest)
        for key, entry in entries.items():
            path = workspace / key
            if not path.resolve().is_relative_to(workspace.resolve()):
                raise ValueError("Invalid path in project snapshot")
            if "dir" in entry:
                path.mkdir(parents=True, exist_ok=True)
            elif "blob" in entry:
                path.parent.mkdir(parents=True, exist_ok=True)
                copy_private(self.root / "objects" / entry["blob"], path)
                if file_hash(path) != entry["blob"]:
                    raise ValueError(f"Project snapshot file was modified: {key}")
                path.chmod(entry["mode"])
        for key, entry in entries.items():
            if "link" in entry:
                path = workspace / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(entry["link"])

    def diff(self, before: str, after: str) -> str:
        old, new = self.manifest(before), self.manifest(after)
        changed = [key for key in sorted(old.keys() | new.keys()) if old.get(key) != new.get(key)]
        lines = []
        for key in changed:
            a, b = old.get(key, {}), new.get(key, {})
            if a.get("dir") or b.get("dir"):
                continue
            left, right = self.text(a), self.text(b)
            if left is None or right is None or (left == right and a != b):
                lines.append(f"Changed metadata, link or binary file: {key}\n")
                continue
            lines.extend(difflib.unified_diff(left, right, fromfile="a/" + key if a else "/dev/null",
                                               tofile="b/" + key if b else "/dev/null"))
        return "".join(lines) or "The saved project matches its starting snapshot.\n"

    def text(self, entry: dict) -> list[str] | None:
        if not entry:
            return []
        if "link" in entry:
            return None
        with (self.root / "objects" / entry["blob"]).open("rb") as file:
            data = file.read(262145)
        if len(data) > 262144 or b"\x00" in data:
            return None
        try:
            return data.decode().splitlines(keepends=True)
        except UnicodeDecodeError:
            return None


def protected_inputs(manifest, paths):
    """Resolve protected entries, including directory contents and symlink targets."""
    result = {}
    for supplied in paths:
        name = normpath(supplied)
        if name not in manifest and name != ".":
            result[supplied] = None
            continue
        entries = {}
        pending = [name]
        while pending:
            path = pending.pop()
            if path in entries:
                continue
            entry = manifest.get(path)
            entries[path] = entry
            if path == ".":
                pending.extend(manifest)
            elif entry and entry.get("dir"):
                pending.extend(key for key in manifest if key.startswith(path + "/"))
            elif entry and "link" in entry:
                pending.append(normpath(join(dirname(path), entry["link"])))
        result[supplied] = entries
    return result
