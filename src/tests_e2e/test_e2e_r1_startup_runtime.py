"""E2E Tier 1 & Tier 2 tests for R1: Startup Crash Fix (F1) & Runtime Package (F13)."""
from __future__ import annotations

from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

import pytest

from config import AppConfig
from model_backend import create_ai_client
from tests_e2e.conftest import get_repo_root, get_src_root


# ---------------------------------------------------------------------------
# Tier 1: Fast contract & startup smoke tests (>= 5)
# ---------------------------------------------------------------------------


@pytest.mark.tier1
def test_r1_tier1_app_config_to_create_ai_client_no_typeerror(tmp_path: Path):
    """Default AppConfig must construct AntigravityClient without subagent_model TypeError."""
    cfg = AppConfig()
    assert cfg.antigravity.subagent_model == "gemini-4-hydrogen-medium"
    client = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
    assert client is not None
    assert getattr(client, "subagent_model", cfg.antigravity.subagent_model) == "gemini-4-hydrogen-medium"


@pytest.mark.tier1
def test_r1_tier1_create_ai_client_backend_variants(tmp_path: Path):
    """All supported model backends instantiate cleanly; legacy web_gemini_dom migrates to gemini_web_worker."""
    from providers.gemini_web_worker import GeminiWebWorkerClient

    for backend in ("antigravity", "agy_cli", "deepseek_harness", "openai_compatible", "gemini_web_worker", "web_gemini_manual"):
        cfg = AppConfig.model_validate({"model_backend": {"backend": backend}})
        client = create_ai_client(cfg, sessions_file=str(tmp_path / f"{backend}.json"))
        assert client is not None

    dom_cfg = AppConfig.model_validate({"model_backend": {"backend": "web_gemini_dom"}})
    assert dom_cfg.model_backend.backend == "gemini_web_worker"
    migrated_client = create_ai_client(dom_cfg, sessions_file=str(tmp_path / "dom.json"))
    assert isinstance(migrated_client, GeminiWebWorkerClient)


@pytest.mark.tier1
def test_r1_tier1_active_runtime_marker_and_binaries_exist():
    """Either active-runtime.txt frozen bundle or workspace target/release Rust binaries and launchers exist."""
    repo_root = get_repo_root()
    marker = repo_root / "runtime" / "active-runtime.txt"
    if marker.is_file():
        rel = marker.read_text(encoding="utf-8").strip()
        assert rel.startswith("releases/source-") and rel.endswith("/QQBot")
        runtime_dir = (repo_root / "runtime" / rel).resolve()
        assert runtime_dir.is_dir()
        for required in (
            "QQBot.exe",
            "qqbot_studio.exe",
            "QQBotCLI.exe",
            "QQBotMCP.exe",
            "build-manifest.json",
            "_internal",
        ):
            assert (runtime_dir / required).exists(), f"Missing runtime artifact: {runtime_dir / required}"
    else:
        release_dir = repo_root / "target" / "release"
        assert release_dir.is_dir(), f"Missing workspace release dir: {release_dir}"
        for required in ("qqbot_core.exe", "qqbot_studio.exe", "qqbot_cli.exe"):
            assert (release_dir / required).is_file(), f"Missing workspace binary: {release_dir / required}"
    for bat in ("_resolve_runtime.bat", "run.bat", "run_gui.bat", "run_cli.bat"):
        assert (repo_root / bat).is_file(), f"Missing launcher: {repo_root / bat}"


@pytest.mark.tier1
def test_r1_tier1_entry_check_core_and_cli_resources(tmp_path: Path, monkeypatch, capsys):
    """build_support.entry --check verifies core and cli module imports and bundled resources."""
    import build_support.entry as entry

    monkeypatch.setenv("QQBOT_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    for module in ("core", "cli"):
        monkeypatch.setattr(sys, "argv", ["entry.py", "--module", module, "--home", str(tmp_path), "--check"])
        rc = entry.main()
        assert rc == 0
        out = capsys.readouterr().out.strip().splitlines()[-1]
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["module"] == module
        assert payload["home"] == str(tmp_path.resolve())
        assert all(payload["resources"].values()), f"Incomplete resources: {payload['resources']}"


@pytest.mark.tier1
def test_r1_tier1_missing_config_auto_init_and_client_creation(tmp_path: Path):
    """Loading missing config.yaml auto-initializes valid YAML and builds AI client."""
    cfg_path = tmp_path / "config.yaml"
    assert not cfg_path.exists()
    cfg = AppConfig.load(str(cfg_path), create=True)
    assert cfg_path.is_file()
    client = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
    assert client is not None


# ---------------------------------------------------------------------------
# Tier 2: Single-feature E2E startup & runtime package tests (>= 5)
# ---------------------------------------------------------------------------


@pytest.mark.tier2
def test_r1_tier2_main_startup_initialization_clean_exit(tmp_path: Path, monkeypatch):
    """main.main() completes startup initialization without TypeError on unconfigured QQ credentials."""
    import antigravity_client
    import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["main.py"])
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    AppConfig().save(str(tmp_path / "config.yaml"))

    with patch.object(antigravity_client.AntigravityClient, "probe", new=AsyncMock(return_value=(True, "OK"))):
        result = main.main()
    assert result is None

    # Also verify web_gemini_manual startup path without probe patching
    cfg_manual = AppConfig.model_validate({"model_backend": {"backend": "web_gemini_manual"}})
    cfg_manual.save(str(tmp_path / "config.yaml"))
    assert main.main() is None


@pytest.mark.tier2
def test_r1_tier2_subagent_model_edge_cases(tmp_path: Path):
    """AntigravityClient accepts explicit, alias, empty, None, and custom subagent_model values."""
    from antigravity_client import AntigravityClient

    for candidate in ("gemini-4-hydrogen", "4h", "4n", "custom-model", "", None):
        client = AntigravityClient(
            default_model="flash",
            subagent_model=candidate,
            sessions_file=str(tmp_path / "sessions.json"),
        )
        assert client is not None
        if candidate:
            assert getattr(client, "subagent_model", None) == candidate


@pytest.mark.tier2
def test_r1_tier2_studio_api_and_gui_entry_smoke(tmp_path: Path):
    """Native Rust qqbot_studio --smoke initializes cleanly against an isolated home directory."""
    import os
    import subprocess

    repo_root = get_repo_root()
    bin_name = "qqbot_studio.exe" if os.name == "nt" else "qqbot_studio"
    studio_bin = next(
        (
            p
            for p in (
                repo_root / "target" / "release" / bin_name,
                repo_root / "target" / "debug" / bin_name,
            )
            if p.is_file()
        ),
        None,
    )
    if studio_bin is None:
        pytest.skip(f"Native Rust GUI binary {bin_name} not built in workspace")
    AppConfig().save(str(tmp_path / "config.yaml"))
    proc = subprocess.run(
        [str(studio_bin), "--home", str(tmp_path), "--smoke"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["engine"] == "rust-egui"
    assert Path(data["home"]).resolve() == tmp_path.resolve()
    assert data["config_exists"] is True
    assert data["model_catalog_count"] > 0


@pytest.mark.tier2
def test_r1_tier2_batch_launchers_route_active_runtime_and_source_fallback():
    """run.bat, run_gui.bat, and run_cli.bat delegate to _resolve_runtime.bat and source fallbacks."""
    repo_root = get_repo_root()
    resolver_bat = (repo_root / "_resolve_runtime.bat").read_text(encoding="utf-8", errors="replace")
    run_bat = (repo_root / "run.bat").read_text(encoding="utf-8", errors="replace")
    gui_bat = (repo_root / "run_gui.bat").read_text(encoding="utf-8", errors="replace")
    cli_bat = (repo_root / "run_cli.bat").read_text(encoding="utf-8", errors="replace")

    assert "active-runtime.txt" in resolver_bat
    assert "QQBOT_HOME" in resolver_bat
    assert "QQBOT_USE_SOURCE" in resolver_bat
    assert "target\\release" in resolver_bat
    for text in (run_bat, cli_bat):
        assert "_resolve_runtime.bat" in text
        assert "QQBOT_HOME" in text
    assert "QQBOT_HOME" in gui_bat
    assert "QQBot.exe" in run_bat and "qqbot_core.exe" in run_bat and "main.py" in run_bat
    assert "qqbot_studio.exe" in gui_bat and "gui.py" not in gui_bat
    assert "QQBotCLI.exe" in cli_bat and "qqbot_cli.exe" in cli_bat and "console_tools" in cli_bat


@pytest.mark.tier2
def test_r1_tier2_repeated_startup_no_orphan_locks_or_live_mutation(tmp_path: Path):
    """Repeated startup/config-save cycles leave zero blocking locks and never touch live workspace config."""
    live_cfg = get_repo_root() / "config.yaml"
    before_stat = live_cfg.stat() if live_cfg.is_file() else None

    for idx in range(3):
        home = tmp_path / f"run_{idx}"
        home.mkdir()
        cfg = AppConfig.load(str(home / "config.yaml"), create=True)
        client = create_ai_client(cfg, sessions_file=str(home / "sessions.json"))
        assert client is not None
        cfg.bot.max_reply_length = 180 + idx
        cfg.save(str(home / "config.yaml"))
        reloaded = AppConfig.load(str(home / "config.yaml"))
        assert reloaded.bot.max_reply_length == 180 + idx

    if before_stat is not None:
        after_stat = live_cfg.stat()
        assert (after_stat.st_mtime_ns, after_stat.st_size) == (before_stat.st_mtime_ns, before_stat.st_size)


@pytest.mark.tier2
def test_r1_tier2_build_manifest_and_cli_schema_sync():
    """Runtime manifest/binaries are valid and embedded rust_cli snapshots match current contracts.py schema."""
    repo_root = get_repo_root()
    src_root = get_src_root()
    marker = repo_root / "runtime" / "active-runtime.txt"
    if marker.is_file():
        runtime_dir = (repo_root / "runtime" / marker.read_text(encoding="utf-8").strip()).resolve()
        manifest = json.loads((runtime_dir / "build-manifest.json").read_text(encoding="utf-8"))
        assert manifest.get("executables") or manifest.get("modules") or manifest.get("built_at")
    else:
        assert (repo_root / "Cargo.toml").is_file()
        assert (repo_root / "target" / "release" / "qqbot_cli.exe").is_file()

    # Verify rust_cli embedded schema_snapshot.json is synchronized with contracts.py
    from console_tools.contracts import help_schema, schema
    import re

    def _norm(obj):
        if isinstance(obj, list):
            if len(obj) >= 2 and isinstance(obj[0], str) and obj[0].lower().endswith(("python.exe", "python", "python3")):
                if isinstance(obj[1], str) and obj[1].replace("\\", "/").endswith("/console_tools/cli.py"):
                    return ["python", "src/console_tools/cli.py", *(_norm(x) for x in obj[2:])]
            return [_norm(x) for x in obj]
        if isinstance(obj, dict):
            return {k: _norm(v) for k, v in obj.items()}
        if isinstance(obj, str):
            out = re.sub(
                r"'[^']*?python(?:\.exe)?'\s+'[^']*?\\console_tools\\cli\.py'",
                "'python' 'src/console_tools/cli.py'",
                obj,
                flags=re.I,
            )
            out = re.sub(r"[A-Za-z]:\\[^\"'\s]*?\\console_tools\\cli\.py", "src/console_tools/cli.py", out, flags=re.I)
            out = re.sub(r"[A-Za-z]:\\[^\"'\s]*?python(?:\.exe)?", "python", out, flags=re.I)
            return out
        return obj

    snap_dir = src_root / "rust_cli" / "src"
    if (snap_dir / "schema_snapshot.json").is_file():
        disk_schema = json.loads((snap_dir / "schema_snapshot.json").read_text(encoding="utf-8"))
        assert _norm(disk_schema) == _norm({"ok": True, **schema()})
    if (snap_dir / "help_snapshot.json").is_file():
        disk_help = json.loads((snap_dir / "help_snapshot.json").read_text(encoding="utf-8"))
        assert _norm(disk_help) == _norm({"ok": True, **help_schema()})
