"""Personal avatar/expression/outfit library with tags, chroma-key detection, immutable backups, and offline portrait matting."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from typing import Any, Dict, List, Optional
import uuid

import cv2
import numpy as np
from PIL import Image

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_OUTFIT_HINTS = ("女仆", "洛丽塔", "魔法少女", "睡衣", "泳装", "水手服", "毛衣", "裙子", "上衣", "穿搭", "服装", "校服", "和服", "礼服", "常服")
_PARTS_HINTS = ("头部", "头发", "脖颈", "上身", "部件", "配件")
_MODE_ALIASES = {
    "auto": "auto",
    "chroma": "chroma",
    "gradient": "gradient",
    "solid": "solid",
    "portrait": "gradient",
    "keep_alpha": "keep_alpha",
    "keep": "keep_alpha",
}


def _normalize_matting_mode(mode: str) -> str:
    key = str(mode or "auto").strip().lower()
    if key not in _MODE_ALIASES:
        raise ValueError(f"不支持的抠图模式: {mode}")
    return _MODE_ALIASES[key]


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_save_rgba_png(image: Image.Image, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.{uuid.uuid4().hex}.tmp")
    try:
        image.convert("RGBA").save(tmp, format="PNG")
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _border_mask(height: int, width: int) -> np.ndarray:
    m = max(4, min(16, min(width, height) // 32))
    mask = np.zeros((height, width), dtype=bool)
    mask[:m, :] = True
    mask[-m:, :] = True
    mask[:, :m] = True
    mask[:, -m:] = True
    return mask


def _detect_chroma_key(image: Image.Image) -> bool:
    """Detect whether the four corners of an image are solid green-screen."""
    rgb = image.convert("RGB")
    w, h = rgb.size
    if w < 8 or h < 8:
        return False
    samples = [
        rgb.getpixel((2, 2)),
        rgb.getpixel((w - 3, 2)),
        rgb.getpixel((2, h - 3)),
        rgb.getpixel((w - 3, h - 3)),
    ]
    green_corners = sum(1 for r, g, b in samples if g >= 135 and g > r * 1.35 and g > b * 1.35)
    return green_corners >= 3


def _compute_chroma_cutout(rgb_u8: np.ndarray, bmask: np.ndarray) -> Image.Image:
    rgb_f = rgb_u8.astype(np.float32)
    r, g, b = rgb_f[:, :, 0], rgb_f[:, :, 1], rgb_f[:, :, 2]

    border_rgb = rgb_f[bmask]
    is_green_b = (
        (border_rgb[:, 1] >= 100.0)
        & (border_rgb[:, 1] > border_rgb[:, 0] * 1.20)
        & (border_rgb[:, 1] > border_rgb[:, 2] * 1.20)
    )
    med_bg = np.median(border_rgb[is_green_b], axis=0) if np.any(is_green_b) else np.median(border_rgb, axis=0)

    max_rb = np.maximum(r, b)
    green_dom = g - max_rb
    dist = np.linalg.norm(rgb_f - med_bg[None, None, :], axis=2)

    cand_bg = ((green_dom > 20.0) & (g >= 80.0) & (g > r * 1.18) & (g > b * 1.18)) | (dist < 50.0)
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(cand_bg.astype(np.uint8), connectivity=8)

    edge_labels = (
        set(np.unique(labels[0, :]).tolist())
        | set(np.unique(labels[-1, :]).tolist())
        | set(np.unique(labels[:, 0]).tolist())
        | set(np.unique(labels[:, -1]).tolist())
    )
    edge_labels.discard(0)
    bg_mask = np.isin(labels, list(edge_labels))

    for lbl in range(1, num_labels):
        if lbl in edge_labels:
            continue
        area = int(stats[lbl, cv2.CC_STAT_AREA])
        if area < 120:
            continue
        x, y, bw, bh, _ = stats[lbl]
        sub_lbl = labels[y : y + bh, x : x + bw] == lbl
        med_dist = float(np.median(dist[y : y + bh, x : x + bw][sub_lbl]))
        med_gdom = float(np.median(green_dom[y : y + bh, x : x + bw][sub_lbl]))
        if med_dist <= 42.0 and med_gdom >= 50.0:
            bg_mask[y : y + bh, x : x + bw] |= sub_lbl

    bg_u8 = bg_mask.astype(np.uint8)
    dil = cv2.dilate(bg_u8, np.ones((5, 5), np.uint8), iterations=1) > 0
    ero = cv2.erode(bg_u8, np.ones((3, 3), np.uint8), iterations=1) > 0
    band = dil & (~ero)

    alpha = np.where(bg_mask, 0.0, 255.0).astype(np.float32)
    bg_gdom = float(med_bg[1] - max(med_bg[0], med_bg[2]))
    denom = max(40.0, bg_gdom) * 0.55
    band_alpha = np.clip(1.0 - (green_dom - 10.0) / denom, 0.0, 1.0) * 255.0
    alpha[band] = band_alpha[band]
    blurred = cv2.GaussianBlur(alpha, (3, 3), 0.7)
    alpha[band] = blurred[band]
    alpha_u8 = np.clip(np.round(alpha), 0, 255).astype(np.uint8)

    fg_ratio = float(np.mean(alpha_u8 >= 128))
    if not (0.02 <= fg_ratio <= 0.98):
        raise ValueError(f"绿幕抠图未能分离有效主体（前景占比 {fg_ratio:.1%}）。")

    fringe = (cv2.dilate(bg_u8, np.ones((7, 7), np.uint8), iterations=1) > 0) & (alpha_u8 > 0)
    out_rgb = rgb_u8.copy()
    max_rb_u8 = np.maximum(out_rgb[:, :, 0], out_rgb[:, :, 2])
    out_rgb[:, :, 1] = np.where(fringe, np.minimum(out_rgb[:, :, 1], max_rb_u8), out_rgb[:, :, 1])
    rgba = np.dstack([out_rgb, alpha_u8])
    return Image.fromarray(rgba, mode="RGBA")


def _fit_border_background(rgb_f: np.ndarray, bmask: np.ndarray, force_solid: bool = False) -> tuple[np.ndarray, str]:
    h, w = rgb_f.shape[:2]
    m = max(4, min(16, min(w, h) // 32))
    const_val = np.median(rgb_f[bmask], axis=0)
    const_field = np.broadcast_to(const_val[None, None, :], (h, w, 3)).astype(np.float32)
    if force_solid:
        return const_field, "solid"

    lr_strip = np.concatenate([rgb_f[:, :m, :], rgb_f[:, -m:, :]], axis=1)
    row_prof = np.median(lr_strip, axis=1).astype(np.float32)[:, None, :]
    row_prof = cv2.GaussianBlur(row_prof, (1, 15), 0)
    row_field = np.broadcast_to(row_prof, (h, w, 3))

    tb_strip = np.concatenate([rgb_f[:m, :, :], rgb_f[-m:, :, :]], axis=0)
    col_prof = np.median(tb_strip, axis=0).astype(np.float32)[None, :, :]
    col_prof = cv2.GaussianBlur(col_prof, (15, 1), 0)
    col_field = np.broadcast_to(col_prof, (h, w, 3))

    candidates = [
        ("solid", const_field),
        ("gradient", row_field),
        ("gradient", col_field),
    ]
    best_kind = "solid"
    best_field = const_field
    best_err = float("inf")
    for kind, field in candidates:
        err = float(np.median(np.linalg.norm(rgb_f - field, axis=2)[bmask]))
        if err < best_err - 0.15:
            best_err = err
            best_kind = kind
            best_field = field
    return best_field, best_kind


def _compute_gradient_cutout(rgb_u8: np.ndarray, bmask: np.ndarray, force_solid: bool = False) -> tuple[Image.Image, str]:
    h, w = rgb_u8.shape[:2]
    scale = min(1.0, 960.0 / max(h, w))
    if scale < 1.0:
        sw, sh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        work_rgb = cv2.resize(rgb_u8, (sw, sh), interpolation=cv2.INTER_AREA)
        work_bmask = _border_mask(sh, sw)
    else:
        sw, sh = w, h
        work_rgb = rgb_u8
        work_bmask = bmask

    work_rgb_f = work_rgb.astype(np.float32)
    work_bg_field, resolved_kind = _fit_border_background(work_rgb_f, work_bmask, force_solid=force_solid)
    small_dist = np.linalg.norm(work_rgb_f - work_bg_field, axis=2)

    gray = cv2.cvtColor(work_rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad = np.hypot(gx, gy)

    cand_bg = (small_dist <= 16.0) & (grad <= 25.0)
    _, labels = cv2.connectedComponents(cand_bg.astype(np.uint8), connectivity=8)
    edge_labels = (
        set(np.unique(labels[0, :]).tolist())
        | set(np.unique(labels[-1, :]).tolist())
        | set(np.unique(labels[:, 0]).tolist())
        | set(np.unique(labels[:, -1]).tolist())
    )
    edge_labels.discard(0)
    small_border_bg = np.isin(labels, list(edge_labels))
    small_bgr = cv2.cvtColor(work_rgb, cv2.COLOR_RGB2BGR)

    gc_mask = np.full((sh, sw), cv2.GC_PR_FGD, dtype=np.uint8)
    ero_bg = cv2.erode(small_border_bg.astype(np.uint8), np.ones((5, 5), np.uint8), iterations=1) > 0
    gc_mask[ero_bg] = cv2.GC_BGD
    gc_mask[(~small_border_bg) & (small_dist <= 14.0)] = cv2.GC_PR_BGD
    gc_mask[small_dist > 40.0] = cv2.GC_FGD

    has_bgd = bool(np.any((gc_mask == cv2.GC_BGD) | (gc_mask == cv2.GC_PR_BGD)))
    has_fgd = bool(np.any((gc_mask == cv2.GC_FGD) | (gc_mask == cv2.GC_PR_FGD)))
    has_definite_fg_or_pr = bool(np.any(gc_mask == cv2.GC_FGD) or np.any(small_dist > 20.0))

    if has_bgd and has_fgd and has_definite_fg_or_pr:
        bgd_model = np.zeros((1, 65), np.float64)
        fgd_model = np.zeros((1, 65), np.float64)
        cv2.grabCut(small_bgr, gc_mask, None, bgd_model, fgd_model, 4, cv2.GC_INIT_WITH_MASK)
        small_fg = (gc_mask == cv2.GC_FGD) | (gc_mask == cv2.GC_PR_FGD)
    else:
        small_fg = ~small_border_bg

    # Remove tiny detached speckles
    min_speckle = max(50, int(0.002 * sw * sh))
    n_fg, fg_labels, fg_stats, _ = cv2.connectedComponentsWithStats(small_fg.astype(np.uint8), connectivity=8)
    filtered_small_fg = np.zeros_like(small_fg, dtype=bool)
    for lbl in range(1, n_fg):
        if int(fg_stats[lbl, cv2.CC_STAT_AREA]) >= min_speckle:
            filtered_small_fg |= fg_labels == lbl

    if scale < 1.0:
        fg_prob = cv2.resize(filtered_small_fg.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
        fg_mask = fg_prob >= 0.5
        border_bg = cv2.resize(small_border_bg.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST) > 0
        dist = cv2.resize(small_dist, (w, h), interpolation=cv2.INTER_LINEAR)
    else:
        fg_mask = filtered_small_fg
        border_bg = small_border_bg
        dist = small_dist

    fg_mask[border_bg & (dist <= 12.0)] = False

    # Restore small or high-distance enclosed interior holes back to foreground
    inv_fg = (~fg_mask).astype(np.uint8)
    n_h, h_labels, h_stats, _ = cv2.connectedComponentsWithStats(inv_fg, connectivity=8)
    inv_edge = (
        set(np.unique(h_labels[0, :]).tolist())
        | set(np.unique(h_labels[-1, :]).tolist())
        | set(np.unique(h_labels[:, 0]).tolist())
        | set(np.unique(h_labels[:, -1]).tolist())
    )
    inv_edge.discard(0)
    for lbl in range(1, n_h):
        if lbl in inv_edge:
            continue
        x, y, bw, bh, area = h_stats[lbl]
        sub_lbl = h_labels[y : y + bh, x : x + bw] == lbl
        mean_dist = float(np.mean(dist[y : y + bh, x : x + bw][sub_lbl]))
        if area < 200 or mean_dist > 16.0:
            fg_mask[y : y + bh, x : x + bw] |= sub_lbl

    fg_u8 = fg_mask.astype(np.uint8)
    dil_fg = cv2.dilate(fg_u8, np.ones((5, 5), np.uint8), iterations=1) > 0
    ero_fg = cv2.erode(fg_u8, np.ones((5, 5), np.uint8), iterations=1) > 0
    band = dil_fg & (~ero_fg)

    alpha = np.where(fg_mask, 255.0, 0.0).astype(np.float32)
    soft_alpha = np.clip((dist - 6.0) / 18.0, 0.0, 1.0) * 255.0
    alpha[band] = 0.5 * alpha[band] + 0.5 * soft_alpha[band]
    blurred = cv2.GaussianBlur(alpha, (3, 3), 0.7)
    alpha[band] = blurred[band]
    alpha_u8 = np.clip(np.round(alpha), 0, 255).astype(np.uint8)

    fg_ratio = float(np.mean(alpha_u8 >= 128))
    if not (0.02 <= fg_ratio <= 0.98):
        raise ValueError(f"未能从背景中有效分离出人物主体（前景占比 {fg_ratio:.1%}）。")

    rgba = np.dstack([rgb_u8, alpha_u8])
    return Image.fromarray(rgba, mode="RGBA"), resolved_kind


def _compute_cutout_rgba(source_path: Path, mode: str = "auto") -> tuple[Image.Image, str]:
    normalized = _normalize_matting_mode(mode)
    with Image.open(source_path) as img:
        has_alpha = img.mode in ("RGBA", "LA") or ("transparency" in img.info)
        w, h = img.size
        bmask = _border_mask(h, w)

        if normalized == "keep_alpha":
            rgba = img.convert("RGBA")
            return rgba, "keep_alpha"

        if normalized == "auto" and has_alpha:
            rgba = img.convert("RGBA")
            alpha_arr = np.asarray(rgba, dtype=np.uint8)[:, :, 3]
            if float(np.mean(alpha_arr[bmask] < 250)) >= 0.50 and float(np.mean(alpha_arr >= 250)) >= 0.02:
                return rgba, "keep_alpha"

        rgb_img = img.convert("RGB")
        rgb_u8 = np.asarray(rgb_img, dtype=np.uint8)

    if normalized == "auto":
        rgb_f = rgb_u8.astype(np.float32)
        r, g, b = rgb_f[:, :, 0], rgb_f[:, :, 1], rgb_f[:, :, 2]
        green_px = (g >= 110.0) & (g > r * 1.30) & (g > b * 1.30)
        border_green = float(np.mean(green_px[bmask]))
        if border_green >= 0.70 or (_detect_chroma_key(rgb_img) and border_green >= 0.45):
            return _compute_chroma_cutout(rgb_u8, bmask), "chroma"
        return _compute_gradient_cutout(rgb_u8, bmask, force_solid=False)

    if normalized == "chroma":
        return _compute_chroma_cutout(rgb_u8, bmask), "chroma"

    return _compute_gradient_cutout(rgb_u8, bmask, force_solid=(normalized == "solid"))


def _guess_category(tags: List[str], default_category: str = "expression") -> str:
    joined = " ".join(tags)
    if any(hint in joined for hint in _OUTFIT_HINTS):
        return "outfit"
    if any(hint in joined for hint in _PARTS_HINTS):
        return "part"
    return default_category


def _clean_tags(tags: Any) -> List[str]:
    if isinstance(tags, str):
        parts = [p.strip() for p in re.split(r"[,，、;；\s]+", tags) if p.strip()]
    elif isinstance(tags, (list, tuple)):
        parts = [str(t).strip() for t in tags if str(t).strip()]
    else:
        parts = []
    return list(dict.fromkeys(p[:40] for p in parts))[:20]


class AvatarLibrary:
    """Durable tagged persona image store shared by Studio UI, Bilibili video composer, and dynamic posts."""

    def __init__(self, directory: str | Path = "data/avatars"):
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "assets").mkdir(exist_ok=True)
        (self.root / "backups").mkdir(exist_ok=True)
        (self.root / "cutouts").mkdir(exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS avatars(
                    id TEXT PRIMARY KEY,
                    persona_id TEXT DEFAULT '',
                    path TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    category TEXT DEFAULT 'expression',
                    chroma_key INTEGER DEFAULT 0,
                    description TEXT DEFAULT '',
                    created REAL NOT NULL,
                    backup_path TEXT DEFAULT '',
                    cutout_path TEXT DEFAULT '',
                    matted INTEGER DEFAULT 0,
                    matting_mode TEXT DEFAULT '',
                    matted_at REAL DEFAULT 0
                )"""
            )
            existing_cols = {r[1] for r in db.execute("PRAGMA table_info(avatars)").fetchall()}
            migrations = (
                ("backup_path", "TEXT DEFAULT ''"),
                ("cutout_path", "TEXT DEFAULT ''"),
                ("matted", "INTEGER DEFAULT 0"),
                ("matting_mode", "TEXT DEFAULT ''"),
                ("matted_at", "REAL DEFAULT 0"),
            )
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    db.execute(f"ALTER TABLE avatars ADD COLUMN {col_name} {col_def}")
            db.execute("CREATE INDEX IF NOT EXISTS avatars_persona ON avatars(persona_id, category, created)")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.root / "library.sqlite3", timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _existing_names(folder: Path) -> set[str]:
        try:
            with os.scandir(folder) as it:
                return {entry.name for entry in it if entry.is_file()}
        except OSError:
            return set()

    def _row_to_dict(
        self,
        row: sqlite3.Row,
        *,
        backup_names: Optional[set[str]] = None,
        cutout_names: Optional[set[str]] = None,
    ) -> Dict[str, Any]:
        keys = set(row.keys())
        backup_path = (row["backup_path"] if "backup_path" in keys else "") or ""
        cutout_path = (row["cutout_path"] if "cutout_path" in keys else "") or ""
        if backup_names is not None and backup_path:
            bp = Path(backup_path)
            has_backup = (bp.name in backup_names) if bp.parent == (self.root / "backups") else bp.is_file()
        else:
            has_backup = bool(backup_path and Path(backup_path).is_file())
        if cutout_names is not None and cutout_path:
            cp = Path(cutout_path)
            has_cutout = (cp.name in cutout_names) if cp.parent == (self.root / "cutouts") else cp.is_file()
        else:
            has_cutout = bool(cutout_path and Path(cutout_path).is_file())
        matted_raw = bool(row["matted"]) if "matted" in keys else False
        return {
            "id": row["id"],
            "persona_id": row["persona_id"] or "",
            "path": row["path"],
            "tags": json.loads(row["tags"]),
            "category": row["category"] or "expression",
            "chroma_key": bool(row["chroma_key"]),
            "description": row["description"] or "",
            "created": row["created"],
            "backup_path": backup_path,
            "cutout_path": cutout_path,
            "matted": bool(matted_raw and has_cutout),
            "matting_mode": (row["matting_mode"] if "matting_mode" in keys else "") or "",
            "matted_at": float(row["matted_at"] or 0.0) if "matted_at" in keys else 0.0,
            "has_backup": has_backup,
            "has_cutout": has_cutout,
        }

    def ensure_backup(self, identity: str) -> Path:
        """Ensure an immutable byte-for-byte original copy exists in backups/ and never overwrite it."""
        item = self.get(identity)
        if not item:
            raise ValueError(f"形象素材不存在: {identity}")
        existing = Path(item["backup_path"]) if item.get("backup_path") else None
        if existing and existing.is_file():
            return existing
        src = Path(item["path"])
        ext = src.suffix.lower() or ".png"
        backup_file = self.root / "backups" / f"{identity}{ext}"
        if not backup_file.is_file():
            if not src.is_file():
                raise ValueError(f"形象原图文件缺失: {src}")
            _atomic_copy(src, backup_file)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE avatars SET backup_path=? WHERE id=?", (str(backup_file), identity))
        return backup_file

    def import_file(
        self,
        path: str | Path,
        tags: Any,
        *,
        persona_id: str = "",
        category: str = "",
        chroma_key: Optional[bool] = None,
        description: str = "",
        auto_matte: bool = True,
    ) -> Dict[str, Any]:
        source = Path(path).resolve(strict=True)
        cleaned_tags = _clean_tags(tags)
        if not cleaned_tags:
            cleaned_tags = [source.stem[:40]]
        if source.stat().st_size > 20 * 1024 * 1024:
            raise ValueError("形象图片不能超过 20 MB。")
        data = source.read_bytes()
        with Image.open(io.BytesIO(data)) as picture:
            extension = {"PNG": ".png", "JPEG": ".jpg", "GIF": ".gif", "WEBP": ".webp"}.get(picture.format)
            if not extension or picture.width * picture.height > 40_000_000:
                raise ValueError("仅支持 PNG/JPEG/GIF/WebP 格式，且分辨率不能过大。")
            detected_chroma = _detect_chroma_key(picture) if chroma_key is None else bool(chroma_key)
        identity = hashlib.sha256(data).hexdigest()[:24]
        target = self.root / "assets" / (identity + extension)
        if not target.exists():
            _atomic_write_bytes(target, data)
        backup_target = self.root / "backups" / (identity + extension)
        if not backup_target.exists():
            _atomic_write_bytes(backup_target, data)
        resolved_category = str(category or "").strip() or _guess_category(cleaned_tags)
        now = time.time()
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """INSERT INTO avatars(
                    id, persona_id, path, tags, category, chroma_key, description, created,
                    backup_path, cutout_path, matted, matting_mode, matted_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    persona_id = excluded.persona_id,
                    path = excluded.path,
                    tags = excluded.tags,
                    category = excluded.category,
                    chroma_key = excluded.chroma_key,
                    description = excluded.description,
                    created = excluded.created,
                    backup_path = CASE WHEN avatars.backup_path != '' THEN avatars.backup_path ELSE excluded.backup_path END""",
                (
                    identity,
                    str(persona_id or "").strip(),
                    str(target),
                    json.dumps(cleaned_tags, ensure_ascii=False),
                    resolved_category,
                    int(detected_chroma),
                    str(description or "")[:300],
                    now,
                    str(backup_target),
                    "",
                    0,
                    "",
                    0.0,
                ),
            )
            row = db.execute("SELECT * FROM avatars WHERE id=?", (identity,)).fetchone()
        item = self._row_to_dict(row)
        if auto_matte and not item["has_cutout"]:
            try:
                return self.matting_avatar(identity, mode="auto", force=False)
            except ValueError:
                return self.get(identity) or item
        return item

    def import_folder(
        self,
        folder_path: str | Path,
        *,
        persona_id: str = "",
        default_category: str = "expression",
    ) -> Dict[str, Any]:
        folder = Path(folder_path).resolve(strict=True)
        if not folder.is_dir():
            raise ValueError("请提供有效的形象素材文件夹路径。")
        imported: List[Dict[str, Any]] = []
        skipped: List[Dict[str, str]] = []
        for entry in sorted(folder.iterdir()):
            if not entry.is_file() or entry.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            stem = re.sub(r"^_+", "", entry.stem).strip() or entry.stem
            tags = _clean_tags([stem])
            cat = _guess_category(tags, default_category=default_category)
            try:
                imported.append(self.import_file(entry, tags, persona_id=persona_id, category=cat))
            except Exception as exc:
                skipped.append({"file": entry.name, "reason": str(exc)})
        return {"imported": imported, "count": len(imported), "skipped": skipped}

    def get(self, identity: str) -> Optional[Dict[str, Any]]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM avatars WHERE id=?", (identity,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list(self, *, persona_id: str = "", category: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        clauses, params = [], []
        if persona_id:
            clauses.append("(persona_id=? OR persona_id='')")
            params.append(persona_id)
        if category:
            clauses.append("category=?")
            params.append(category)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(500, int(limit or 100))))
        with self.connect() as db:
            rows = db.execute(f"SELECT * FROM avatars {where} ORDER BY created DESC,id LIMIT ?", params).fetchall()
        backup_names = self._existing_names(self.root / "backups")
        cutout_names = self._existing_names(self.root / "cutouts")
        return [self._row_to_dict(row, backup_names=backup_names, cutout_names=cutout_names) for row in rows]

    def search(self, query: str = "", *, persona_id: str = "", category: str = "", limit: int = 12) -> List[Dict[str, Any]]:
        q = str(query or "").strip().casefold()
        max_out = max(1, min(100, int(limit or 12)))
        if not q:
            return self.list(persona_id=persona_id, category=category, limit=max_out)
        words = [w for w in re.split(r"[,，、\s]+", q) if w]
        clauses, params = [], []
        if persona_id:
            clauses.append("(persona_id=? OR persona_id='')")
            params.append(persona_id)
        if category:
            clauses.append("category=?")
            params.append(category)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(500)
        with self.connect() as db:
            rows = db.execute(f"SELECT * FROM avatars {where} ORDER BY created DESC,id LIMIT ?", params).fetchall()
        scored = []
        for row in rows:
            tags = json.loads(row["tags"])
            tags_lower = [t.casefold() for t in tags]
            desc_lower = (row["description"] or "").casefold()
            score = 0
            for t in tags_lower:
                if t == q:
                    score += 10
                elif q in t or t in q:
                    score += 5
            for w in words:
                if any(w in t for t in tags_lower):
                    score += 4
                elif w in desc_lower:
                    score += 2
            if persona_id and (row["persona_id"] or "") == persona_id:
                score += 1
            if score > 0:
                scored.append((score, float(row["created"] or 0.0), row))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        top = scored[:max_out]
        if not top:
            return []
        backup_names = self._existing_names(self.root / "backups")
        cutout_names = self._existing_names(self.root / "cutouts")
        return [{**self._row_to_dict(row, backup_names=backup_names, cutout_names=cutout_names), "score": score} for score, _, row in top]

    def update(
        self,
        identity: str,
        *,
        tags: Any = None,
        category: Optional[str] = None,
        chroma_key: Optional[bool] = None,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        item = self.get(identity)
        if not item:
            raise ValueError("未找到指定形象素材。")
        new_tags = _clean_tags(tags) if tags is not None else item["tags"]
        if not new_tags:
            raise ValueError("形象标签不能为空。")
        new_cat = str(category).strip() if category is not None else item["category"]
        new_chroma = int(bool(chroma_key)) if chroma_key is not None else int(item["chroma_key"])
        new_desc = str(description)[:300] if description is not None else item["description"]
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "UPDATE avatars SET tags=?, category=?, chroma_key=?, description=? WHERE id=?",
                (json.dumps(new_tags, ensure_ascii=False), new_cat, new_chroma, new_desc, identity),
            )
            row = db.execute("SELECT * FROM avatars WHERE id=?", (identity,)).fetchone()
        return self._row_to_dict(row)

    def remove(self, identity: str) -> bool:
        with self.connect() as db:
            cur = db.execute("DELETE FROM avatars WHERE id=?", (identity,))
        return cur.rowcount > 0

    def matting_avatar(
        self,
        identity: str,
        *,
        mode: str = "auto",
        force: bool = True,
    ) -> Dict[str, Any]:
        """Run offline hybrid portrait matting from the immutable backup and persist RGBA cutout PNG."""
        normalized_mode = _normalize_matting_mode(mode)
        item = self.get(identity)
        if not item:
            raise ValueError(f"形象素材不存在: {identity}")
        backup_file = self.ensure_backup(identity)
        item = self.get(identity) or item
        if not force and item.get("has_cutout") and item.get("matted"):
            return item

        cutout_rgba, effective_mode = _compute_cutout_rgba(backup_file, mode=normalized_mode)
        cutout_file = self.root / "cutouts" / f"{identity}.png"
        _atomic_save_rgba_png(cutout_rgba, cutout_file)
        now = time.time()
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """UPDATE avatars
                   SET backup_path=?, cutout_path=?, matted=1, matting_mode=?, matted_at=?
                   WHERE id=?""",
                (str(backup_file), str(cutout_file), effective_mode, now, identity),
            )
            row = db.execute("SELECT * FROM avatars WHERE id=?", (identity,)).fetchone()
        return self._row_to_dict(row)

    def matting_all(
        self,
        *,
        mode: str = "auto",
        force: bool = False,
        persona_id: str = "",
        category: str = "",
    ) -> Dict[str, Any]:
        """Batch-matte all matching avatars in the library while preserving immutable backups."""
        normalized_mode = _normalize_matting_mode(mode)
        items = self.list(persona_id=persona_id, category=category, limit=500)
        results: List[Dict[str, Any]] = []
        matted_count = 0
        skipped = 0
        failed: List[Dict[str, str]] = []
        for item in items:
            self.ensure_backup(item["id"])
            if not force and item.get("has_cutout") and item.get("matted"):
                skipped += 1
                results.append(self.get(item["id"]) or item)
                continue
            try:
                row = self.matting_avatar(item["id"], mode=normalized_mode, force=True)
                matted_count += 1
                results.append(row)
            except Exception as exc:
                failed.append({"id": item["id"], "error": str(exc)})
                results.append(self.get(item["id"]) or item)
        return {
            "avatars": results,
            "count": matted_count,
            "matted_count": matted_count,
            "skipped": skipped,
            "failed": failed,
            "total": len(items),
        }

    def export_cutout(self, identity: str, output_path: Optional[str | Path] = None) -> Path:
        """Return the persisted RGBA cutout PNG path (generating on demand), optionally copying to output_path."""
        item = self.get(identity)
        if not item:
            raise ValueError(f"形象素材不存在: {identity}")
        if item.get("has_cutout") and item.get("cutout_path"):
            cutout_file = Path(item["cutout_path"])
        else:
            try:
                updated = self.matting_avatar(identity, mode="auto", force=True)
                cutout_file = Path(updated["cutout_path"])
            except ValueError:
                if output_path is None:
                    raise
                backup = self.ensure_backup(identity)
                out = Path(output_path).resolve()
                with Image.open(backup) as img:
                    _atomic_save_rgba_png(img, out)
                return out
        if output_path is None:
            return cutout_file
        out = Path(output_path).resolve()
        if out != cutout_file.resolve():
            _atomic_copy(cutout_file, out)
        return out
