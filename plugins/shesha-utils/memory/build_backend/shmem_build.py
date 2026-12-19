"""PEP 517 build backend for `shmem`, standard library only.

`pip install .` / `pipx install .` call this to build a wheel: the `shmem` and `shmem_vector` packages from engine/
(code, plus the viewer template) and a `shmem` console command. No setuptools, no network.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "engine"
PACKAGES = ("shmem", "shmem_vector")
NAME = "shmem"
DATA_SUFFIXES = (".py", ".html")


def _version() -> str:
    text = (ENGINE / "shmem" / "__init__.py").read_text(encoding="utf-8")
    return re.search(r'__version__\s*=\s*"([^"]+)"', text).group(1)


def _files():
    for pkg in PACKAGES:
        for f in sorted((ENGINE / pkg).rglob("*")):
            if f.is_file() and f.suffix in DATA_SUFFIXES and "__pycache__" not in f.parts:
                yield f.relative_to(ENGINE).as_posix(), f.read_bytes()


def _metadata(version: str) -> str:
    return (f"Metadata-Version: 2.1\nName: {NAME}\nVersion: {version}\nRequires-Python: >=3.9\n"
            "Summary: Knowledge-vault memory for Shesha work: markdown you own, recall in every Claude Code session.\n")


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    version = _version()
    dist = f"{NAME}-{version}.dist-info"
    wheel_name = f"{NAME}-{version}-py3-none-any.whl"
    entries = list(_files())
    entries += [(f"{dist}/METADATA", _metadata(version).encode()),
                (f"{dist}/WHEEL", b"Wheel-Version: 1.0\nGenerator: shmem_build\nRoot-Is-Purelib: true\nTag: py3-none-any\n"),
                (f"{dist}/entry_points.txt", b"[console_scripts]\nshmem = shmem.cli:main\n"),
                (f"{dist}/top_level.txt", ("\n".join(PACKAGES) + "\n").encode())]
    record = [_record_line(n, d) for n, d in entries] + [f"{dist}/RECORD,,"]
    os.makedirs(wheel_directory, exist_ok=True)
    with zipfile.ZipFile(Path(wheel_directory) / wheel_name, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries:
            z.writestr(name, data)
        z.writestr(f"{dist}/RECORD", "\n".join(record) + "\n")
    return wheel_name


def build_sdist(sdist_directory, config_settings=None):
    version = _version()
    base = f"{NAME}-{version}"
    name = f"{base}.tar.gz"
    os.makedirs(sdist_directory, exist_ok=True)
    with tarfile.open(Path(sdist_directory) / name, "w:gz") as tar:
        def add(arc: str, data: bytes) -> None:
            info = tarfile.TarInfo(f"{base}/{arc}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for rel, data in _files():
            add(f"engine/{rel}", data)
        add("pyproject.toml", (ROOT / "pyproject.toml").read_bytes())
        add("build_backend/shmem_build.py", Path(__file__).read_bytes())
        add("PKG-INFO", _metadata(version).encode())
    return name


def get_requires_for_build_wheel(config_settings=None):
    return []


def get_requires_for_build_sdist(config_settings=None):
    return []
