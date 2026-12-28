"""A portable release must be complete, unchanged, and free of home data."""
from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from unittest.mock import patch
from maintenance import build_runtime
from maintenance.package_runtime import EXECUTABLES, package, verify_package


class PortableDistributionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        payloads = {name: b"frozen-fixture" for name in EXECUTABLES}
        payloads.update({"config.yaml.example": b'bot:\n  mode: "official"\nagent:\n  actors: {}\n',
                         "README.md": b"original runtime instructions",
                         "_internal/runtime.dll": b"dependency",
                         "_internal/rapidocr_onnxruntime/config.yaml": b"static OCR model settings"})
        rows = []
        for name, data in payloads.items():
            target = self.runtime / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            rows.append({"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        self.manifest_path = self.runtime / "build-manifest.json"
        self.manifest = {"home_data_bundled": False, "files": rows}
        self.save_manifest()
        self.output = self.root / "portable.zip"

    def save_manifest(self):
        self.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def build(self):
        return package(self.runtime, self.output, "QQBot-test", b"portable instructions")

    def test_round_trip_preserves_binaries_and_separates_the_agent_template(self):
        result = self.build()
        manifest = verify_package(self.output)
        self.assertFalse(manifest["home_data_bundled"])
        self.assertEqual(result["sha256"], hashlib.sha256(self.output.read_bytes()).hexdigest())
        self.assertTrue(self.output.with_suffix(".zip.sha256").is_file())
        with zipfile.ZipFile(self.output) as saved:
            for name in EXECUTABLES:
                self.assertEqual(saved.read("QQBot-test/" + name), b"frozen-fixture")
            self.assertIn(b'"official"', saved.read("QQBot-test/config.yaml.example"))
            self.assertIn(b'"agent"', saved.read("QQBot-test/config.agent.yaml.example"))
            self.assertNotIn("QQBot-test/data/config.yaml", saved.namelist())

    def test_refuses_modified_binary(self):
        (self.runtime / "QQBot.exe").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_refuses_even_an_unlisted_home_file(self):
        (self.runtime / "config.yaml").write_text("secret: private", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unlisted"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_refuses_home_file_even_if_added_to_build_manifest(self):
        data = b"secret: private"
        (self.runtime / "config.yaml").write_bytes(data)
        self.manifest["files"].append({"path": "config.yaml", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "Not a runtime resource"):
            self.build()

    def test_refuses_manifest_path_escape_and_windows_case_collision(self):
        for name in ("../outside", "_internal/../outside", "_internal\\outside", "qqbot.exe"):
            with self.subTest(path=name):
                self.manifest["files"].append({**self.manifest["files"][0], "path": name})
                self.save_manifest()
                with self.assertRaises(ValueError):
                    self.build()
                self.manifest["files"].pop()

    def test_refuses_missing_role_and_existing_release(self):
        self.build()
        previous = self.output.read_bytes()
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual(previous, self.output.read_bytes())
        self.output.unlink()
        (self.runtime / "QQBotMCP.exe").unlink()
        self.manifest["files"] = [row for row in self.manifest["files"] if row["path"] != "QQBotMCP.exe"]
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.build()

    def test_verifier_detects_tampering_unlisted_files_and_traversal(self):
        self.build()
        with zipfile.ZipFile(self.output) as source:
            payloads = {info.filename: source.read(info) for info in source.infolist()}
        for bad_name in ("QQBot-test/QQBot.exe", "QQBot-test/data/cookies.json", "QQBot-test/../escape"):
            with self.subTest(path=bad_name):
                changed = {**payloads, bad_name: b"tampered"}
                altered = self.root / "altered.zip"
                with zipfile.ZipFile(altered, "w") as saved:
                    for name, data in changed.items():
                        saved.writestr(name, data)
                with self.assertRaises(ValueError):
                    verify_package(altered)

    def test_executables_include_rust_core_and_studio(self):
        self.assertIn("qqbot_core.exe", EXECUTABLES)
        self.assertIn("qqbot_studio.exe", EXECUTABLES)
        self.assertIn("QQBot.exe", EXECUTABLES)

    def test_bundle_rust_binary_rebuilds_even_when_stale_release_exists(self):
        repo = self.root / "fake_repo"
        rel_dir = repo / "target" / "release"
        rel_dir.mkdir(parents=True)
        (repo / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
        stale = rel_dir / "qqbot_studio.exe"
        stale.write_bytes(b"stale-old-binary")
        dest = self.root / "dest" / "qqbot_studio.exe"
        dest.parent.mkdir(parents=True)
        calls = []

        def fake_run(cmd, cwd=None, capture_output=False):
            calls.append((cmd, cwd))
            stale.write_bytes(b"fresh-rebuilt-binary")
            class _Done:
                returncode = 0
            return _Done()

        with patch.object(build_runtime, "REPO_ROOT", repo), \
                patch.object(build_runtime.shutil, "which", return_value="cargo"), \
                patch.object(build_runtime.subprocess, "run", side_effect=fake_run):
            ok = build_runtime._bundle_rust_binary("qqbot-studio", "qqbot_studio.exe", dest)

        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        self.assertIn("--package", calls[0][0])
        self.assertIn("qqbot-studio", calls[0][0])
        self.assertEqual(dest.read_bytes(), b"fresh-rebuilt-binary")

    def test_bundle_rust_binary_falls_back_to_prebuilt_without_cargo(self):
        repo = self.root / "fake_repo_nocargo"
        rel_dir = repo / "target" / "release"
        rel_dir.mkdir(parents=True)
        prebuilt = rel_dir / "qqbot_core.exe"
        prebuilt.write_bytes(b"prebuilt-core")
        dest = self.root / "dest2" / "qqbot_core.exe"
        dest.parent.mkdir(parents=True)

        with patch.object(build_runtime, "REPO_ROOT", repo), \
                patch.object(build_runtime.shutil, "which", return_value=None):
            ok = build_runtime._bundle_rust_binary("qqbot-daemon", "qqbot_core.exe", dest)

        self.assertTrue(ok)
        self.assertEqual(dest.read_bytes(), b"prebuilt-core")

    def test_bundle_rust_binary_refuses_stale_prebuilt_when_cargo_fails(self):
        repo = self.root / "fake_repo_fail"
        rel_dir = repo / "target" / "release"
        rel_dir.mkdir(parents=True)
        (repo / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
        (rel_dir / "qqbot_core.exe").write_bytes(b"stale-core")
        dest = self.root / "dest3" / "qqbot_core.exe"
        dest.parent.mkdir(parents=True)

        def fail_run(cmd, cwd=None, capture_output=False):
            class _Fail:
                returncode = 1
                stderr = b"error: mock compile failure"
                stdout = b""
            return _Fail()

        with patch.object(build_runtime, "REPO_ROOT", repo), \
                patch.object(build_runtime.shutil, "which", return_value="cargo"), \
                patch.object(build_runtime.subprocess, "run", side_effect=fail_run):
            with self.assertRaisesRegex(RuntimeError, "refusing to bundle stale"):
                build_runtime._bundle_rust_binary("qqbot-daemon", "qqbot_core.exe", dest)
        self.assertFalse(dest.exists())

    def test_bundle_rust_binary_uses_vcvars_when_cl_missing_on_windows(self):
        repo = self.root / "fake_repo_vcvars"
        rel_dir = repo / "target" / "release"
        rel_dir.mkdir(parents=True)
        (repo / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
        (repo / "Cargo.lock").write_text("# lock\n", encoding="utf-8")
        dest = self.root / "dest4" / "qqbot_studio.exe"
        dest.parent.mkdir(parents=True)
        calls = []

        def fake_which(name):
            return "cargo" if name == "cargo" else None

        def fake_run(cmd, cwd=None, capture_output=False):
            calls.append(cmd)
            (rel_dir / "qqbot_studio.exe").write_bytes(b"msvc-built")
            class _Ok:
                returncode = 0
                stderr = b""
                stdout = b""
            return _Ok()

        fake_vcvars = self.root / "vcvars64.bat"
        fake_vcvars.write_text("@echo off\n", encoding="ascii")
        with patch.object(build_runtime, "REPO_ROOT", repo), \
                patch.object(build_runtime.os, "name", "nt"), \
                patch.object(build_runtime.shutil, "which", side_effect=fake_which), \
                patch.object(build_runtime, "_find_msvc_vcvars64", return_value=fake_vcvars), \
                patch.object(build_runtime.subprocess, "run", side_effect=fake_run):
            ok = build_runtime._bundle_rust_binary("qqbot-studio", "qqbot_studio.exe", dest)

        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0], str)
        self.assertIn("call ", calls[0])
        self.assertIn("vcvars64.bat", calls[0])
        self.assertIn("--locked", calls[0])
        self.assertEqual(dest.read_bytes(), b"msvc-built")


if __name__ == "__main__":
    unittest.main()
