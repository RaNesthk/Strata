"""Tests for ``strata gui`` and standalone bundle layout resolution."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from strata_cli import cli, completion, gui_cmd  # noqa: E402


def _write_fake_node(path: Path, version_text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path.write_text(f"@echo off\r\necho {version_text}\r\n", encoding="utf-8")
    else:
        path.write_text(f"#!/bin/sh\necho '{version_text}'\n", encoding="utf-8")
        path.chmod(0o755)


def _make_standalone_tree(base: Path, *, with_dist: bool = True, node_version: str = "v24.12.0") -> Path:
    bundle = base / "strata-standalone"
    (bundle / "host" / "server").mkdir(parents=True)
    (bundle / "host" / "server" / "index.mjs").write_text("// stub\n", encoding="utf-8")
    (bundle / "host" / "package.json").write_text('{"name":"strata","version":"0.2.29"}\n', encoding="utf-8")
    if with_dist:
        (bundle / "host" / "dist").mkdir(parents=True)
        (bundle / "host" / "dist" / "index.html").write_text("<html><head></head><body></body></html>\n", encoding="utf-8")

    ctrl = bundle / "control"
    py = ctrl / ("python/python.exe" if os.name == "nt" else "python/bin/python3")
    py.parent.mkdir(parents=True)
    py.write_text("", encoding="utf-8")
    (ctrl / "strata.py").write_text("", encoding="utf-8")
    (ctrl / "strata_control").mkdir()

    (bundle / "VERSION").write_text("0.2.29\n", encoding="utf-8")
    node_name = "node.cmd" if os.name == "nt" else "node"
    _write_fake_node(bundle / "node" / node_name, node_version)
    return bundle


def _run_cli(argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env, clear=True):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class GuiCommandTests(unittest.TestCase):
    def test_plan_json_detects_standalone_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = _make_standalone_tree(Path(tmp))
            node_name = "node.cmd" if os.name == "nt" else "node"
            env = {
                "PATH": os.environ.get("PATH", ""),
                "STRATA_STANDALONE_DIR": str(bundle),
                "STRATA_NODE": str(bundle / "node" / node_name),
            }
            code, out, err = _run_cli(["gui", "--plan", "--json"], env)
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertTrue(data["ok"])
            self.assertEqual(data["url"], "http://127.0.0.1:47831/")
            self.assertEqual(data["port"], 47831)
            self.assertEqual(data["app_version"], "0.2.29")
            self.assertEqual(data["node_version"], "v24.12.0")
            self.assertEqual(Path(data["host_entry"]), (bundle / "host" / "server" / "index.mjs").resolve())
            self.assertEqual(Path(data["dist_dir"]), (bundle / "host" / "dist").resolve())
            self.assertEqual(Path(data["control_dir"]), (bundle / "control").resolve())

    def test_port_zero_allocates_ephemeral_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = _make_standalone_tree(Path(tmp))
            node_name = "node.cmd" if os.name == "nt" else "node"
            env = {
                "PATH": os.environ.get("PATH", ""),
                "STRATA_STANDALONE_DIR": str(bundle),
                "STRATA_NODE": str(bundle / "node" / node_name),
            }
            code, out, err = _run_cli(["gui", "--port", "0", "--host", "0.0.0.0", "--json"], env)
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertGreater(data["port"], 0)
            self.assertEqual(data["host"], "0.0.0.0")
            self.assertEqual(data["url"], f"http://127.0.0.1:{data['port']}/")

    def test_build_host_env_real_vs_demo_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = _make_standalone_tree(root)
            node_name = "node.cmd" if os.name == "nt" else "node"
            layout = gui_cmd.resolve_layout({
                "STRATA_STANDALONE_DIR": str(bundle),
                "STRATA_NODE": str(bundle / "node" / node_name),
            })

            real_env = gui_cmd.build_host_env(
                layout,
                host="127.0.0.1",
                port=8791,
                demo=False,
                data_dir=str(root / "data"),
                models_dir=str(root / "models"),
                workspace=str(root / "ws"),
                allowed_hosts="strata.local",
                base_env={},
            )
            self.assertEqual(real_env["STRATA_PACKAGED"], "1")
            self.assertEqual(real_env["STRATA_REAL_ENGINE"], "1")
            self.assertEqual(real_env["STRATA_NO_ACQUIRE"], "1")
            self.assertEqual(real_env["STRATA_UI_MODE"], "browser")
            self.assertEqual(real_env["STRATA_UI_REASON"], "chosen")
            self.assertEqual(real_env["STRATA_PORT"], "8791")
            self.assertEqual(real_env["STRATA_BIND"], "127.0.0.1")
            self.assertEqual(real_env["STRATA_ALLOWED_HOSTS"], "strata.local")
            self.assertEqual(Path(real_env["STRATA_HOME"]), (root / "data").resolve())
            self.assertEqual(Path(real_env["STRATA_MODELS_DIR"]), (root / "models").resolve())
            self.assertEqual(Path(real_env["STRATA_WORKSPACE"]), (root / "ws").resolve())
            self.assertEqual(Path(real_env["STRATA_CONTROL_DIR"]), (bundle / "control").resolve())

            demo_env = gui_cmd.build_host_env(
                layout,
                host="[::1]",
                port=47831,
                demo=True,
                base_env={"STRATA_PACKAGED": "1"},
            )
            self.assertNotIn("STRATA_PACKAGED", demo_env)
            self.assertEqual(demo_env["STRATA_REAL_ENGINE"], "0")
            self.assertEqual(demo_env["STRATA_BIND"], "::1")

    def test_missing_dist_returns_exit_5(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = _make_standalone_tree(Path(tmp), with_dist=False)
            node_name = "node.cmd" if os.name == "nt" else "node"
            env = {
                "PATH": os.environ.get("PATH", ""),
                "STRATA_STANDALONE_DIR": str(bundle),
                "STRATA_NODE": str(bundle / "node" / node_name),
            }
            code, out, _ = _run_cli(["gui", "--plan", "--json"], env)
            self.assertEqual(code, 5)
            payload = json.loads(out)
            self.assertFalse(payload["ok"])
            self.assertIn("index.html", payload["error"]["message"])

    def test_old_or_missing_node_returns_exit_5(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = _make_standalone_tree(Path(tmp), node_version="v22.23.5")
            node_name = "node.cmd" if os.name == "nt" else "node"
            env = {
                "PATH": os.environ.get("PATH", ""),
                "STRATA_STANDALONE_DIR": str(bundle),
                "STRATA_NODE": str(bundle / "node" / node_name),
            }
            code, out, _ = _run_cli(["gui", "--plan", "--json"], env)
            self.assertEqual(code, 5)
            payload = json.loads(out)
            self.assertFalse(payload["ok"])
            self.assertIn("too old", payload["error"]["message"])

            env["STRATA_NODE"] = str(Path(tmp) / "missing-node")
            code2, out2, _ = _run_cli(["gui", "--plan", "--json"], env)
            self.assertEqual(code2, 5)
            self.assertIn("does not exist", json.loads(out2)["error"]["message"])

    def test_output_json_without_plan_returns_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = _make_standalone_tree(Path(tmp))
            node_name = "node.cmd" if os.name == "nt" else "node"
            env = {
                "PATH": os.environ.get("PATH", ""),
                "STRATA_STANDALONE_DIR": str(bundle),
                "STRATA_NODE": str(bundle / "node" / node_name),
            }
            code, out, _ = _run_cli(["gui", "--output", "json"], env)
            self.assertEqual(code, 2)
            self.assertIn("--plan", json.loads(out)["error"]["message"])

    def test_completion_includes_gui_command(self):
        script = completion.bash_script(cli.parser())
        self.assertIn("gui", script)
        self.assertIn('"/gui"', script)
        self.assertIn("--allowed-hosts", script)


if __name__ == "__main__":
    unittest.main()
