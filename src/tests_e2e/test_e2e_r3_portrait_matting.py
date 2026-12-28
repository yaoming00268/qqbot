"""E2E Tier 1 & Tier 2 tests for R3: Portrait Matting, Backups & Management API/UI (F5, F6, F7)."""
from __future__ import annotations

from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import asyncio
import base64
import hashlib
import io
from pathlib import Path

from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
import numpy as np
from PIL import Image
import pytest

from avatar_library import AvatarLibrary
from broadcast_host import create_app
from broadcast_service import BroadcastService
from config import AppConfig
from tests_e2e.conftest import make_gradient_portrait, make_green_portrait


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _assert_valid_cutout(cutout_path: Path) -> None:
    assert cutout_path.is_file(), f"Missing cutout file: {cutout_path}"
    with Image.open(cutout_path) as img:
        assert img.mode == "RGBA"
        w, h = img.size
        alpha = np.array(img.getchannel("A"))
        # Corners must be transparent
        for cx, cy in ((2, 2), (w - 3, 2), (2, h - 3), (w - 3, h - 3)):
            assert alpha[cy, cx] <= 10, f"Corner ({cx},{cy}) not transparent: alpha={alpha[cy, cx]}"
        # Center subject region must have opaque pixels
        center = alpha[int(h * 0.35):int(h * 0.65), int(w * 0.40):int(w * 0.60)]
        assert int(center.max()) >= 200, f"Subject center not opaque: max_alpha={center.max()}"
        transparent_fraction = float((alpha <= 10).mean())
        assert 0.05 < transparent_fraction < 0.95, f"Unexpected transparent fraction: {transparent_fraction}"


# ---------------------------------------------------------------------------
# Tier 1: Cutout quality, backup immutability, and library contracts (>= 5)
# ---------------------------------------------------------------------------


@pytest.mark.tier1
def test_r3_tier1_green_screen_import_creates_cutout_and_immutable_backup(tmp_path: Path):
    """Importing a green-screen portrait creates RGBA cutout + byte-identical immutable backup."""
    src = make_green_portrait(tmp_path / "raw" / "开心.jpg")
    orig_hash = _sha256(src)

    lib = AvatarLibrary(tmp_path / "avatars")
    item = lib.import_file(src, ["开心"], category="expression")

    assert item["has_backup"] is True
    assert item["has_cutout"] is True
    backup_path = Path(item["backup_path"])
    cutout_path = Path(item["cutout_path"])
    assert backup_path.parent.name == "backups"
    assert cutout_path.parent.name == "cutouts"
    assert _sha256(backup_path) == orig_hash
    _assert_valid_cutout(cutout_path)


@pytest.mark.tier1
def test_r3_tier1_gradient_studio_portrait_matting_separates_background(tmp_path: Path):
    """Non-green white-to-pink studio gradient portrait produces valid RGBA transparent cutout."""
    src = make_gradient_portrait(tmp_path / "raw" / "默认.jpg")
    orig_hash = _sha256(src)

    lib = AvatarLibrary(tmp_path / "avatars")
    item = lib.import_file(src, ["默认"], category="expression")

    assert item["chroma_key"] is False
    assert item["has_cutout"] is True
    assert _sha256(Path(item["backup_path"])) == orig_hash
    _assert_valid_cutout(Path(item["cutout_path"]))


@pytest.mark.tier1
def test_r3_tier1_rematting_never_overwrites_original_backup(tmp_path: Path):
    """Re-matting an existing portrait preserves the original backup SHA-256 and file bytes."""
    src = make_green_portrait(tmp_path / "raw" / "害羞.jpg")
    orig_hash = _sha256(src)

    lib = AvatarLibrary(tmp_path / "avatars")
    item = lib.import_file(src, ["害羞"], auto_matte=False)
    backup_path = Path(item["backup_path"])
    assert _sha256(backup_path) == orig_hash

    first = lib.matting_avatar(item["id"], mode="auto", force=True)
    assert first["has_cutout"] is True
    assert _sha256(backup_path) == orig_hash

    second = lib.matting_avatar(item["id"], mode="chroma", force=True)
    assert second["has_cutout"] is True
    assert _sha256(backup_path) == orig_hash


@pytest.mark.tier1
def test_r3_tier1_export_cutout_returns_readable_rgba_png(tmp_path: Path):
    """export_cutout writes a valid RGBA PNG to a caller-specified path."""
    src = make_gradient_portrait(tmp_path / "raw" / "微笑.jpg")
    lib = AvatarLibrary(tmp_path / "avatars")
    item = lib.import_file(src, ["微笑"], auto_matte=False)

    exported = lib.export_cutout(item["id"], tmp_path / "exports" / "smile_cutout.png")
    _assert_valid_cutout(exported)


@pytest.mark.tier1
def test_r3_tier1_folder_batch_matting_mixed_backgrounds(tmp_path: Path):
    """import_folder + matting_all handles mixed green-screen and gradient portraits in one pass."""
    folder = tmp_path / "batch"
    make_green_portrait(folder / "吃惊.jpg")
    make_gradient_portrait(folder / "默认.jpg")

    lib = AvatarLibrary(tmp_path / "avatars")
    res = lib.import_folder(folder)
    assert res["count"] == 2
    batch = lib.matting_all(mode="auto", force=True)
    assert batch["matted_count"] == 2
    assert not batch["failed"]
    for row in lib.list():
        assert row["has_cutout"] and row["has_backup"]
        _assert_valid_cutout(Path(row["cutout_path"]))


# ---------------------------------------------------------------------------
# Tier 2: BroadcastService, BroadcastHost HTTP, StudioAPI & boundary tests (>= 5)
# ---------------------------------------------------------------------------


@pytest.mark.tier2
def test_r3_tier2_broadcast_service_avatar_matting_single_and_all(tmp_path: Path):
    """BroadcastService.execute('avatar_matting') supports both single avatar_id and all=True."""
    cfg_path = tmp_path / "config.yaml"
    AppConfig().save(str(cfg_path))
    lib = AvatarLibrary(tmp_path / "data" / "avatars")
    a1 = lib.import_file(make_green_portrait(tmp_path / "a1.jpg"), ["吃惊"], auto_matte=False)
    a2 = lib.import_file(make_gradient_portrait(tmp_path / "a2.jpg"), ["默认"], auto_matte=False)
    assert not a1["has_cutout"] and not a2["has_cutout"]

    async def _run():
        svc = BroadcastService(cfg_path)
        try:
            r1 = await svc.execute("avatar_matting", {"avatar_id": a1["id"], "mode": "auto", "force": True})
            assert r1["avatar"]["has_cutout"] is True
            assert r1["avatar"]["has_backup"] is True

            r_all = await svc.execute("avatar_matting", {"all": True, "mode": "auto", "force": False})
            assert r_all["all"] is True
            assert r_all["matted_count"] >= 1
            listed = await svc.execute("avatars_list", {"limit": 20})
            assert len(listed["avatars"]) == 2
            assert all(item["has_cutout"] and item["has_backup"] for item in listed["avatars"])
        finally:
            await svc.close()

    asyncio.run(_run())


@pytest.mark.tier2
def test_r3_tier2_broadcast_host_http_execute_avatar_matting(tmp_path: Path):
    """BroadcastHost POST /api/execute performs avatar_matting and avatars_list over loopback HTTP."""
    cfg_path = tmp_path / "config.yaml"
    AppConfig().save(str(cfg_path))
    lib = AvatarLibrary(tmp_path / "data" / "avatars")
    item = lib.import_file(make_green_portrait(tmp_path / "http_av.jpg"), ["得意"], auto_matte=False)

    async def _run():
        svc = BroadcastService(cfg_path)
        server = TestServer(create_app(svc, "e2e-r3-token"))
        await server.start_server()
        try:
            async with ClientSession() as client:
                headers = {"Authorization": "Bearer e2e-r3-token"}
                async with client.post(
                    server.make_url("/api/execute"),
                    json={"operation": "avatar_matting", "params": {"avatar_id": item["id"], "force": True}},
                    headers=headers,
                ) as resp:
                    assert resp.status == 200
                    body = await resp.json()
                    assert body["ok"] is True
                    assert body["data"]["avatar"]["has_cutout"] is True

                async with client.post(
                    server.make_url("/api/execute"),
                    json={"operation": "avatars_list", "params": {}},
                    headers=headers,
                ) as resp2:
                    assert resp2.status == 200
                    body2 = await resp2.json()
                    assert body2["ok"] is True
                    assert body2["data"]["avatars"][0]["has_backup"] is True
        finally:
            await server.close()
            await svc.close()

    asyncio.run(_run())


@pytest.mark.tier2
def test_r3_tier2_large_cutout_over_2mb_is_valid_rgba(tmp_path: Path):
    """AvatarLibrary matting produces valid RGBA cutout > 2 MB for high-res textured portraits."""
    large_src = make_green_portrait(tmp_path / "large_textured.png", size=(1696, 2528), textured=True)
    lib = AvatarLibrary(tmp_path / "data" / "avatars")
    item = lib.import_file(large_src, ["大图"], auto_matte=False)

    matted = lib.matting_avatar(item["id"], force=True)
    assert matted["has_cutout"] is True
    assert matted["has_backup"] is True
    cutout_path = Path(matted["cutout_path"])
    assert cutout_path.stat().st_size > 2 * 1024 * 1024, "Test fixture cutout must exceed 2 MB"
    _assert_valid_cutout(cutout_path)


@pytest.mark.tier2
def test_r3_tier2_matting_invalid_id_and_invalid_mode_errors(tmp_path: Path):
    """Invalid avatar_id or unsupported mode fail with clean ValueError."""
    lib = AvatarLibrary(tmp_path / "data" / "avatars")
    with pytest.raises(ValueError):
        lib.matting_avatar("nonexistent-avatar-id")
    with pytest.raises(ValueError):
        lib.matting_avatar("nonexistent-avatar-id", mode="unsupported_mode")


@pytest.mark.tier2
def test_r3_tier2_idempotent_rematting_preserves_cutout_validity_and_backup(tmp_path: Path):
    """Running matting multiple times with force=False skips or preserves valid cutout & backup."""
    src = make_gradient_portrait(tmp_path / "raw" / "开心.jpg")
    orig_hash = _sha256(src)

    lib = AvatarLibrary(tmp_path / "data" / "avatars")
    imp = lib.import_file(src, ["开心"], auto_matte=True)
    aid = imp["id"]

    res1 = lib.matting_avatar(aid, force=False)
    res2 = lib.matting_all(force=False)
    assert res2["total"] >= 1

    backup_path = Path(res1["backup_path"])
    cutout_path = Path(res1["cutout_path"])
    assert _sha256(backup_path) == orig_hash
    _assert_valid_cutout(cutout_path)


@pytest.mark.tier2
def test_r3_tier2_missing_asset_file_raises_explicit_error(tmp_path: Path):
    """If an imported asset file is deleted externally before matting, matting raises explicit ValueError."""
    src = make_green_portrait(tmp_path / "raw" / "生气.jpg")
    lib = AvatarLibrary(tmp_path / "avatars")
    item = lib.import_file(src, ["生气"], auto_matte=False)
    Path(item["path"]).unlink()
    Path(item["backup_path"]).unlink()
    with pytest.raises(ValueError):
        lib.matting_avatar(item["id"], force=True)
