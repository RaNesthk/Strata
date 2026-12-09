#!/usr/bin/env python3
"""Clean-room smoke test for a standalone Strata build (archive or unpacked directory).

Extracts or copies the standalone distribution into a temporary directory whose path
contains a space, scrubs PATH so neither system Python nor system Node.js is visible,
sets a dead HTTP proxy and an isolated sandbox profile, and verifies:
  1. `bin/strata --version` uses the bundled Python interpreter.
  2. `bin/strata gui --plan --json` resolves bundled node, host, dist, and control.
  3. `bin/strata-gui` starts the HTTP server serving the built desktop GUI (`/`,
     `/assets/*`) and APIs (`/api/health`, `/api/app/mode`, `/api/control/status`,
     `/api/setup`, `/api/hardware`), and cleanly shuts down via `POST /api/app/quit`
     with the injected `x-strata-token`.
  4. A second `bin/strata-gui` instance shuts down cleanly on `SIGTERM` without
     leaving a bound port or orphan host process.

Usage:
    python3 tools/packaging/smoke_standalone.py dist/strata-standalone-0.2.29-linux-x86_64.tar.gz
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def materialize(target: Path, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    if target.is_dir():
        out = dest / target.name
        shutil.copytree(target, out, symlinks=True)
        return out
    if target.suffix == ".zip":
        with zipfile.ZipFile(target) as zf:
            zf.extractall(dest)
    else:
        with tarfile.open(target) as tf:
            tf.extractall(dest, filter="data")
    roots = [p for p in dest.iterdir() if p.is_dir()]
    if len(roots) != 1:
        raise SystemExit(f"expected one directory in {target}, found {[p.name for p in roots]}")
    return roots[0]


def clean_env(sandbox: Path) -> dict[str, str]:
    home = sandbox / "home"
    for d in (
        home,
        sandbox / "tmp",
        sandbox / "strata-home",
        sandbox / "strata-data",
        sandbox / "documents",
        sandbox / "models",
        sandbox / "workspace",
        sandbox / "components",
    ):
        d.mkdir(parents=True, exist_ok=True)

    if os.name == "nt":
        system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        ps_dir = system32 / "WindowsPowerShell" / "v1.0"
        home_str = str(home)
        env = {
            "PATH": f"{system32};{ps_dir}",
            "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
            "SystemDrive": os.environ.get("SystemDrive", "C:"),
            "COMSPEC": os.environ.get("COMSPEC", ""),
            "TEMP": str(sandbox / "tmp"),
            "TMP": str(sandbox / "tmp"),
            "USERPROFILE": home_str,
            "HOMEDRIVE": home_str[:2],
            "HOMEPATH": home_str[2:],
            "APPDATA": str(home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(home / "AppData" / "Local"),
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        }
    else:
        minimal = sandbox / "minbin"
        minimal.mkdir(parents=True, exist_ok=True)
        for tool in ("dirname", "readlink", "cat", "uname", "basename", "sh"):
            found = shutil.which(tool)
            if found and not (minimal / tool).exists():
                (minimal / tool).symlink_to(found)
        env = {
            "PATH": str(minimal),
            "HOME": str(home),
            "TMPDIR": str(sandbox / "tmp"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "LANG": "C.UTF-8",
        }

    env.update({
        "STRATA_HOME": str(sandbox / "strata-home"),
        "STRATA_DATA_DIR": str(sandbox / "strata-data"),
        "STRATA_DOCUMENTS_DIR": str(sandbox / "documents"),
        "STRATA_MODELS_DIR": str(sandbox / "models"),
        "STRATA_WORKSPACE": str(sandbox / "workspace"),
        "STRATA_COMPONENTS_DIR": str(sandbox / "components"),
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost",
        "PIP_NO_INDEX": "1",
    })
    return env


def as_command(args: list[str]) -> list[str] | str:
    if os.name != "nt":
        return args
    return 'cmd.exe /d /s /c "' + subprocess.list2cmdline(args) + '"'


def http_req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 15.0,
) -> tuple[int, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    with opener.open(req, timeout=timeout) as resp:
        return int(resp.status), resp.read().decode("utf-8", "replace")


def wait_for_health(port: int, proc: subprocess.Popen, timeout: float = 45.0) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and proc.poll() is None:
        try:
            status, body = http_req(f"http://127.0.0.1:{port}/api/health", timeout=2.0)
            if status == 200:
                return json.loads(body)
        except Exception:
            time.sleep(0.25)
    return None


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _same_path(a: str | Path | None, b: Path) -> bool:
    if not a:
        return False
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", help="path to standalone archive (.tar.gz/.zip) or unpacked standalone folder")
    ap.add_argument("--json", help="optional path to write the JSON smoke report")
    ap.add_argument("--keep", action="store_true", help="keep the temporary sandbox directory")
    args = ap.parse_args()

    target = Path(args.target).resolve()
    sandbox = Path(tempfile.mkdtemp(prefix="strata standalone smoke "))
    results: dict = {"target": target.name, "sandbox_has_space": " " in str(sandbox), "checks": {}}
    ok = True
    proc1: subprocess.Popen | None = None
    proc2: subprocess.Popen | None = None

    def check(name: str, cond: bool, **info) -> None:
        nonlocal ok
        results["checks"][name] = {"ok": bool(cond), **info}
        ok &= bool(cond)
        print(("PASS " if cond else "FAIL ") + name)

    try:
        root = materialize(target, sandbox / "extract").resolve()
        env = clean_env(sandbox)
        results["root"] = str(root)
        expected_version = (root / "VERSION").read_text(encoding="utf-8").strip()

        strata_bin = root / "bin" / ("strata.cmd" if os.name == "nt" else "strata")
        gui_bin = root / "bin" / ("strata-gui.cmd" if os.name == "nt" else "strata-gui")
        expected_node = root / "node" / ("node.exe" if os.name == "nt" else "node")
        expected_py = root / "control" / ("python/python.exe" if os.name == "nt" else "python/bin/python3")

        leaked = [name for name in ("python", "python3", "py", "node", "npm") if shutil.which(name, path=env["PATH"])]
        check("clean-path-no-system-python-or-node", not leaked, leaked=leaked)

        r_ver = subprocess.run(as_command([str(strata_bin), "--version"]), env=env, cwd=str(root), capture_output=True, text=True, timeout=60)
        py_tail = f"{root.name}{os.sep}control{os.sep}python".lower()
        py_inside = py_tail in r_ver.stdout.lower().replace("/", os.sep)
        check("strata-version-bundled-python", r_ver.returncode == 0 and r_ver.stdout.startswith("strata ") and py_inside,
              rc=r_ver.returncode, output=r_ver.stdout.strip(), stderr=r_ver.stderr.strip()[:200])

        r_plan = subprocess.run(as_command([str(strata_bin), "gui", "--plan", "--json"]), env=env, cwd=str(root), capture_output=True, text=True, timeout=60)
        plan = {}
        try:
            plan = json.loads(r_plan.stdout)
        except ValueError:
            pass
        node_inside = _same_path(plan.get("node"), expected_node)
        ctrl_inside = _same_path(plan.get("control_dir"), root / "control")
        host_inside = _same_path(plan.get("host_entry"), root / "host" / "server" / "index.mjs")
        dist_inside = _same_path(plan.get("dist_dir"), root / "host" / "dist")
        check(
            "gui-plan-json",
            r_plan.returncode == 0 and plan.get("ok") is True and node_inside and ctrl_inside and host_inside and dist_inside,
            rc=r_plan.returncode,
            plan=plan,
            stderr=r_plan.stderr.strip()[:300],
        )

        # 3. Start GUI server and verify HTTP endpoints + UI + token + clean Quit Strata
        port1 = free_port()
        log1 = sandbox / "gui1.log"
        with log1.open("wb") as lf:
            proc1 = subprocess.Popen(
                as_command([str(gui_bin), "--host", "127.0.0.1", "--port", str(port1)]),
                env=env,
                cwd=str(root),
                stdout=lf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        health = wait_for_health(port1, proc1)
        check("gui-health", health is not None and health.get("ok") is True,
              port=port1, health=health, log=log1.read_text(errors="replace")[-800:] if health is None else "")

        if health is not None:
            base = f"http://127.0.0.1:{port1}"

            st_mode, body_mode = http_req(f"{base}/api/app/mode")
            mode_json = json.loads(body_mode)
            check("api-app-mode", st_mode == 200 and mode_json.get("mode") == "browser" and mode_json.get("canQuit") is True,
                  status=st_mode, body=mode_json)

            st_ctl, body_ctl = http_req(f"{base}/api/control/status")
            ctl_json = json.loads(body_ctl)
            ctl_py = str(((ctl_json.get("control") or {}).get("python")) or "")
            check(
                "api-control-status",
                st_ctl == 200
                and ctl_json.get("packaged") is True
                and (ctl_json.get("acquisition") or {}).get("forbidden") is True
                and _same_path(ctl_py, expected_py),
                status=st_ctl,
                packaged=ctl_json.get("packaged"),
                acquisition=ctl_json.get("acquisition"),
                control_python=ctl_py,
            )

            st_setup, body_setup = http_req(f"{base}/api/setup")
            setup_json = json.loads(body_setup)
            got_ver = (setup_json.get("app") or {}).get("version")
            check("api-setup-version", st_setup == 200 and got_ver == expected_version and got_ver != "dev",
                  status=st_setup, version=got_ver, expected=expected_version)

            st_hw, body_hw = http_req(f"{base}/api/hardware")
            hw_json = json.loads(body_hw)
            cores = ((hw_json.get("cpu") or {}).get("cores")) or 0
            check("api-hardware", st_hw == 200 and cores > 0, status=st_hw, cores=cores)

            st_html, html = http_req(f"{base}/")
            m_tok = re.search(r'<meta\s+name=["\']strata-token["\']\s+content=["\']([0-9a-f]+)["\']', html, re.IGNORECASE)
            m_asset = re.search(r'(?:src|href)=["\'](/assets/[^"\']+)["\']', html)
            check(
                "gui-index-html-and-token",
                st_html == 200 and m_tok is not None and m_asset is not None,
                status=st_html,
                has_token=m_tok is not None,
                asset=m_asset.group(1) if m_asset else None,
            )

            if m_asset:
                st_asset, _ = http_req(f"{base}{m_asset.group(1)}")
                check("gui-built-asset", st_asset == 200, status=st_asset, asset=m_asset.group(1))

            if m_tok:
                token = m_tok.group(1)
                st_quit, body_quit = http_req(
                    f"{base}/api/app/quit",
                    method="POST",
                    headers={
                        "Origin": f"http://127.0.0.1:{port1}",
                        "x-strata-client": "ui",
                        "x-strata-token": token,
                    },
                    body=b"{}",
                )
                rc1 = proc1.wait(timeout=30)
                check("gui-clean-quit-via-api", st_quit == 202 and rc1 == 0, status=st_quit, rc=rc1, body=body_quit)

        # 4. Second instance: verify clean shutdown via SIGTERM (POSIX) / taskkill (Windows) and port release
        port2 = free_port()
        log2 = sandbox / "gui2.log"
        with log2.open("wb") as lf:
            proc2 = subprocess.Popen(
                as_command([str(gui_bin), "--host", "127.0.0.1", "--port", str(port2), "--quiet"]),
                env=env,
                cwd=str(root),
                stdout=lf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        health2 = wait_for_health(port2, proc2)
        if health2 is not None:
            if os.name == "nt":
                kill_tree(proc2)
                rc2 = proc2.returncode
                shutdown_ok = True
            else:
                proc2.send_signal(signal.SIGTERM)
                rc2 = proc2.wait(timeout=30)
                shutdown_ok = rc2 == 0
            # Confirm port2 is released (no orphan Node process holding it)
            port_released = False
            for _ in range(50):
                try:
                    with socket.socket() as s:
                        s.bind(("127.0.0.1", port2))
                        port_released = True
                        break
                except OSError:
                    time.sleep(0.1)
            check("gui-clean-sigterm-shutdown", shutdown_ok and port_released, rc=rc2, port_released=port_released)
        else:
            check("gui-clean-sigterm-shutdown", False, reason="second instance never became healthy",
                  log=log2.read_text(errors="replace")[-600:])
    finally:
        for p in (proc1, proc2):
            if p is not None:
                kill_tree(p)
        if not args.keep:
            shutil.rmtree(sandbox, ignore_errors=True)

    results["ok"] = ok
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print("STANDALONE SMOKE " + ("OK" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
