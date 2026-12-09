"""``strata gui``: expose a local HTTP server with the Strata desktop app GUI.

Starts the App Host (``app/host/server/index.mjs``) on the bundled or installed
Node.js (>= 24.12) runtime, serving the built desktop web interface alongside the
host API (``/api/*`` and ``/v1/*``) in browser mode (no Tauri/WebKitGTK window).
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
import threading
import time
import webbrowser
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 47831
MIN_NODE_VERSION = (24, 12)
SHUTDOWN_TIMEOUT_S = 45.0

_LOOPBACK_RE = re.compile(r"^(?:localhost|127(?:\.\d{1,3}){3}|::1)$", re.IGNORECASE)
_NODE_VER_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?")


class GuiError(Exception):
    """Typed CLI error for ``strata gui`` with a deterministic exit code."""

    def __init__(self, message: str, code: int = 5) -> None:
        super().__init__(message)
        self.code = code


def add_parser(sp: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = sp.add_parser(
        "gui",
        help="start a local HTTP server exposing the Strata desktop GUI",
    )
    p.add_argument(
        "--host", "--bind",
        dest="host",
        default=None,
        metavar="ADDR",
        help=f"address to listen on (default: STRATA_BIND or {DEFAULT_HOST})",
    )
    p.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"port to listen on; 0 picks a free port (default: STRATA_PORT or {DEFAULT_PORT})",
    )
    p.add_argument(
        "--allowed-hosts",
        default=None,
        metavar="HOSTS",
        help="comma-separated Host names allowed in browser requests (sets STRATA_ALLOWED_HOSTS)",
    )
    p.add_argument(
        "--data-dir", "--home",
        dest="data_dir",
        default=None,
        metavar="DIR",
        help="Strata app data directory (sets STRATA_HOME)",
    )
    p.add_argument(
        "--models-dir",
        default=None,
        metavar="DIR",
        help="directory where models are stored (sets STRATA_MODELS_DIR)",
    )
    p.add_argument(
        "--workspace",
        default=None,
        metavar="DIR",
        help="default chat/agent workspace directory (sets STRATA_WORKSPACE)",
    )
    p.add_argument(
        "--demo",
        action="store_true",
        help="run in simulated demo mode instead of the packaged real-engine path",
    )
    p.add_argument(
        "--open",
        action="store_true",
        help="open the GUI URL in the default browser once the server is listening",
    )
    p.add_argument(
        "--plan",
        action="store_true",
        help="validate paths and print the resolved launch plan without starting",
    )
    p.add_argument(
        "--output",
        choices=("human", "json"),
        default="human",
        help="human output or JSON plan (requires --plan or --json)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="alias for --plan --output json",
    )
    p.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the human startup banner",
    )
    return p


def _strip_brackets(host: str) -> str:
    h = host.strip()
    if h.startswith("[") and h.endswith("]"):
        return h[1:-1]
    return h


def _is_loopback(host: str) -> bool:
    return bool(_LOOPBACK_RE.match(_strip_brackets(host)))


def _format_url(host: str, port: int) -> tuple[str, str]:
    """Return ``(browser_url, tcp_connect_host)`` for ``host`` and ``port``."""
    raw = _strip_brackets(host)
    if raw in ("0.0.0.0", "*", ""):
        connect = "127.0.0.1"
        display = "127.0.0.1"
    elif raw == "::":
        connect = "::1"
        display = "[::1]"
    elif ":" in raw:
        connect = raw
        display = f"[{raw}]"
    else:
        connect = raw
        display = raw
    return f"http://{display}:{port}/", connect


def _pick_free_port(host: str) -> int:
    raw = _strip_brackets(host)
    family = socket.AF_INET6 if ":" in raw and raw not in ("0.0.0.0", "*") else socket.AF_INET
    bind_addr = "127.0.0.1" if raw in ("", "*") else raw
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((bind_addr, 0))
        return int(sock.getsockname()[1])


def _is_control_dir(path: Path) -> bool:
    py = path / ("python/python.exe" if sys.platform == "win32" else "python/bin/python3")
    return py.is_file() and (path / "strata.py").is_file() and (path / "strata_control").is_dir()


def _parse_node_version(text: str) -> tuple[int, int, int] | None:
    m = _NODE_VER_RE.match(text.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _win_flags(flag_name: str) -> dict[str, int]:
    if os.name == "nt":
        val = getattr(subprocess, flag_name, 0)
        if val:
            return {"creationflags": val}
    return {}


def _probe_node(node_path: Path) -> tuple[str, tuple[int, int, int]]:
    try:
        done = subprocess.run(
            [str(node_path), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            **_win_flags("CREATE_NO_WINDOW"),
        )
    except OSError as exc:
        raise GuiError(f"Could not execute Node.js at {node_path}: {exc}", code=5) from exc
    except subprocess.TimeoutExpired as exc:
        raise GuiError(f"Timed out checking Node.js version at {node_path}.", code=5) from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        raise GuiError(
            f"Node.js at {node_path} failed --version (exit {done.returncode})"
            + (f": {detail}" if detail else "."),
            code=5,
        )
    raw_ver = (done.stdout or "").strip().splitlines()[0] if (done.stdout or "").strip() else ""
    parsed = _parse_node_version(raw_ver)
    if parsed is None:
        raise GuiError(f"Could not read Node.js version from {node_path}: {raw_ver!r}", code=5)
    if parsed[:2] < MIN_NODE_VERSION:
        raise GuiError(
            f"Node.js {raw_ver} at {node_path} is too old; Strata requires >= v{MIN_NODE_VERSION[0]}.{MIN_NODE_VERSION[1]}.0.",
            code=5,
        )
    return raw_ver, parsed


def _read_app_version(env: dict[str, str], bundle_root: Path | None, host_dir: Path) -> str:
    explicit = (env.get("STRATA_APP_VERSION") or "").strip()
    if explicit:
        return explicit
    if bundle_root is not None:
        ver_file = bundle_root / "VERSION"
        if ver_file.is_file():
            text = ver_file.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text
    pkg = host_dir / "package.json"
    if pkg.is_file():
        try:
            val = json.loads(pkg.read_text(encoding="utf-8")).get("version")
            if isinstance(val, str) and val.strip():
                return val.strip()
        except (OSError, ValueError):
            pass
    import strata_cli
    return strata_cli.PRODUCT_VERSION


def resolve_layout(env: dict[str, str] | None = None) -> dict[str, object]:
    """Locate host server, built UI dist, Control, and Node.js without downloading anything."""
    cur = dict(os.environ if env is None else env)
    cli_root = Path(__file__).resolve().parents[1]

    standalone_env = (cur.get("STRATA_STANDALONE_DIR") or "").strip()
    if standalone_env:
        bundle_root: Path | None = Path(standalone_env).resolve()
    elif (cli_root.parent / "host" / "server" / "index.mjs").is_file():
        bundle_root = cli_root.parent
    else:
        bundle_root = None

    host_env = (cur.get("STRATA_HOST_DIR") or "").strip()
    if host_env:
        host_dir = Path(host_env).resolve()
    elif bundle_root is not None and (bundle_root / "host" / "server" / "index.mjs").is_file():
        host_dir = bundle_root / "host"
    else:
        host_dir = (cli_root.parent / "app" / "host").resolve()

    host_entry = host_dir / "server" / "index.mjs"
    if not host_entry.is_file():
        raise GuiError(
            f"Strata App Host server was not found at {host_entry}. "
            "Run from a standalone Strata build, a source checkout, or set STRATA_HOST_DIR.",
            code=5,
        )

    dist_env = (cur.get("STRATA_DIST") or "").strip()
    dist_dir = Path(dist_env).resolve() if dist_env else (host_dir / "dist")
    if not (dist_dir / "index.html").is_file():
        raise GuiError(
            f"Built desktop GUI assets are missing at {dist_dir / 'index.html'}. "
            "Build the web UI first or package a standalone Strata distribution.",
            code=5,
        )

    control_dir: Path | None = None
    explicit_control = (cur.get("STRATA_CONTROL_DIR") or "").strip()
    control_candidates: list[Path] = []
    if explicit_control:
        control_candidates.append(Path(explicit_control).resolve())
    if bundle_root is not None:
        control_candidates.append(bundle_root / "control")
    control_candidates.append(cli_root)
    control_candidates.append(cli_root.parent / "app" / "desktop" / "src-tauri" / "resources" / "control")
    for cand in control_candidates:
        if _is_control_dir(cand):
            control_dir = cand
            break

    exe_name = "node.exe" if sys.platform == "win32" else "node"
    node_env = (cur.get("STRATA_NODE") or "").strip()
    node_bin: Path | None = None
    if node_env:
        cand = Path(node_env).expanduser().resolve()
        if not cand.is_file():
            raise GuiError(f"STRATA_NODE={node_env} does not exist.", code=5)
        node_bin = cand
    else:
        node_candidates: list[Path] = []
        if bundle_root is not None:
            node_candidates.append(bundle_root / "node" / exe_name)
        node_candidates.append(cli_root.parent / "app" / "desktop" / "src-tauri" / "resources" / "node" / exe_name)
        for cand in node_candidates:
            if cand.is_file():
                node_bin = cand
                break
        if node_bin is None:
            which_node = shutil.which("node", path=cur.get("PATH"))
            if which_node:
                node_bin = Path(which_node).resolve()

    if node_bin is None:
        raise GuiError(
            f"No Node.js >= {MIN_NODE_VERSION[0]}.{MIN_NODE_VERSION[1]} runtime was found. "
            "Use a standalone Strata build (which bundles Node.js) or set STRATA_NODE.",
            code=5,
        )
    node_version_str, _ = _probe_node(node_bin)
    app_version = _read_app_version(cur, bundle_root, host_dir)

    return {
        "bundle_root": bundle_root,
        "host_dir": host_dir,
        "host_entry": host_entry,
        "dist_dir": dist_dir,
        "control_dir": control_dir,
        "node_bin": node_bin,
        "node_version": node_version_str,
        "app_version": app_version,
    }


def build_host_env(
    layout: dict[str, object],
    *,
    host: str,
    port: int,
    demo: bool = False,
    data_dir: str | None = None,
    models_dir: str | None = None,
    workspace: str | None = None,
    allowed_hosts: str | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["NODE_ENV"] = "production"
    env["STRATA_PORT"] = str(port)
    env["STRATA_BIND"] = _strip_brackets(host)
    env["STRATA_DIST"] = str(layout["dist_dir"])
    env["STRATA_UI_MODE"] = "browser"
    env["STRATA_UI_REASON"] = "chosen"
    env["STRATA_APP_VERSION"] = str(layout["app_version"])
    env["STRATA_EXIT_WITH_PARENT"] = "1"

    if demo:
        env["STRATA_REAL_ENGINE"] = "0"
        env.pop("STRATA_PACKAGED", None)
    else:
        env["STRATA_PACKAGED"] = "1"
        env["STRATA_REAL_ENGINE"] = "1"
        env["STRATA_NO_ACQUIRE"] = "1"

    control_dir = layout.get("control_dir")
    if control_dir is not None:
        env["STRATA_CONTROL_DIR"] = str(control_dir)

    bundle_root = layout.get("bundle_root")
    if isinstance(bundle_root, Path):
        if (bundle_root / "harness").is_dir() and not env.get("STRATA_HARNESS_DIR"):
            env["STRATA_HARNESS_DIR"] = str(bundle_root / "harness")
        if (bundle_root / "engine-bundle").is_dir() and not env.get("STRATA_ENGINE_BUNDLE_DIR"):
            env["STRATA_ENGINE_BUNDLE_DIR"] = str(bundle_root / "engine-bundle")

    if data_dir:
        env["STRATA_HOME"] = str(Path(data_dir).expanduser().resolve())
    if models_dir:
        env["STRATA_MODELS_DIR"] = str(Path(models_dir).expanduser().resolve())
    if workspace:
        env["STRATA_WORKSPACE"] = str(Path(workspace).expanduser().resolve())
    if allowed_hosts:
        env["STRATA_ALLOWED_HOSTS"] = allowed_hosts

    return env


def _fail(message: str, code: int, machine: bool) -> int:
    if machine:
        print(json.dumps({"schema_version": 1, "ok": False, "error": {"code": code, "message": message}}, ensure_ascii=False))
    else:
        print(f"strata: {message}", file=sys.stderr)
    return code


def _open_when_ready(url: str, connect_host: str, port: int, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and proc.poll() is None:
        try:
            with socket.create_connection((connect_host, port), timeout=0.25):
                webbrowser.open(url)
                return
        except OSError:
            time.sleep(0.15)


def run(a: argparse.Namespace) -> int:
    if getattr(a, "json", False):
        a.plan = True
        a.output = "json"
    machine = a.output == "json"

    if machine and not a.plan:
        return _fail("strata gui --output json requires --plan (or use --json).", 2, True)

    host = (a.host if a.host is not None else os.environ.get("STRATA_BIND") or DEFAULT_HOST).strip() or DEFAULT_HOST
    if a.port is not None:
        port = a.port
    else:
        raw_port = (os.environ.get("STRATA_PORT") or str(DEFAULT_PORT)).strip()
        try:
            port = int(raw_port)
        except ValueError:
            return _fail(f"STRATA_PORT={raw_port!r} is not a valid port number.", 2, machine)
    if port < 0 or port > 65535:
        return _fail(f"Port {port} is out of range (expected 0..65535).", 2, machine)

    try:
        layout = resolve_layout()
    except GuiError as exc:
        return _fail(str(exc), exc.code, machine)

    if port == 0:
        try:
            port = _pick_free_port(host)
        except OSError as exc:
            return _fail(f"Could not allocate a free port on {host}: {exc}", 5, machine)

    url, connect_host = _format_url(host, port)
    host_env = build_host_env(
        layout,
        host=host,
        port=port,
        demo=bool(a.demo),
        data_dir=a.data_dir,
        models_dir=a.models_dir,
        workspace=a.workspace,
        allowed_hosts=a.allowed_hosts,
    )

    plan_payload = {
        "schema_version": 1,
        "ok": True,
        "url": url,
        "host": _strip_brackets(host),
        "port": port,
        "demo": bool(a.demo),
        "app_version": layout["app_version"],
        "node": str(layout["node_bin"]),
        "node_version": layout["node_version"],
        "host_entry": str(layout["host_entry"]),
        "dist_dir": str(layout["dist_dir"]),
        "control_dir": str(layout["control_dir"]) if layout["control_dir"] else None,
        "bundle_root": str(layout["bundle_root"]) if layout["bundle_root"] else None,
    }

    if a.plan:
        if machine:
            print(json.dumps(plan_payload, indent=2, ensure_ascii=False))
        else:
            print(f"URL:         {url}")
            print(f"Mode:        {'demo (simulated)' if a.demo else 'real (packaged Control)'}")
            print(f"Node:        {layout['node_bin']} ({layout['node_version']})")
            print(f"Host server: {layout['host_entry']}")
            print(f"Desktop UI:  {layout['dist_dir']}")
            print(f"Control:     {layout['control_dir'] or 'none (source checkout)'}")
        return 0

    if not _is_loopback(host):
        print(
            f"strata: warning: binding GUI host on {_strip_brackets(host)}:{port} exposes desktop host controls beyond loopback.",
            file=sys.stderr,
        )

    if not a.quiet:
        ctrl_text = str(layout["control_dir"]) if layout["control_dir"] else "source checkout (no bundled Control)"
        print(f"Strata Desktop GUI  ·  {url}")
        print(f"Control             ·  {ctrl_text}")
        print("Stop with Ctrl+C or choose Quit Strata in the GUI menu.", flush=True)

    cmd = [str(layout["node_bin"]), str(layout["host_entry"]), "--dist", str(layout["dist_dir"])]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(layout["host_dir"]),
            env=host_env,
            stdin=subprocess.DEVNULL,
            **_win_flags("CREATE_NEW_PROCESS_GROUP"),
        )
    except OSError as exc:
        return _fail(f"Could not start the Strata App Host: {exc}", 5, False)

    if a.open:
        threading.Thread(target=_open_when_ready, args=(url, connect_host, port, proc), daemon=True).start()

    interrupted_sig: list[int] = []
    in_main_thread = threading.current_thread() is threading.main_thread()
    old_sigint = signal.getsignal(signal.SIGINT) if in_main_thread else None
    old_sigterm = signal.getsignal(signal.SIGTERM) if in_main_thread and hasattr(signal, "SIGTERM") else None

    def _forward_signal(signum: int, _frame) -> None:
        if not interrupted_sig:
            interrupted_sig.append(signum)
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    if in_main_thread:
        signal.signal(signal.SIGINT, _forward_signal)
        if old_sigterm is not None:
            signal.signal(signal.SIGTERM, _forward_signal)

    def _signal_exit_code(rc: int) -> int:
        sig = interrupted_sig[0]
        if sig == signal.SIGINT and rc != 0:
            return 130
        return 0 if rc in (0, -signal.SIGINT, -getattr(signal, "SIGTERM", 15)) else rc

    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                return _signal_exit_code(rc) if interrupted_sig else rc
            if interrupted_sig:
                try:
                    rc = proc.wait(timeout=SHUTDOWN_TIMEOUT_S)
                    return _signal_exit_code(rc)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    return 130 if interrupted_sig[0] == signal.SIGINT else 1
            time.sleep(0.15)
    finally:
        if in_main_thread:
            if old_sigint is not None:
                signal.signal(signal.SIGINT, old_sigint)
            if old_sigterm is not None:
                signal.signal(signal.SIGTERM, old_sigterm)
