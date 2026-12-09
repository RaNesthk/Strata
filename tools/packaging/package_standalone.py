#!/usr/bin/env python3
"""Build a standalone, CLI-launched Strata distribution exposing the Desktop GUI over HTTP.

The standalone distribution bundles:
  * the built Desktop App React/Vite interface (`host/dist`) and zero-dependency App Host (`host/server`);
  * the pinned standalone Node.js v24.12.0 binary (`node/node`), SHA-256 verified against the official digest;
  * Strata Control + Terminal (`control/`), carrying CPython 3.12.15, hash-locked wheels, `strata.py`,
    `strata_cli` (including `strata gui`), `strata_control`, `serve`, `setup.py`, `tools/`, and `data/`;
  * standalone launchers (`bin/strata`, `bin/strata-gui`) requiring no Tauri/WebKitGTK, no system Node,
    and no system Python.

Usage:
    python3 tools/packaging/package_standalone.py --out dist
    python3 tools/packaging/package_standalone.py --out dist --no-archive
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
HOST_DIR = REPO / "app" / "host"
DESKTOP_TOML = REPO / "app" / "desktop" / "src-tauri" / "Cargo.toml"
STAGE_CONTROL = REPO / "app" / "desktop" / "scripts" / "stage-control.py"

sys.path.insert(0, str(HERE))
import package_terminal as pt  # noqa: E402

NODE_VERSION = "24.12.0"
NODE_BASE_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/"

#: Exact SHA-256 digests from nodejs.org SHASUMS256.txt (matching app/desktop/scripts/fetch-node.sh).
NODE_PINS = {
    "linux-x86_64": {
        "node_target": "linux-x64",
        "file": f"node-v{NODE_VERSION}-linux-x64.tar.gz",
        "sha256": "6159227e0af7d7c3c6bb2fa900452b04a6cb8841a702a79acc613209d70b04d0",
        "archive": "tar.gz",
        "root_dir": f"node-v{NODE_VERSION}-linux-x64",
        "bin": f"node-v{NODE_VERSION}-linux-x64/bin/node",
        "bin_dir": f"node-v{NODE_VERSION}-linux-x64/bin",
    },
    "linux-aarch64": {
        "node_target": "linux-arm64",
        "file": f"node-v{NODE_VERSION}-linux-arm64.tar.gz",
        "sha256": "9b2a2eeb98a8eb37361224e2a1d060300ad2dd143af58dfdb16de785df0f1228",
        "archive": "tar.gz",
        "root_dir": f"node-v{NODE_VERSION}-linux-arm64",
        "bin": f"node-v{NODE_VERSION}-linux-arm64/bin/node",
        "bin_dir": f"node-v{NODE_VERSION}-linux-arm64/bin",
    },
    "darwin-arm64": {
        "node_target": "darwin-arm64",
        "file": f"node-v{NODE_VERSION}-darwin-arm64.tar.gz",
        "sha256": "319f221adc5e44ff0ed57e8a441b2284f02b8dc6fc87b8eb92a6a93643fd8080",
        "archive": "tar.gz",
        "root_dir": f"node-v{NODE_VERSION}-darwin-arm64",
        "bin": f"node-v{NODE_VERSION}-darwin-arm64/bin/node",
        "bin_dir": f"node-v{NODE_VERSION}-darwin-arm64/bin",
    },
    "windows-x86_64": {
        "node_target": "win-x64",
        "file": f"node-v{NODE_VERSION}-win-x64.zip",
        "sha256": "9c125f61ae947b52e779095830f9cac267846a043ef7192183c84016aaad2812",
        "archive": "zip",
        "root_dir": f"node-v{NODE_VERSION}-win-x64",
        "bin": f"node-v{NODE_VERSION}-win-x64/node.exe",
        "bin_dir": f"node-v{NODE_VERSION}-win-x64",
    },
}


def app_version() -> str:
    pkg = HOST_DIR / "package.json"
    if pkg.is_file():
        data = json.loads(pkg.read_text(encoding="utf-8"))
        val = str(data.get("version") or "").strip()
        if val:
            return val
    if DESKTOP_TOML.is_file():
        m = re.search(r'^version\s*=\s*"([^"]+)"', DESKTOP_TOML.read_text(encoding="utf-8"), re.MULTILINE)
        if m:
            return m.group(1)
    return "0.0.0"


def fetch_node(target: str, cache: Path) -> Path:
    pin = NODE_PINS[target]
    archive = cache / pin["file"]
    url = NODE_BASE_URL + pin["file"]
    if not archive.exists():
        print(f"fetching pinned Node.js {NODE_VERSION} from {url}")
        part = archive.with_suffix(archive.suffix + ".part")
        urllib.request.urlretrieve(url, part)
        part.replace(archive)
    got = pt.sha256(archive)
    if got != pin["sha256"]:
        archive.unlink(missing_ok=True)
        raise SystemExit(
            f"Node.js archive {archive.name} sha256 mismatch\n"
            f"  expected {pin['sha256']}\n  got      {got}\nRefusing to package an unverified runtime."
        )
    return archive


def extract_node(archive: Path, target: str, dest: Path) -> tuple[Path, Path]:
    """Extract the Node.js toolchain into ``dest`` and return ``(node_binary, toolchain_bin_dir)``."""
    pin = NODE_PINS[target]
    dest.mkdir(parents=True, exist_ok=True)
    if pin["archive"] == "zip":
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(dest)
    else:
        with tarfile.open(archive) as tf:
            tf.extractall(dest, filter="data")
    node_bin = dest / pin["bin"]
    bin_dir = dest / pin["bin_dir"]
    if not node_bin.is_file():
        raise SystemExit(f"extracted Node.js archive did not produce {node_bin}")
    return node_bin, bin_dir


def build_host_ui(toolchain_bin: Path) -> None:
    env = dict(os.environ)
    env["PATH"] = str(toolchain_bin) + os.pathsep + env.get("PATH", "")
    npm_exe = str(toolchain_bin / ("npm.cmd" if os.name == "nt" else "npm"))
    if not (HOST_DIR / "node_modules").is_dir():
        print("installing app/host build dependencies (npm ci)")
        subprocess.run([npm_exe, "ci"], cwd=str(HOST_DIR), env=env, check=True)
    print("building desktop web UI (npm run build)")
    subprocess.run([npm_exe, "run", "build"], cwd=str(HOST_DIR), env=env, check=True)
    if not (HOST_DIR / "dist" / "index.html").is_file():
        raise SystemExit(f"app/host build did not produce {HOST_DIR / 'dist' / 'index.html'}")


def write_posix_launchers(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    strata_sh = """#!/bin/sh
# Standalone Strata CLI launcher (uses bundled Control Python and strata.py).
set -eu
self=$0
while [ -L "$self" ]; do
  dir=$(CDPATH= cd -- "$(dirname -- "$self")" && pwd -P)
  target=$(readlink "$self")
  case $target in
    /*) self=$target ;;
    *) self=$dir/$target ;;
  esac
done
HERE=$(CDPATH= cd -- "$(dirname -- "$self")" && pwd -P)
BUNDLE=$(CDPATH= cd -- "$HERE/.." && pwd -P)
export STRATA_STANDALONE_DIR="$BUNDLE"
export STRATA_CONTROL_DIR="$BUNDLE/control"
export PYTHONNOUSERSITE=1
unset PYTHONHOME PYTHONPATH VIRTUAL_ENV
exec "$BUNDLE/control/python/bin/python3" "$BUNDLE/control/strata.py" "$@"
"""
    gui_sh = """#!/bin/sh
# Standalone Strata Desktop GUI server launcher.
set -eu
self=$0
while [ -L "$self" ]; do
  dir=$(CDPATH= cd -- "$(dirname -- "$self")" && pwd -P)
  target=$(readlink "$self")
  case $target in
    /*) self=$target ;;
    *) self=$dir/$target ;;
  esac
done
HERE=$(CDPATH= cd -- "$(dirname -- "$self")" && pwd -P)
exec "$HERE/strata" gui "$@"
"""
    strata_path = bin_dir / "strata"
    gui_path = bin_dir / "strata-gui"
    strata_path.write_text(strata_sh, encoding="utf-8", newline="\n")
    gui_path.write_text(gui_sh, encoding="utf-8", newline="\n")
    strata_path.chmod(0o755)
    gui_path.chmod(0o755)


def write_windows_launchers(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    strata_cmd = """@echo off
setlocal
set "HERE=%~dp0"
for %%I in ("%HERE%..") do set "BUNDLE=%%~fI"
set "STRATA_STANDALONE_DIR=%BUNDLE%"
set "STRATA_CONTROL_DIR=%BUNDLE%\\control"
set "PYTHONNOUSERSITE=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "VIRTUAL_ENV="
"%BUNDLE%\\control\\python\\python.exe" "%BUNDLE%\\control\\strata.py" %*
exit /b %ERRORLEVEL%
"""
    gui_cmd = """@echo off
setlocal
call "%~dp0strata.cmd" gui %*
exit /b %ERRORLEVEL%
"""
    (bin_dir / "strata.cmd").write_text(strata_cmd, encoding="utf-8", newline="\r\n")
    (bin_dir / "strata-gui.cmd").write_text(gui_cmd, encoding="utf-8", newline="\r\n")


def _readme(version: str, target: str) -> str:
    win = target.startswith("windows")
    gui_cmd = ".\\bin\\strata-gui.cmd" if win else "./bin/strata-gui"
    cli_cmd = ".\\bin\\strata.cmd" if win else "./bin/strata"
    return f"""Strata Standalone {version} ({target})
{'=' * (len(version) + len(target) + 21)}

Self-contained Strata distribution exposing the Desktop App web GUI and API
through the CLI, without requiring Tauri, WebKitGTK, system Node.js, or system Python.

Included runtimes
-----------------
* Node.js v{NODE_VERSION} (node/) driving the App Host (host/server + host/dist)
* CPython {pt.PYTHON_VERSION} + hash-locked packages (control/) for Strata CLI and Control

Quick start
-----------
Start the local Desktop GUI server (default http://127.0.0.1:47831/):

    {gui_cmd}

Choose a custom bind address or port, or open a browser automatically:

    {gui_cmd} --host 127.0.0.1 --port 8791 --open
    {cli_cmd} gui --plan --json
    {cli_cmd} --help
"""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(REPO / "dist"), help="output directory (default: dist/)")
    ap.add_argument("--target", choices=sorted(NODE_PINS), default=None,
                    help="target platform (default: host platform)")
    ap.add_argument("--cache", default=str(Path.home() / ".cache" / "strata-packaging"),
                    help="download cache directory for pinned Node.js and CPython archives")
    ap.add_argument("--terminal-archive", type=Path, default=None,
                    help="reuse a prebuilt strata-terminal archive instead of building it")
    ap.add_argument("--wheelhouse", default=None,
                    help="install Python wheels from this folder (no network)")
    ap.add_argument("--harness-dir", type=Path, default=None,
                    help="optional staged DeepSeek Harness folder to bundle at harness/")
    ap.add_argument("--engine-dir", type=Path, default=None,
                    help="optional engine component folder to bundle under engine-bundle/")
    ap.add_argument("--commit", default=None, metavar="SHA",
                    help="git commit SHA to embed in Control")
    ap.add_argument("--skip-ui-build", action="store_true",
                    help="reuse existing app/host/dist instead of running npm run build")
    ap.add_argument("--no-archive", action="store_true",
                    help="produce only the unpacked standalone folder, skipping .tar.gz/.zip")
    ap.add_argument("--keep-staging", action="store_true",
                    help="keep the temporary build directory")
    args = ap.parse_args()

    target = args.target or pt.host_target()
    if target != pt.host_target():
        raise SystemExit(
            f"{target} must be built on {target} (host is {pt.host_target()}): "
            "Control wheels and Node.js runtime must match the build host."
        )

    commit = pt.build_commit(args.commit)
    version = app_version()
    name = f"strata-standalone-{version}-{target}"
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cache = Path(args.cache).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)

    node_archive = fetch_node(target, cache)
    staging = Path(tempfile.mkdtemp(prefix="strata-standalone-build-"))
    try:
        toolchain_dir = staging / "node-toolchain"
        node_bin, toolchain_bin = extract_node(node_archive, target, toolchain_dir)

        if not args.skip_ui_build:
            build_host_ui(toolchain_bin)
        elif not (HOST_DIR / "dist" / "index.html").is_file():
            raise SystemExit(f"--skip-ui-build given, but {HOST_DIR / 'dist' / 'index.html'} does not exist")

        root = staging / name
        root.mkdir(parents=True)

        # 1. Copy pinned Node.js binary
        node_dest_dir = root / "node"
        node_dest_dir.mkdir()
        node_dest = node_dest_dir / ("node.exe" if target.startswith("windows") else "node")
        shutil.copy2(node_bin, node_dest)
        if not target.startswith("windows"):
            node_dest.chmod(0o755)

        # 2. Copy built Desktop App UI + zero-dependency App Host server
        host_dest = root / "host"
        host_dest.mkdir()
        shutil.copytree(HOST_DIR / "dist", host_dest / "dist")
        shutil.copytree(
            HOST_DIR / "server",
            host_dest / "server",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
        )
        shutil.copy2(HOST_DIR / "package.json", host_dest / "package.json")

        # 3. Build/stage Control (CPython 3.12.15 + locked wheels + strata_cli + strata_control + serve)
        control_dest = root / "control"
        if args.terminal_archive is not None:
            term_archive = args.terminal_archive.resolve()
        else:
            term_work = staging / "terminal-work"
            term_work.mkdir()
            cmd = [
                sys.executable,
                str(HERE / "package_terminal.py"),
                "--out", str(term_work),
                "--target", target,
                "--cache", str(cache),
            ]
            if args.wheelhouse:
                cmd += ["--wheelhouse", str(Path(args.wheelhouse).resolve())]
            if commit:
                cmd += ["--commit", commit]
            print("building Strata Control/Terminal bundle")
            subprocess.run(cmd, cwd=str(REPO), check=True)
            archives = sorted(term_work.glob("strata-terminal-*.tar.gz")) + sorted(term_work.glob("strata-terminal-*.zip"))
            if len(archives) != 1:
                raise SystemExit(f"expected one terminal archive in {term_work}, found {archives}")
            term_archive = archives[0]

        print("staging Control component")
        subprocess.run(
            [sys.executable, str(STAGE_CONTROL), "--archive", str(term_archive), "--out", str(control_dest)],
            cwd=str(REPO),
            check=True,
        )

        # 4. Optional Harness or prebuilt engine component
        if args.harness_dir is not None:
            hsrc = args.harness_dir.resolve()
            if not hsrc.is_dir():
                raise SystemExit(f"--harness-dir does not exist: {hsrc}")
            shutil.copytree(hsrc, root / "harness", ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))

        if args.engine_dir is not None:
            esrc = args.engine_dir.resolve()
            if not esrc.is_dir():
                raise SystemExit(f"--engine-dir does not exist: {esrc}")
            shutil.copytree(esrc, root / "engine-bundle" / esrc.name)

        # 5. Standalone launchers + metadata
        if target.startswith("windows"):
            write_windows_launchers(root / "bin")
        else:
            write_posix_launchers(root / "bin")

        (root / "VERSION").write_text(version + "\n", encoding="utf-8")
        (root / "README.txt").write_text(_readme(version, target), encoding="utf-8")

        control_bundle = json.loads((control_dest / "BUNDLE.json").read_text(encoding="utf-8"))
        bundle_record = {
            "schema_version": 1,
            "component": "strata-standalone",
            "version": version,
            "target": target,
            "commit": commit,
            "node": {
                "version": NODE_VERSION,
                "archive": NODE_PINS[target]["file"],
                "sha256": NODE_PINS[target]["sha256"],
                "binary": node_dest.relative_to(root).as_posix(),
            },
            "control": {
                "version": control_bundle.get("version"),
                "python": control_bundle.get("python"),
                "lock": control_bundle.get("lock"),
            },
            "host": {
                "entry": "host/server/index.mjs",
                "dist": "host/dist",
                "ui_version": version,
            },
            "launchers": ["bin/strata.cmd", "bin/strata-gui.cmd"] if target.startswith("windows") else ["bin/strata", "bin/strata-gui"],
        }
        (root / "BUNDLE.json").write_text(json.dumps(bundle_record, indent=2) + "\n", encoding="utf-8")

        # Verify `bin/strata gui --plan --json` inside the staged bundle before publishing
        cli_launcher = root / "bin" / ("strata.cmd" if target.startswith("windows") else "strata")
        probe_argv = [str(cli_launcher), "gui", "--plan", "--json"]
        probe_cmd: list[str] | str = (
            'cmd.exe /d /s /c "' + subprocess.list2cmdline(probe_argv) + '"'
            if target.startswith("windows")
            else probe_argv
        )
        probe = subprocess.run(
            probe_cmd,
            capture_output=True,
            text=True,
            cwd=str(root),
            check=True,
            timeout=60,
        )
        plan_out = json.loads(probe.stdout)
        if not plan_out.get("ok") or not plan_out.get("node") or not os.path.samefile(plan_out["node"], node_dest):
            raise SystemExit(f"staged launcher probe failed: {probe.stdout}")

        unpacked_dest = out_dir / name
        if unpacked_dest.exists():
            shutil.rmtree(unpacked_dest)
        shutil.copytree(root, unpacked_dest, symlinks=True)
        print(f"\nstandalone folder: {unpacked_dest}")

        if not args.no_archive:
            archive_kind = "zip" if target.startswith("windows") else "tar.gz"
            archive_path = pt.write_archive(unpacked_dest, name, out_dir, archive_kind)
            digest = pt.sha256(archive_path)
            size = archive_path.stat().st_size
            manifest_path = out_dir / f"{name}.manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        **bundle_record,
                        "archive": archive_path.name,
                        "bytes": size,
                        "sha256": digest,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            print(f"archive:           {archive_path} ({size} bytes)")
            print(f"sha256:            {digest}")
            print(f"manifest:          {manifest_path}")

        return 0
    finally:
        if args.keep_staging:
            print(f"staging kept at {staging}")
        else:
            shutil.rmtree(staging, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
