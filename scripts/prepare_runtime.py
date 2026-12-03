"""Prepare a relocatable Python distribution and locked wheels for one desktop target."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PYTHON_VERSION = "3.11.15"


def main():
    """Build resources only under runtime; never copy the developer's Python or user data."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=("mac", "win"), default="win" if sys.platform == "win32" else "mac")
    parser.add_argument("--arch", choices=("arm64", "x64"), default="arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "x64")
    args = parser.parse_args()
    if args.platform == "win" and args.arch != "x64":
        parser.error("首版 Windows 仅支持 x64")
    uv = shutil.which("uv")
    if not uv:
        parser.error("构建需要 uv 0.12.0；可运行 python -m pip install uv==0.12.0")
    lock = ROOT / "requirements.lock"
    destination = ROOT / "runtime" / f"{args.platform}-{args.arch}" / "python"
    manifest = {"python": PYTHON_VERSION, "platform": args.platform, "arch": args.arch,
                "requirements_sha256": hashlib.sha256(lock.read_bytes()).hexdigest()}
    uv_os = "windows" if args.platform == "win" else "macos"
    uv_arch = "aarch64" if args.arch == "arm64" else "x86_64"
    key = f"cpython-{PYTHON_VERSION}-{uv_os}-{uv_arch}-none"
    managed = ROOT / "runtime" / "managed"
    subprocess.run([uv, "python", "install", key, "--install-dir", str(managed), "--no-bin", "--no-registry"], check=True)
    source = managed / key
    staging = destination.with_name("python.building")
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(source, staging, symlinks=True)
    try:
        # uv on a Unix build host may add a Unix-only alias to a Windows distribution.
        # Windows launches python.exe directly; shipping that alias can break ZIP creation.
        alias = staging / "python"
        if args.platform == "win" and alias.is_symlink():
            alias.unlink()
        site = staging / ("Lib/site-packages" if args.platform == "win" else "lib/python3.11/site-packages")
        target = "x86_64-pc-windows-msvc" if args.platform == "win" else f"{uv_arch}-apple-darwin"
        # Wheel-only installation checks target compatibility even for a ZIP assembled on another OS.
        # uv and pip are build tools; the shipped interpreter does not install packages at startup.
        subprocess.run([uv, "pip", "install", "--python", sys.executable, "--python-version", PYTHON_VERSION,
                        "--python-platform", target, "--target", str(site), "--require-hashes", "--no-build",
                        "--link-mode", "copy", "--no-config", "-r", str(lock)], check=True)
        # Only Python modules are used. Generated CLI launchers embed the build interpreter's path.
        for name in ("bin", "Scripts"):
            if (site / name).is_dir():
                shutil.rmtree(site / name)
        (staging / "runtime.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        if destination.exists():
            shutil.rmtree(destination)
        staging.rename(destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)

    native_platform = "win" if sys.platform == "win32" else "mac"
    native_arch = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "x64"
    if (args.platform, args.arch) == (native_platform, native_arch):
        executable = destination / ("python.exe" if args.platform == "win" else "bin/python3")
        subprocess.run([str(executable), "-X", "utf8", "-c", "import ssl,sqlite3,httpx,lmfpd,numpy,zstandard; print('Bundled Python imports passed')"],
                       check=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    else:
        print("Cross-target runtime assembled; execution must be checked on the target OS.")
    print(f"Bundled runtime ready: {args.platform}-{args.arch}")


if __name__ == "__main__":
    main()
