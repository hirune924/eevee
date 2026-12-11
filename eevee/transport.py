"""Locate and connect to the per-project Eevee service."""

import os
import stat
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path

import httpx


INTERFACE_CHANNEL = "EEVEE_INTERFACE_CHANNEL"


def transport(socket):
    return httpx.Client(transport=httpx.HTTPTransport(uds=str(socket)), base_url="http://eevee")


def local_paths(project):
    # Keep sun_path short on macOS. State itself lives with the project.
    runtime = Path(f"/tmp/eevee-{os.getuid()}")
    runtime.mkdir(mode=0o700, exist_ok=True)
    mode = runtime.lstat()
    if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
        raise ValueError(f"Eevee runtime directory must be private to the current user: {runtime}")
    key = sha256(os.fsencode(project)).hexdigest()[:24]
    return runtime / f"{key}.sock", project / ".eevee" / "service"


def ensure_service(project):
    socket, directory = local_paths(project)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with transport(socket) as client:
        try:
            if client.get("/health").is_success:
                return socket
        except httpx.TransportError:
            pass
        fd = os.open(directory / "service.log", os.O_APPEND | os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "ab") as log:
            subprocess.Popen([sys.executable, "-m", "eevee.run_service", str(project), str(socket), str(directory)],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                if client.get("/health", timeout=0.5).is_success:
                    return socket
            except httpx.TransportError:
                pass
            time.sleep(0.1)
    raise RuntimeError(f"Eevee's local service did not start. See {directory / 'service.log'}.")
