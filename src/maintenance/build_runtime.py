"""Build the multi-executable QQBot suite; never bundle account data."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent


def _find_msvc_vcvars64() -> Path | None:
    """Locate MSVC vcvars64.bat on Windows when cl.exe is not already on PATH."""
    if os.name != "nt":
        return None
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = Path(program_files_x86) / "Microsoft Visual Studio/Installer/vswhere.exe"
    if vswhere.is_file():
        try:
            probe = subprocess.run(
                [
                    str(vswhere),
                    "-latest",
                    "-prerelease",
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property",
                    "installationPath",
                ],
                capture_output=True,
                timeout=10,
            )
            if probe.returncode == 0:
                install = (probe.stdout or b"").decode("utf-8", errors="replace").strip()
                if install:
                    candidate = Path(install) / "VC/Auxiliary/Build/vcvars64.bat"
                    if candidate.is_file():
                        return candidate
        except OSError:
            pass
    for base in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft Visual Studio",
        Path(program_files_x86) / "Microsoft Visual Studio",
    ):
        if not base.is_dir():
            continue
        found = sorted(base.glob("*/*/VC/Auxiliary/Build/vcvars64.bat"), reverse=True)
        if found:
            return found[0]
    return None


def _is_file_lock_error(text: str) -> bool:
    low = text.lower()
    return any(
        marker in low
        for marker in (
            "os error 5",
            "access is denied",
            "failed to remove file",
            "拒绝访问",
            "used by another process",
            "os error 32",
        )
    )


def _bundle_rust_binary(
    package: str,
    bin_name: str,
    dest_path: Path,
    *,
    standalone_dir: Path | None = None,
    allow_prebuilt_on_error: bool = False,
    target_dir: Path | None = None,
) -> bool:
    """Build a fresh Rust release binary when cargo is available; fall back to prebuilt only without cargo."""
    cargo = shutil.which("cargo")
    has_gnu_cc = bool(shutil.which("gcc") or shutil.which("x86_64-w64-mingw32-gcc"))
    base_target = target_dir.resolve() if target_dir is not None else (REPO_ROOT / "target")
    tdir_args = ["--target-dir", str(base_target)] if target_dir is not None else []

    candidates: list[tuple[Path, list[str], Path]] = []
    if cargo and (REPO_ROOT / "Cargo.toml").is_file():
        lock_flag = ["--locked"] if (REPO_ROOT / "Cargo.lock").is_file() else []
        candidates.append(
            (REPO_ROOT, [cargo, "build", "--release", *lock_flag, *tdir_args, "--package", package], base_target / "release" / bin_name)
        )
        if has_gnu_cc:
            candidates.append(
                (REPO_ROOT, [cargo, "build", "--release", *lock_flag, *tdir_args, "--package", package, "--target", "x86_64-pc-windows-gnu"], base_target / "x86_64-pc-windows-gnu/release" / bin_name)
            )
    if cargo and standalone_dir is not None and (standalone_dir / "Cargo.toml").is_file():
        standalone_target = target_dir.resolve() if target_dir is not None else (standalone_dir / "target")
        candidates.append(
            (standalone_dir, [cargo, "build", "--release", *tdir_args], standalone_target / "release" / bin_name)
        )
        if has_gnu_cc:
            candidates.append(
                (standalone_dir, [cargo, "build", "--release", *tdir_args, "--target", "x86_64-pc-windows-gnu"], standalone_target / "x86_64-pc-windows-gnu/release" / bin_name)
            )

    vcvars = _find_msvc_vcvars64() if (cargo and os.name == "nt" and shutil.which("cl") is None) else None

    def _exec(workdir: Path, cargo_cmd: list[str]):
        run_cmd: list[str] | str = cargo_cmd
        if vcvars is not None and "--target" not in cargo_cmd:
            cmdline = subprocess.list2cmdline(cargo_cmd)
            run_cmd = f'cmd.exe /d /s /c "call "{vcvars}" >nul && {cmdline}"'
        return subprocess.run(run_cmd, cwd=workdir, capture_output=True)

    errors: list[str] = []
    for workdir, cargo_cmd, rel_bin in candidates:
        res = _exec(workdir, cargo_cmd)
        if res.returncode == 0 and rel_bin.is_file():
            shutil.copy2(rel_bin, dest_path)
            return True
        raw_err = getattr(res, "stderr", b"") or getattr(res, "stdout", b"") or b""
        if isinstance(raw_err, bytes):
            raw_err = raw_err.decode("utf-8", errors="replace")
        err_tail = raw_err.strip()[-1200:]
        # If an already-running live executable holds target/release/<bin> open on Windows,
        # retry the same build into an isolated --target-dir so packaging stays fresh and non-disruptive.
        if target_dir is None and "--target-dir" not in cargo_cmd and _is_file_lock_error(err_tail):
            import tempfile
            with tempfile.TemporaryDirectory(prefix=f"qqbot-cargo-{package}-", ignore_cleanup_errors=True) as iso:
                iso_target = Path(iso) / "target"
                iso_cmd = [*cargo_cmd, "--target-dir", str(iso_target)]
                iso_bin = (
                    iso_target / "x86_64-pc-windows-gnu/release" / bin_name
                    if "--target" in cargo_cmd
                    else iso_target / "release" / bin_name
                )
                iso_res = _exec(workdir, iso_cmd)
                if iso_res.returncode == 0 and iso_bin.is_file():
                    shutil.copy2(iso_bin, dest_path)
                    return True
                iso_err = getattr(iso_res, "stderr", b"") or getattr(iso_res, "stdout", b"") or b""
                if isinstance(iso_err, bytes):
                    iso_err = iso_err.decode("utf-8", errors="replace")
                err_tail = iso_err.strip()[-1200:] or err_tail
        errors.append(err_tail)

    if cargo and candidates and not allow_prebuilt_on_error:
        detail = "\n---\n".join(e for e in errors if e)
        raise RuntimeError(
            f"Cargo failed to rebuild fresh {package} ({bin_name}); refusing to bundle stale prebuilt binary.\n{detail}"
        )

    prebuilt_candidates = [REPO_ROOT / "target/release" / bin_name]
    if standalone_dir is not None:
        prebuilt_candidates.append(standalone_dir / "target/release" / bin_name)
    for prebuilt in prebuilt_candidates:
        if prebuilt.is_file():
            shutil.copy2(prebuilt, dest_path)
            return True
    return False


def build():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "runtime")
    parser.add_argument("--work", type=Path, default=ROOT / "build_artifacts/frozen")
    parser.add_argument("--report", type=Path, default=ROOT / "maintenance_reports/cleanup_20261108")
    args = parser.parse_args()
    destination = args.output.resolve() / "QQBot"
    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite an existing runtime: {destination}")
    report = args.report.resolve()
    report.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "INFO",
               "--distpath", str(args.output.resolve()), "--workpath", str(args.work.resolve()),
               str(ROOT / "build_support/qqbot.spec")]
    # Resolve native libraries from the selected Python environment, without
    # accidentally picking a DLL from unrelated desktop tools on PATH.
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    prefix = Path(sys.prefix)
    environment = {**os.environ, "PATH": os.pathsep.join(str(path) for path in (
        prefix, prefix / "Library/bin", prefix / "DLLs", prefix / "Scripts", system / "System32", system))}
    environment.pop("PYTHONPATH", None)
    with (report / "build.log").open("w", encoding="utf-8") as stream:
        result = subprocess.run(command, cwd=ROOT, env=environment, stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode:
        raise SystemExit(f"Build failed ({result.returncode}); see {report / 'build.log'}")
    # Build & bundle fresh native Rust binaries (QQBotCLI.exe, qqbot_core.exe, qqbot_studio.exe).
    rust_cli_dir = ROOT / "rust_cli"
    sync_script = rust_cli_dir / "sync_contracts.py"
    if sync_script.is_file():
        subprocess.run([sys.executable, "-X", "utf8", str(sync_script)], cwd=ROOT, check=False)
    rust_cli_bundled = _bundle_rust_binary(
        "qqbot_cli",
        "qqbot_cli.exe",
        destination / "QQBotCLI.exe",
        standalone_dir=rust_cli_dir,
    )
    rust_core_bundled = _bundle_rust_binary(
        "qqbot-daemon",
        "qqbot_core.exe",
        destination / "qqbot_core.exe",
    )
    rust_studio_bundled = _bundle_rust_binary(
        "qqbot-studio",
        "qqbot_studio.exe",
        destination / "qqbot_studio.exe",
    )
    if not rust_core_bundled:
        raise RuntimeError("Failed to build or locate native Rust supervisor qqbot_core.exe")
    if not rust_studio_bundled:
        raise RuntimeError("Failed to build or locate native Rust GUI qqbot_studio.exe")
    cfg_example = REPO_ROOT / "config.yaml.example"
    if not cfg_example.is_file():
        cfg_example = ROOT / "config.yaml.example"
    shutil.copy2(cfg_example, destination / "config.yaml.example")
    shutil.copy2(ROOT / "build_support/README.md", destination / "README.md")
    # Only the static glossary template belongs in a clean distribution. The
    # existing user-edited glossary, personas, databases and cookies stay home.
    rows = []
    for path in sorted(destination.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            rows.append({"path": path.relative_to(destination).as_posix(),
                         "bytes": path.stat().st_size, "sha256": digest})
    manifest = {"python": sys.version, "pyinstaller": importlib.metadata.version("pyinstaller"),
                "build_seconds": time.perf_counter() - started, "files": rows,
                "bytes": sum(row["bytes"] for row in rows), "home_data_bundled": False,
                "rust_cli_bundled": rust_cli_bundled,
                "rust_core_bundled": rust_core_bundled,
                "rust_studio_bundled": rust_studio_bundled,
                "executables": ["QQBot.exe", "qqbot_core.exe", "qqbot_studio.exe", "QQBotCLI.exe", "QQBotMCP.exe"]}
    (destination / "build-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (report / "build-summary.json").write_text(json.dumps({key: value for key, value in manifest.items() if key != "files"},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "destination": str(destination), "files": len(rows), "bytes": manifest["bytes"],
                      "seconds": manifest["build_seconds"]}, ensure_ascii=False))


if __name__ == "__main__":
    build()
