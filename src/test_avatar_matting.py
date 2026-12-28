"""Tests for Milestone M3 offline portrait matting, immutable backups, and BroadcastService API."""
from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import asyncio
import hashlib
from pathlib import Path
import sqlite3
import time

import numpy as np
from PIL import Image
import pytest

from avatar_library import AvatarLibrary
from broadcast_service import BroadcastService
from config import AppConfig


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_legacy_sqlite_migration_and_immutable_backup(tmp_path: Path):
    avatars_dir = tmp_path / "avatars"
    assets_dir = avatars_dir / "assets"
    assets_dir.mkdir(parents=True)

    # Build a synthetic green-screen portrait directly in assets/ with a legacy 8-column DB
    img = Image.new("RGB", (180, 240), (15, 175, 25))
    for y in range(40, 210):
        for x in range(50, 130):
            img.putpixel((x, y), (245, 195, 205))
    raw_src = tmp_path / "legacy_happy.jpg"
    img.save(raw_src, format="JPEG", quality=95)
    raw_bytes = raw_src.read_bytes()
    orig_sha = hashlib.sha256(raw_bytes).hexdigest()
    identity = orig_sha[:24]
    asset_file = assets_dir / f"{identity}.jpg"
    asset_file.write_bytes(raw_bytes)

    db_path = avatars_dir / "library.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE avatars(
            id TEXT PRIMARY KEY,
            persona_id TEXT DEFAULT '',
            path TEXT NOT NULL,
            tags TEXT NOT NULL,
            category TEXT DEFAULT 'expression',
            chroma_key INTEGER DEFAULT 0,
            description TEXT DEFAULT '',
            created REAL NOT NULL
        )"""
    )
    conn.execute(
        "INSERT INTO avatars VALUES(?,?,?,?,?,?,?,?)",
        (identity, "p1", str(asset_file), '["开心"]', "expression", 1, "", time.time()),
    )
    conn.commit()
    conn.close()

    lib = AvatarLibrary(avatars_dir)
    assert (avatars_dir / "backups").is_dir()
    assert (avatars_dir / "cutouts").is_dir()

    before = lib.get(identity)
    assert before is not None
    assert before["has_backup"] is False
    assert before["has_cutout"] is False
    assert before["matted"] is False

    matted = lib.matting_avatar(identity, mode="auto", force=True)
    assert matted["has_backup"] is True
    assert matted["has_cutout"] is True
    assert matted["matted"] is True
    assert matted["matting_mode"] == "chroma"
    backup_file = Path(matted["backup_path"])
    assert backup_file.is_file()
    assert _sha256(backup_file) == orig_sha
    assert _sha256(asset_file) == orig_sha

    # Re-importing the same file updates tags without wiping backup/cutout or altering backup bytes
    reimported = lib.import_file(raw_src, ["开心", "笑脸"], persona_id="p1")
    assert reimported["tags"] == ["开心", "笑脸"]
    assert reimported["has_backup"] is True
    assert reimported["has_cutout"] is True
    assert reimported["matted"] is True
    assert _sha256(backup_file) == orig_sha

    # Repeated forced matting still leaves backup byte-for-byte identical
    rematted = lib.matting_avatar(identity, mode="chroma", force=True)
    assert rematted["has_cutout"] is True
    assert _sha256(backup_file) == orig_sha


def test_hybrid_matting_chroma_preserves_interior_green_and_removes_enclosed_loop(tmp_path: Path):
    arr = np.zeros((320, 240, 3), dtype=np.uint8)
    arr[:, :] = (15, 165, 22)  # Green-screen background
    arr[40:280, 50:190] = (245, 195, 210)  # Subject silhouette
    arr[90:130, 95:135] = (15, 165, 22)  # Enclosed background loop (40x40 = 1600 px)
    arr[70:78, 70:78] = (65, 118, 60)  # Small muted green eye/accessory inside subject

    src = tmp_path / "chroma_detail.png"
    Image.fromarray(arr, mode="RGB").save(src)

    lib = AvatarLibrary(tmp_path / "avatars")
    item = lib.import_file(src, ["得意"])
    assert item["has_cutout"] is True
    assert item["matting_mode"] == "chroma"

    with Image.open(item["cutout_path"]) as cutout:
        assert cutout.mode == "RGBA"
        out = np.asarray(cutout)

    assert out[4, 4, 3] == 0  # Outer border transparent
    assert out[110, 115, 3] == 0  # Enclosed hair/arm loop transparent
    assert out[180, 150, 3] == 255  # Subject body opaque
    assert out[74, 74, 3] == 255  # Interior green eye preserved opaque
    assert tuple(int(v) for v in out[74, 74, :3]) == (65, 118, 60)  # Interior color not despilled


def test_hybrid_matting_gradient_preserves_white_pink_foreground_and_removes_leg_gap(tmp_path: Path):
    h, w = 320, 240
    y_idx = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    bg = np.zeros((h, w, 3), dtype=np.uint8)
    bg[:, :, 0] = 255
    bg[:, :, 1] = np.round(255.0 - 55.0 * y_idx).astype(np.uint8)
    bg[:, :, 2] = np.round(255.0 - 31.0 * y_idx).astype(np.uint8)

    arr = bg.copy()
    arr[35:285, 55:185] = (60, 75, 140)  # Distinct character outfit/hair silhouette
    arr[110:135, 105:135] = (250, 236, 240)  # Interior white collar close to top background
    arr[80:100, 85:105] = (252, 202, 226)  # Interior pink blush/ribbon close to bottom background
    arr[190:265, 108:132] = bg[190:265, 108:132]  # Enclosed gap between legs
    arr[265:285, 95:145] = (40, 40, 60)  # Shoes closing the bottom of the leg gap

    src = tmp_path / "gradient_portrait.jpg"
    Image.fromarray(arr, mode="RGB").save(src, format="JPEG", quality=98)

    lib = AvatarLibrary(tmp_path / "avatars")
    item = lib.import_file(src, ["默认"])
    assert item["chroma_key"] is False
    assert item["has_cutout"] is True
    assert item["matting_mode"] == "gradient"

    with Image.open(item["cutout_path"]) as cutout:
        assert cutout.mode == "RGBA"
        out = np.asarray(cutout)

    assert out[4, 4, 3] == 0
    assert out[315, 235, 3] == 0
    assert out[122, 120, 3] >= 200  # White collar preserved
    assert out[90, 95, 3] >= 200  # Pink ribbon preserved
    assert out[230, 120, 3] < 50  # Enclosed leg gap removed


def test_keep_alpha_and_solid_fallback(tmp_path: Path):
    rgba_arr = np.zeros((160, 120, 4), dtype=np.uint8)
    rgba_arr[30:130, 30:90] = (240, 180, 200, 255)
    alpha_src = tmp_path / "already_transparent.png"
    Image.fromarray(rgba_arr, mode="RGBA").save(alpha_src)

    solid_src = tmp_path / "solid_pink.jpg"
    Image.new("RGB", (120, 160), (255, 220, 235)).save(solid_src)

    lib = AvatarLibrary(tmp_path / "avatars")
    kept = lib.import_file(alpha_src, ["透明"])
    assert kept["has_cutout"] is True
    assert kept["matting_mode"] == "keep_alpha"
    with Image.open(kept["cutout_path"]) as out_img:
        assert out_img.getpixel((4, 4))[3] == 0
        assert out_img.getpixel((60, 80))[3] == 255

    # Unseparable solid canvas should import cleanly without failing, and export_cutout falls back safely
    solid = lib.import_file(solid_src, ["纯色"])
    assert solid["has_backup"] is True
    assert solid["has_cutout"] is False
    assert solid["matted"] is False
    with pytest.raises(ValueError, match="分离"):
        lib.matting_avatar(solid["id"], mode="auto", force=True)

    exported = lib.export_cutout(solid["id"], tmp_path / "solid_export.png")
    assert exported.is_file()
    with Image.open(exported) as solid_out:
        assert solid_out.mode == "RGBA"


def test_export_cutout_and_broadcast_service_avatar_matting(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    AppConfig().save(cfg_path)

    green = Image.new("RGB", (160, 200), (10, 185, 20))
    for y in range(40, 170):
        for x in range(40, 120):
            green.putpixel((x, y), (250, 190, 210))
    src1 = tmp_path / "开心.jpg"
    green.save(src1)

    blue_bg = Image.new("RGB", (160, 200), (240, 245, 255))
    for y in range(40, 170):
        for x in range(45, 115):
            blue_bg.putpixel((x, y), (70, 90, 160))
    src2 = tmp_path / "平静.jpg"
    blue_bg.save(src2)

    lib = AvatarLibrary(tmp_path / "data" / "avatars")
    a1 = lib.import_file(src1, ["开心"], auto_matte=False)
    a2 = lib.import_file(src2, ["平静"], auto_matte=False)
    assert a1["has_cutout"] is False
    assert a2["has_cutout"] is False

    svc = BroadcastService(cfg_path)

    # Validation checks
    with pytest.raises(ValueError, match="不支持的抠图模式"):
        asyncio.run(svc.execute("avatar_matting", {"avatar_id": a1["id"], "mode": "bad_mode"}))
    with pytest.raises(ValueError, match="请指定"):
        asyncio.run(svc.execute("avatar_matting", {}))

    # Single avatar_matting
    res_single = asyncio.run(svc.execute("avatar_matting", {"avatar_id": a1["id"], "mode": "auto"}))
    assert res_single["avatar"]["has_cutout"] is True
    assert res_single["avatar"]["has_backup"] is True

    # export_cutout 1-arg and 2-arg
    p1 = lib.export_cutout(a1["id"])
    assert p1 == Path(res_single["avatar"]["cutout_path"])
    p2 = lib.export_cutout(a1["id"], tmp_path / "copied_cutout.png")
    assert p2.is_file()

    # Batch all=True with force=False skips a1 and mattes a2
    res_all = asyncio.run(svc.execute("avatar_matting", {"all": True, "mode": "auto", "force": False}))
    assert res_all["all"] is True
    assert res_all["matted_count"] == 1
    assert res_all["skipped"] == 1
    assert res_all["failed"] == []

    # Explicit avatar_ids list
    res_ids = asyncio.run(svc.execute("avatar_matting", {"avatar_ids": [a1["id"], a2["id"]], "force": True}))
    assert res_ids["count"] == 2
    assert all(item["has_cutout"] for item in res_ids["avatars"])
