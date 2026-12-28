"""Standalone sandboxed runner for the QQBot opaque-box 4-tier E2E suite.

Usage:
    python C:/workspace/qqbot/src/tests_e2e/run_e2e.py -v
    python C:/workspace/qqbot/src/tests_e2e/run_e2e.py --include-frozen -v
    python C:/workspace/qqbot/src/tests_e2e/run_e2e.py -m "tier1 or tier2" -v
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


SRC_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SRC_ROOT.parent


def _resolve_active_runtime(repo_root: Path) -> Path:
    marker = repo_root / "runtime" / "active-runtime.txt"
    if marker.is_file():
        rel = marker.read_text(encoding="utf-8").strip()
        if rel:
            return (repo_root / "runtime" / rel).resolve()
    release_dir = repo_root / "target" / "release"
    if (release_dir / "qqbot_core.exe").is_file():
        return release_dir.resolve()
    return (repo_root / "runtime" / "QQBot").resolve()


def _run_frozen_checks(repo_root: Path) -> tuple[int, list[dict]]:
    results: list[dict] = []
    runtime_dir = _resolve_active_runtime(repo_root)
    if not runtime_dir.is_dir():
        results.append({"name": "active_runtime_dir", "ok": False, "error": f"Missing runtime dir: {runtime_dir}"})
        return 1, results

    with tempfile.TemporaryDirectory(prefix="qqbot-e2e-frozen-home-") as home_dir:
        home = Path(home_dir).resolve()
        env = dict(os.environ)
        for name in list(env):
            if name.startswith("ANTIGRAVITY_") or name.endswith(("_API_KEY", "_ACCESS_TOKEN")):
                env.pop(name, None)
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env.pop(name, None)
        env["QQBOT_HOME"] = str(home)
        env["QQBOT_USE_SOURCE"] = "0"
        env["PYTHONIOENCODING"] = "utf-8"

        example_cfg = repo_root / "config.yaml.example"
        if example_cfg.is_file():
            shutil.copy2(example_cfg, home / "config.yaml")

        studio_bin = runtime_dir / "qqbot_studio.exe"
        if not studio_bin.is_file():
            studio_bin = repo_root / "target" / "release" / "qqbot_studio.exe"
        core_rust_bin = runtime_dir / "qqbot_core.exe"
        if not core_rust_bin.is_file():
            core_rust_bin = repo_root / "target" / "release" / "qqbot_core.exe"
        cli_bin = runtime_dir / "QQBotCLI.exe"
        if not cli_bin.is_file():
            cli_bin = repo_root / "target" / "release" / "qqbot_cli.exe"
        checks = [
            ("qqbot_core.exe --self-test", [str(core_rust_bin), "--home", str(home), "--self-test"], False),
            ("qqbot_studio.exe --smoke", [str(studio_bin), "--home", str(home), "--smoke"], False),
            ("CLI schema", [str(cli_bin), "--home", str(home), "schema"], False),
            ("run.bat --check", ["cmd.exe", "/c", str(repo_root / "run.bat"), "--check"], True),
            ("run_gui.bat --smoke", ["cmd.exe", "/c", str(repo_root / "run_gui.bat"), "--smoke"], True),
            ("run_cli.bat schema", ["cmd.exe", "/c", str(repo_root / "run_cli.bat"), "schema"], True),
        ]
        if (runtime_dir / "QQBot.exe").is_file():
            checks.insert(0, ("QQBot.exe --check", [str(runtime_dir / "QQBot.exe"), "--home", str(home), "--check"], False))
        failed = 0
        for label, cmd, is_bat in checks:
            if not is_bat and not Path(cmd[0]).is_file():
                results.append({"name": label, "ok": False, "returncode": -1, "error": f"Missing binary: {cmd[0]}"})
                failed += 1
                continue
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root if is_bat else home),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            ok = proc.returncode == 0
            payload = None
            stdout_tail = (proc.stdout or "").strip().splitlines()[-1:] or [""]
            try:
                payload = json.loads(stdout_tail[0])
                if isinstance(payload, dict) and payload.get("ok") is False:
                    ok = False
            except Exception:
                pass
            if not ok:
                failed += 1
            results.append({
                "name": label,
                "ok": ok,
                "returncode": proc.returncode,
                "stdout_head": (proc.stdout or "")[:400],
                "stderr_head": (proc.stderr or "")[:400],
            })
        return (0 if failed == 0 else 1), results


def run_e2e(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--include-frozen", action="store_true", help="Also run frozen .exe/.bat startup smoke checks in a temp --home")
    ns, pytest_args = parser.parse_known_args(list(sys.argv[1:] if argv is None else argv))

    if str(SRC_ROOT) not in sys.path:
        sys.path.insert(0, str(SRC_ROOT))
    import testing_sandbox

    with tempfile.TemporaryDirectory(prefix="qqbot-e2e-sandbox-") as folder:
        target = Path(folder).resolve()
        testing_sandbox._copy_checkout(SRC_ROOT, target, include_ui_assets=True)
        e2e_src = SRC_ROOT / "tests_e2e"
        e2e_dst = target / "tests_e2e"
        if e2e_dst.exists():
            shutil.rmtree(e2e_dst)
        shutil.copytree(e2e_src, e2e_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        vm_src = SRC_ROOT / "vm_guest"
        vm_dst = target / "vm_guest"
        if vm_src.is_dir() and not vm_dst.exists():
            shutil.copytree(vm_src, vm_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

        rewritten, allowed = testing_sandbox._arguments(pytest_args, SRC_ROOT, target, Path.cwd().resolve())
        has_target = any(
            not str(arg).startswith("-") and ("tests_e2e" in str(arg) or str(arg).endswith(".py") or "::" in str(arg))
            for arg in rewritten
        )
        if not has_target:
            rewritten = [str(e2e_dst), *rewritten]

        env = dict(os.environ)
        for name in list(env):
            if name.startswith("ANTIGRAVITY_") or name.endswith(("_API_KEY", "_ACCESS_TOKEN")):
                env.pop(name, None)
        env.pop("PYTEST_CURRENT_TEST", None)
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env.pop(name, None)
        env.update(
            QQBOT_TEST_SANDBOX=str(target),
            QQBOT_TEST_SOURCE_ROOT=str(SRC_ROOT),
            QQBOT_TEST_OUTPUT_FILES=json.dumps(allowed),
            PYTHONIOENCODING="utf-8",
            PYTHONPATH=str(target),
        )

        with subprocess.Popen(
            [sys.executable, "-m", "pytest", *rewritten],
            cwd=target,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as proc:
            assert proc.stdout is not None
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
            pytest_rc = proc.wait()

    frozen_rc = 0
    if ns.include_frozen:
        frozen_rc, frozen_results = _run_frozen_checks(REPO_ROOT)
        print("\n=== Frozen Runtime Smoke Summary ===")
        print(json.dumps({"ok": frozen_rc == 0, "checks": frozen_results}, ensure_ascii=False, indent=2))

    return 0 if (pytest_rc == 0 and frozen_rc == 0) else (pytest_rc or frozen_rc)


if __name__ == "__main__":
    raise SystemExit(run_e2e())
