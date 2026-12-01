"""Exercise Node.js installation and recovery with a local release archive."""

import hashlib
import io
import shutil
import tarfile

import pytest

from scripts import install_node

NODE = b"""#!/bin/sh
if [ "$1" = "--version" ]; then
    printf 'v26.0.0\n'
else
    exec "$@"
fi
"""
NPM = b"#!/bin/sh\nprintf '11.0.0\n'\n"


@pytest.fixture
def node_release(tmp_path, monkeypatch):
    monkeypatch.setattr(install_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(install_node.platform, "machine", lambda: "x86_64")
    release = tmp_path / "releases"
    version = release / "v26.0.0"
    version.mkdir(parents=True)
    name = "node-v26.0.0-linux-x64"
    archive = version / f"{name}.tar.xz"
    with tarfile.open(archive, "w:xz") as bundle:
        for filename, content in {"node": NODE, "npm": NPM}.items():
            member = tarfile.TarInfo(f"{name}/bin/{filename}")
            member.mode = 0o755
            member.size = len(content)
            bundle.addfile(member, io.BytesIO(content))
    manifest = release / "latest-v26.x/SHASUMS256.txt"
    manifest.parent.mkdir()
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest.write_text(f"{checksum}  {archive.name}\n", encoding="ascii")
    monkeypatch.setattr(install_node, "NODE_DIST", release.as_uri())
    return manifest


@pytest.mark.parametrize("broken_file", ["node", "npm", "missing-npm", None])
@pytest.mark.parametrize("legacy_tarfile", [False, True])
def test_install_replaces_broken_runtime(
    tmp_path, monkeypatch, node_release, broken_file, legacy_tarfile
):
    if legacy_tarfile:
        if shutil.which("tar") is None:
            pytest.skip("Host tar is required for the compatibility path")
        monkeypatch.delattr(tarfile, "data_filter", raising=False)

    destination = tmp_path / "node-26"
    if broken_file is not None:
        (destination / "bin").mkdir(parents=True)
        for name, content in {"node": NODE, "npm": NPM}.items():
            if broken_file == f"missing-{name}":
                continue
            executable = destination / "bin" / name
            executable.write_bytes(b"#!/bin/sh\nexit 1\n" if name == broken_file else content)
            executable.chmod(0o755)

    install_node.install_node(destination)

    assert install_node.runtime_is_usable(destination)
    node_release.unlink()
    install_node.install_node(destination)


def test_install_retains_previous_runtime_when_checksum_fails(tmp_path, node_release):
    destination = tmp_path / "node-26"
    destination.mkdir()
    marker = destination / "existing-file"
    marker.touch()
    _, filename = node_release.read_text(encoding="ascii").split()
    node_release.write_text(f"{'0' * 64}  {filename}\n", encoding="ascii")

    with pytest.raises(ValueError, match="SHA-256 checksum mismatch"):
        install_node.install_node(destination)

    assert marker.is_file()
