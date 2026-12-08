#!/usr/bin/env python3
"""Install the precompiled `router-cli` / `traceforge` binary into `bin/`.

Supports:
  1. Local binary installation for offline/development setups:
       python3 scripts/install_router_cli.py --from-local /path/to/router-cli
  2. GitHub Releases download with SHA-256 verification:
       python3 scripts/install_router_cli.py --version v0.1.0
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import platform
import shutil
import stat
import tarfile
import tempfile
import urllib.request
import zipfile

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_REPO = "GPSX-LAB/traceforge"


def _detect_target_triple() -> tuple[str, str]:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    if sys_name == "darwin":
        if machine in ("arm64", "aarch64"):
            return "aarch64-apple-darwin", "tar.gz"
        raise RuntimeError(f"Unsupported macOS architecture: {machine} (expected arm64)")
    if sys_name == "linux":
        if machine in ("x86_64", "amd64"):
            return "x86_64-unknown-linux-gnu", "tar.gz"
        raise RuntimeError(f"Unsupported Linux architecture: {machine} (expected x86_64)")
    if sys_name == "windows":
        if machine in ("x86_64", "amd64"):
            return "x86_64-pc-windows-msvc", "zip"
        raise RuntimeError(f"Unsupported Windows architecture: {machine} (expected x86_64)")
    raise RuntimeError(f"Unsupported operating system: {sys_name}")


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_executable(path: pathlib.Path) -> None:
    if platform.system().lower() != "windows":
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def install_from_local(src_bin: pathlib.Path, dest_dir: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    src = src_bin.expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Local binary not found: {src}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = ".exe" if platform.system().lower() == "windows" or src.suffix.lower() == ".exe" else ""
    out_router = dest_dir / f"router-cli{ext}"
    out_alias = dest_dir / f"traceforge{ext}"
    shutil.copy2(src, out_router)
    shutil.copy2(src, out_alias)
    _make_executable(out_router)
    _make_executable(out_alias)
    return out_router, out_alias


def install_from_release(
    *,
    repo: str,
    version: str,
    dest_dir: pathlib.Path,
    skip_checksum: bool = False,
) -> tuple[pathlib.Path, pathlib.Path]:
    target, ext = _detect_target_triple()
    base_url = (
        f"https://github.com/{repo}/releases/latest/download"
        if version == "latest"
        else f"https://github.com/{repo}/releases/download/{version}"
    )
    if version == "latest":
        raise RuntimeError(
            "Please pass an explicit release tag (e.g. --version v0.1.0) or use --from-local <path>."
        )
    archive_name = f"traceforge-{version}-{target}.{ext}"
    archive_url = f"{base_url}/{archive_name}"
    sha_url = f"{base_url}/{archive_name}.sha256"

    with tempfile.TemporaryDirectory(prefix="traceforge_install_") as td:
        tdp = pathlib.Path(td)
        archive_path = tdp / archive_name
        print(f"Downloading {archive_url} ...")
        urllib.request.urlretrieve(archive_url, archive_path)

        if not skip_checksum:
            sha_path = tdp / f"{archive_name}.sha256"
            urllib.request.urlretrieve(sha_url, sha_path)
            expected = sha_path.read_text(encoding="utf-8").strip().split()[0].lower()
            actual = _sha256_file(archive_path).lower()
            if actual != expected:
                raise RuntimeError(
                    f"SHA-256 mismatch for {archive_name}: expected {expected}, got {actual}"
                )
            print(f"Verified SHA-256: {actual}")

        extract_dir = tdp / "extracted"
        extract_dir.mkdir()
        if ext == "tar.gz":
            with tarfile.open(archive_path, "r:gz") as tf:
                tf.extractall(extract_dir)
        else:
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(extract_dir)

        bin_suffix = ".exe" if platform.system().lower() == "windows" else ""
        src_router = extract_dir / f"router-cli{bin_suffix}"
        if not src_router.exists():
            src_router = extract_dir / f"traceforge{bin_suffix}"
        return install_from_local(src_router, dest_dir)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--from-local", type=pathlib.Path, default=None, help="Install from a local compiled binary")
    ap.add_argument("--version", default="latest", help="Release tag (e.g. v0.1.0)")
    ap.add_argument("--repo", default=os.environ.get("TRACEFORGE_REPO", DEFAULT_REPO))
    ap.add_argument("--dest", type=pathlib.Path, default=REPO_ROOT / "bin")
    ap.add_argument("--skip-checksum", action="store_true")
    args = ap.parse_args()

    if args.from_local is not None:
        r_bin, a_bin = install_from_local(args.from_local, args.dest)
    else:
        r_bin, a_bin = install_from_release(
            repo=args.repo,
            version=args.version,
            dest_dir=args.dest,
            skip_checksum=args.skip_checksum,
        )
    print(f"Installed: {r_bin}")
    print(f"Installed: {a_bin}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
