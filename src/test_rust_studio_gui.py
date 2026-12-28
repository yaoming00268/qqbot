"""Regression tests for the pure native Rust egui GUI (`qqbot-studio`) and legacy GUI removal."""
from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import ast
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from runtime_paths import module_command

SRC = Path(__file__).resolve().parent


def _resolve_repo_root() -> Path:
    candidates = [SRC.parent]
    src_root_env = os.environ.get("QQBOT_TEST_SOURCE_ROOT", "").strip()
    if src_root_env:
        candidates.append(Path(src_root_env).resolve().parent)
    candidates.append(Path.cwd())
    for candidate in candidates:
        if candidate and (candidate / "Cargo.toml").is_file():
            return candidate
    raise AssertionError("Unable to locate repository root containing Cargo.toml")


class TestRustStudioGUI(unittest.TestCase):
    def test_legacy_python_gui_files_are_removed(self):
        self.assertFalse((SRC / "gui.py").exists())
        self.assertFalse((SRC / "ui").exists())
        self.assertFalse((SRC / "bilibili_browser.py").exists())
        self.assertFalse((SRC / "bilibili_desktop.py").exists())
        self.assertFalse((SRC / "conversation_studio.py").exists())

    def test_production_python_has_zero_legacy_gui_imports(self):
        forbidden = {"PySide6", "PyQt5", "PyQt6", "webview", "pywebview", "ui", "gui"}
        offenders = []
        for path in sorted(SRC.rglob("*.py")):
            rel = path.relative_to(SRC)
            if any(p in rel.parts for p in ("third_party", "__pycache__", "tests_e2e")):
                continue
            if path.name.startswith("test_"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0] in forbidden:
                            offenders.append(f"{rel}:{node.lineno}:import {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    if node.module.split(".")[0] in forbidden:
                        offenders.append(f"{rel}:{node.lineno}:from {node.module}")
        self.assertEqual(offenders, [], f"Legacy GUI imports still present: {offenders}")

    def test_rust_studio_crate_and_launcher_wired(self):
        repo = _resolve_repo_root()
        crate = repo / "crates" / "qqbot-studio"
        self.assertTrue((crate / "Cargo.toml").is_file())
        for rel in (
            "src/main.rs",
            "src/backend/mod.rs",
            "src/backend/daemon.rs",
            "src/backend/snapshot.rs",
            "src/backend/yaml.rs",
            "src/views/mod.rs",
            "src/views/dashboard.rs",
            "src/views/config.rs",
            "src/views/logs.rs",
            "src/views/maintenance.rs",
            "src/theme.rs",
            "src/fonts.rs",
        ):
            self.assertTrue((crate / rel).is_file(), f"Missing Rust GUI source: {rel}")

        cargo_toml = (crate / "Cargo.toml").read_text(encoding="utf-8")
        self.assertIn("eframe", cargo_toml)
        self.assertIn("egui", cargo_toml)
        self.assertIn("qqbot-core", cargo_toml)

        gui_bat = (repo / "run_gui.bat").read_text(encoding="utf-8")
        self.assertIn("qqbot_studio.exe", gui_bat)
        self.assertNotIn("gui.py", gui_bat)
        self.assertNotIn("QQBotStudio.exe", gui_bat)

    def test_module_command_gui_resolves_native_binary(self):
        bin_name = "qqbot_studio.exe" if os.name == "nt" else "qqbot_studio"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            rel_bin = root / "target" / "release" / bin_name
            rel_bin.parent.mkdir(parents=True)
            rel_bin.touch()
            with patch.object(sys, "frozen", False, create=True), patch.dict(
                os.environ, {"QQBOT_HOME": str(root)}
            ):
                cmd = module_command("gui")
                self.assertEqual(cmd, [str(rel_bin), "--home", str(root)])


if __name__ == "__main__":
    unittest.main()
