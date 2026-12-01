"""Install the official Node.js 26 binary and bundled npm for Linux launchers."""

import fcntl
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

NODE_DIST = "https://nodejs.org/dist"


def runtime_is_usable(runtime: Path) -> bool:
    node = runtime / "bin/node"
    npm = runtime / "bin/npm"
    if not os.access(node, os.X_OK) or not os.access(npm, os.X_OK):
        return False
    try:
        version = subprocess.check_output(  # noqa: S603
            [node, "--version"], text=True, stderr=subprocess.DEVNULL
        )
        major = re.match(r"v(\d+)\.", version)
        if major is None or int(major[1]) < 26:
            return False
        subprocess.run(  # noqa: S603
            [node, npm, "--version"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False
    return True


def download_node(staging: Path) -> Path:
    system = platform.system().lower()
    architecture = {"x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine())
    if system not in {"linux", "darwin"} or architecture is None:
        raise ValueError("Install Node.js 26 and npm on PATH for this platform.")

    with urlopen(f"{NODE_DIST}/latest-v26.x/SHASUMS256.txt", timeout=30) as response:  # noqa: S310
        checksums = response.read().decode("ascii")
    match = re.search(
        rf"^([a-f0-9]{{64}})  (node-(v26\.\d+\.\d+)-{system}-{architecture}\.tar\.xz)$",
        checksums,
        re.MULTILINE,
    )
    if match is None:
        raise ValueError(f"No Node.js 26 binary found for {system}-{architecture}.")
    checksum, filename, version = match.groups()

    archive = staging / filename
    print(f"[setup] Downloading {filename}", flush=True)
    with (
        urlopen(f"{NODE_DIST}/{version}/{filename}", timeout=30) as response,  # noqa: S310
        archive.open("wb") as output,
    ):
        shutil.copyfileobj(response, output)
    with archive.open("rb") as downloaded:
        if hashlib.file_digest(downloaded, "sha256").hexdigest() != checksum:
            raise ValueError(f"SHA-256 checksum mismatch for {filename}.")

    if hasattr(tarfile, "data_filter"):
        with tarfile.open(archive) as bundle:
            bundle.extractall(staging, filter="data")
    else:
        # Some Python 3.11 builds lack extraction filters. The archive is verified above.
        tar = shutil.which("tar")
        if tar is None:
            raise ValueError("This Python version requires tar with xz support to extract Node.js.")
        subprocess.run(  # noqa: S603
            [tar, "--no-same-owner", "--no-same-permissions", "-xf", archive, "-C", staging],
            check=True,
        )
    return staging / filename.removesuffix(".tar.xz")


def install_node(destination: Path) -> None:
    lock_path = destination.with_name(f".{destination.name}.lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if runtime_is_usable(destination):
            return
        with tempfile.TemporaryDirectory(dir=destination.parent) as staging_dir:
            staging = Path(staging_dir)
            runtime = download_node(staging)
            if not runtime_is_usable(runtime):
                raise ValueError("Downloaded Node.js or npm could not run on this host.")

            previous = staging / "previous-runtime"
            had_previous = destination.is_symlink() or destination.exists()
            if had_previous:
                destination.rename(previous)
            try:
                runtime.rename(destination)
            except OSError:
                if had_previous:
                    previous.rename(destination)
                raise


if __name__ == "__main__":
    try:
        install_node(Path(sys.argv[1]))
    except (OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError) as error:
        sys.exit(f"[setup] Could not install Node.js 26: {error}")
