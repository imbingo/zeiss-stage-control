"""Keyence-style Navigation Map core: coordinate mapping, mosaic stitching, overlap verification & grid generation.

Verified physical stage convention (2026-12-28, ZEISS LSM ZEN 3.14):
- Stage moves RIGHT -> X increases (+X) -> objective observes SAMPLE LEFT.
- Stage moves DOWN  -> Y increases (+Y) -> objective observes SAMPLE TOP.
Therefore on a sample-natural overview canvas (+u = sample right, +v = sample down):
- Default x_sign = -1 (larger X is further LEFT on canvas; clicking right decreases X).
- Default y_sign = -1 (larger Y is further UP on canvas; clicking down decreases Y).

Pure Python + NumPy (no Qt dependency) for deterministic unit testing and offline use.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
import json
from math import floor, isfinite
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np


@dataclass(frozen=True)
class StageAxisConvention:
    """Mapping between sample-natural canvas (+u right, +v down) and stage (X, Y) in µm."""

    x_sign: int = -1
    y_sign: int = -1
    flip_tile_x: bool = False
    flip_tile_y: bool = False

    def __post_init__(self):
        if self.x_sign not in (-1, 1):
            raise ValueError(f"x_sign must be -1 or +1, got {self.x_sign}")
        if self.y_sign not in (-1, 1):
            raise ValueError(f"y_sign must be -1 or +1, got {self.y_sign}")

    def stage_to_canvas_px(
        self,
        x_um: float,
        y_um: float,
        origin_x_um: float,
        origin_y_um: float,
        scale_x_um: float,
        scale_y_um: float,
    ) -> tuple[float, float]:
        """Convert physical stage (X, Y) in µm to canvas pixel (u, v)."""
        u = self.x_sign * (x_um - origin_x_um) / scale_x_um
        v = self.y_sign * (y_um - origin_y_um) / scale_y_um
        return (u, v)

    def canvas_px_to_stage_um(
        self,
        u: float,
        v: float,
        origin_x_um: float,
        origin_y_um: float,
        scale_x_um: float,
        scale_y_um: float,
    ) -> tuple[float, float]:
        """Convert canvas pixel (u, v) back to physical stage (X, Y) in µm."""
        x_um = origin_x_um + self.x_sign * u * scale_x_um
        y_um = origin_y_um + self.y_sign * v * scale_y_um
        return (x_um, y_um)

    def to_dict(self) -> dict:
        return {
            "x_sign": int(self.x_sign),
            "y_sign": int(self.y_sign),
            "flip_tile_x": bool(self.flip_tile_x),
            "flip_tile_y": bool(self.flip_tile_y),
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "StageAxisConvention":
        if not isinstance(data, dict):
            return cls()
        xs = -1 if int(data.get("x_sign", -1)) < 0 else 1
        ys = -1 if int(data.get("y_sign", -1)) < 0 else 1
        return cls(
            x_sign=xs,
            y_sign=ys,
            flip_tile_x=bool(data.get("flip_tile_x", False)),
            flip_tile_y=bool(data.get("flip_tile_y", False)),
        )


@dataclass(frozen=True)
class NavTile:
    """Single acquired tile with physical stage center (x_um, y_um, z_um) and pixel scaling."""

    tile_id: str
    m_index: int
    x_um: float
    y_um: float
    z_um: float | None
    scale_x_um: float
    scale_y_um: float
    image: np.ndarray  # 2D grayscale or 3D RGB
    filename: str = ""
    status: str = "完成"

    @property
    def width_px(self) -> int:
        return int(self.image.shape[1])

    @property
    def height_px(self) -> int:
        return int(self.image.shape[0])

    @property
    def fov_width_um(self) -> float:
        return self.width_px * self.scale_x_um

    @property
    def fov_height_um(self) -> float:
        return self.height_px * self.scale_y_um


@dataclass(frozen=True)
class TilePlacement:
    tile_id: str
    m_index: int
    x_um: float
    y_um: float
    z_um: float | None
    u0: float
    v0: float
    u1: float
    v1: float


@dataclass
class StitchedNavMap:
    """Stitched overview canvas with exact affine coordinate metadata."""

    canvas_u8: np.ndarray  # (H, W) uint8 or (H, W, 3) uint8
    valid_mask: np.ndarray  # (H, W) bool
    origin_x_um: float  # Stage X (µm) at canvas pixel u = 0
    origin_y_um: float  # Stage Y (µm) at canvas pixel v = 0
    scale_x_um: float  # µm per canvas pixel along u
    scale_y_um: float  # µm per canvas pixel along v
    convention: StageAxisConvention
    placements: tuple[TilePlacement, ...]
    tile_fov_w_um: float
    tile_fov_h_um: float
    mean_z_um: float | None
    source_label: str = ""
    source_dir: str = ""
    simulated: bool = False
    warnings: tuple[str, ...] = ()

    @property
    def width_px(self) -> int:
        return int(self.canvas_u8.shape[1])

    @property
    def height_px(self) -> int:
        return int(self.canvas_u8.shape[0])

    @property
    def physical_width_um(self) -> float:
        return self.width_px * self.scale_x_um

    @property
    def physical_height_um(self) -> float:
        return self.height_px * self.scale_y_um

    def stage_to_canvas(self, x_um: float, y_um: float) -> tuple[float, float]:
        return self.convention.stage_to_canvas_px(
            x_um, y_um, self.origin_x_um, self.origin_y_um, self.scale_x_um, self.scale_y_um
        )

    def canvas_to_stage(self, u: float, v: float) -> tuple[float, float]:
        return self.convention.canvas_px_to_stage_um(
            u, v, self.origin_x_um, self.origin_y_um, self.scale_x_um, self.scale_y_um
        )

    def fov_rect_canvas(self, x_um: float, y_um: float) -> tuple[float, float, float, float]:
        """Return (u0, v0, width_px, height_px) of a single FOV centered at stage (x_um, y_um)."""
        uc, vc = self.stage_to_canvas(x_um, y_um)
        w = self.tile_fov_w_um / self.scale_x_um
        h = self.tile_fov_h_um / self.scale_y_um
        return (uc - w * 0.5, vc - h * 0.5, w, h)


def _to_float_or_none(value) -> float | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        v = float(s)
        return v if isfinite(v) else None
    except ValueError:
        return None


def _to_gray_float(arr: np.ndarray) -> np.ndarray:
    if arr.ndim == 3:
        return arr[..., :3].mean(axis=2, dtype=np.float32)
    return arr.astype(np.float32, copy=False)


def _resize_nn(img: np.ndarray, out_h: int, out_w: int) -> np.ndarray:
    """Fast area/nearest-neighbor resize using NumPy (no OpenCV/PIL dependency required)."""
    in_h, in_w = img.shape[:2]
    if in_h == out_h and in_w == out_w:
        return img
    ys = np.clip((np.arange(out_h, dtype=np.float64) + 0.5) * (in_h / out_h) - 0.5, 0, in_h - 1)
    xs = np.clip((np.arange(out_w, dtype=np.float64) + 0.5) * (in_w / out_w) - 0.5, 0, in_w - 1)
    yi = np.rint(ys).astype(np.intp)
    xi = np.rint(xs).astype(np.intp)
    return img[yi[:, None], xi[None, :]]


def load_tile_scan_folder(folder: str | Path) -> tuple[list[NavTile], dict]:
    """Load tiles from a saved `TileScan_Test_*` directory (`tiles.csv` + `M*.tif`)."""
    import tifffile

    root = Path(folder)
    csv_path = root / "tiles.csv"
    if not csv_path.exists():
        raise FileNotFoundError(f"未找到 tiles.csv：{csv_path}")

    meta: dict = {
        "source_dir": str(root),
        "simulated": False,
        "source_label": root.name,
        "warnings": [],
    }
    report_path = root / "report.json"
    if report_path.exists():
        try:
            rep = json.loads(report_path.read_text(encoding="utf-8"))
            meta["simulated"] = bool(rep.get("simulated", False))
            if rep.get("data_source"):
                meta["source_label"] = f"{root.name} ({rep['data_source']})"
        except Exception as exc:
            meta["warnings"].append(f"读取 report.json 失败：{exc}")

    tiles: list[NavTile] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for idx, row in enumerate(reader):
            tile_id = (row.get("tile_id") or f"M{idx:03d}").strip()
            filename = (row.get("filename") or "").strip()
            x_um = _to_float_or_none(row.get("x_um"))
            y_um = _to_float_or_none(row.get("y_um"))
            z_um = _to_float_or_none(row.get("z_um"))
            sx = _to_float_or_none(row.get("scale_x_um"))
            sy = _to_float_or_none(row.get("scale_y_um"))
            m_idx = int(_to_float_or_none(row.get("m_index")) or idx)
            if x_um is None or y_um is None or sx is None or sy is None or sx <= 0 or sy <= 0:
                meta["warnings"].append(f"跳过 {tile_id}：缺少有效 XY 坐标或像素标定")
                continue
            tif_path = root / filename if filename else root / f"{tile_id}.tif"
            if not tif_path.exists():
                meta["warnings"].append(f"跳过 {tile_id}：未找到图像文件 {tif_path.name}")
                continue
            try:
                img = tifffile.imread(str(tif_path))
            except Exception as exc:
                meta["warnings"].append(f"跳过 {tile_id}：读取 TIFF 失败 ({exc})")
                continue
            tiles.append(
                NavTile(
                    tile_id=tile_id,
                    m_index=m_idx,
                    x_um=x_um,
                    y_um=y_um,
                    z_um=z_um,
                    scale_x_um=sx,
                    scale_y_um=sy,
                    image=img,
                    filename=tif_path.name,
                    status=(row.get("status") or "完成").strip(),
                )
            )

    if not tiles:
        raise ValueError(f"目录 {root} 中没有可用于拼接的有效图块")
    return tiles, meta


def stitch_tiles(
    tiles: Sequence[NavTile],
    convention: StageAxisConvention | None = None,
    *,
    max_canvas_dim: int = 4096,
    source_label: str = "",
    source_dir: str = "",
    simulated: bool = False,
    warnings: Sequence[str] = (),
) -> StitchedNavMap:
    """Stitch tiles into a physical-coordinate overview canvas with feathered overlap blending."""
    if not tiles:
        raise ValueError("至少需要 1 个图块才能生成导航地图")
    conv = convention or StageAxisConvention()

    # Determine base physical pixel size from median tile scaling
    base_sx = float(np.median([t.scale_x_um for t in tiles]))
    base_sy = float(np.median([t.scale_y_um for t in tiles]))
    if base_sx <= 0 or base_sy <= 0:
        raise ValueError("像素标定必须大于 0")

    # Compute physical extents along canvas +u and +v axes.
    # For each tile centered at (x_um, y_um), its span in signed canvas coordinates
    # relative to stage (0, 0) is:
    #   u_um = conv.x_sign * x_um  ± fov_w / 2
    #   v_um = conv.y_sign * y_um  ± fov_h / 2
    u_mins, u_maxs, v_mins, v_maxs = [], [], [], []
    for t in tiles:
        uc = conv.x_sign * t.x_um
        vc = conv.y_sign * t.y_um
        hw = t.fov_width_um * 0.5
        hh = t.fov_height_um * 0.5
        u_mins.append(uc - hw)
        u_maxs.append(uc + hw)
        v_mins.append(vc - hh)
        v_maxs.append(vc + hh)

    min_u_um = min(u_mins)
    max_u_um = max(u_maxs)
    min_v_um = min(v_mins)
    max_v_um = max(v_maxs)

    span_u_um = max(max_u_um - min_u_um, base_sx)
    span_v_um = max(max_v_um - min_v_um, base_sy)

    raw_w = int(np.ceil(span_u_um / base_sx))
    raw_h = int(np.ceil(span_v_um / base_sy))

    downsample = 1.0
    if max(raw_w, raw_h) > max_canvas_dim:
        downsample = max(raw_w, raw_h) / float(max_canvas_dim)

    canvas_sx = base_sx * downsample
    canvas_sy = base_sy * downsample
    canvas_w = max(1, int(np.ceil(span_u_um / canvas_sx)))
    canvas_h = max(1, int(np.ceil(span_v_um / canvas_sy)))

    # Stage coordinates corresponding to canvas pixel (0, 0)
    origin_x_um = conv.x_sign * min_u_um
    origin_y_um = conv.y_sign * min_v_um

    is_rgb = any(t.image.ndim == 3 for t in tiles)
    if is_rgb:
        accum = np.zeros((canvas_h, canvas_w, 3), dtype=np.float64)
    else:
        accum = np.zeros((canvas_h, canvas_w), dtype=np.float64)
    weights = np.zeros((canvas_h, canvas_w), dtype=np.float64)

    placements: list[TilePlacement] = []
    for t in tiles:
        img = t.image
        if conv.flip_tile_x:
            img = img[:, ::-1]
        if conv.flip_tile_y:
            img = img[::-1, :]
        if is_rgb and img.ndim == 2:
            img = np.stack([img, img, img], axis=-1)
        elif not is_rgb and img.ndim == 3:
            img = _to_gray_float(img)

        uc, vc = conv.stage_to_canvas_px(
            t.x_um, t.y_um, origin_x_um, origin_y_um, canvas_sx, canvas_sy
        )
        tw = max(1, int(round(t.fov_width_um / canvas_sx)))
        th = max(1, int(round(t.fov_height_um / canvas_sy)))
        u0 = int(round(uc - tw * 0.5))
        v0 = int(round(vc - th * 0.5))
        u1 = u0 + tw
        v1 = v0 + th

        resized = _resize_nn(img, th, tw).astype(np.float64, copy=False)

        # Feathered distance-from-border weight so overlap seams blend smoothly
        wy = np.minimum(np.arange(th) + 1.0, np.arange(th, 0, -1, dtype=np.float64))
        wx = np.minimum(np.arange(tw) + 1.0, np.arange(tw, 0, -1, dtype=np.float64))
        tile_w = np.minimum(wy[:, None], wx[None, :])

        # Clip to canvas bounds
        cu0 = max(0, u0)
        cv0 = max(0, v0)
        cu1 = min(canvas_w, u1)
        cv1 = min(canvas_h, v1)
        if cu1 <= cu0 or cv1 <= cv0:
            continue
        tu0 = cu0 - u0
        tv0 = cv0 - v0
        tu1 = tu0 + (cu1 - cu0)
        tv1 = tv0 + (cv1 - cv0)

        w_patch = tile_w[tv0:tv1, tu0:tu1]
        if is_rgb:
            accum[cv0:cv1, cu0:cu1] += resized[tv0:tv1, tu0:tu1] * w_patch[..., None]
        else:
            accum[cv0:cv1, cu0:cu1] += resized[tv0:tv1, tu0:tu1] * w_patch
        weights[cv0:cv1, cu0:cu1] += w_patch

        placements.append(
            TilePlacement(
                tile_id=t.tile_id,
                m_index=t.m_index,
                x_um=t.x_um,
                y_um=t.y_um,
                z_um=t.z_um,
                u0=float(u0),
                v0=float(v0),
                u1=float(u1),
                v1=float(v1),
            )
        )

    valid_mask = weights > 0
    if is_rgb:
        blended = np.zeros_like(accum)
        blended[valid_mask] = accum[valid_mask] / weights[valid_mask, None]
        vals = blended[valid_mask]
    else:
        blended = np.zeros_like(accum)
        blended[valid_mask] = accum[valid_mask] / weights[valid_mask]
        vals = blended[valid_mask]

    # Display-only contrast stretch on valid pixels; unvisited background stays dark (18)
    if vals.size > 0:
        lo, hi = np.percentile(vals, [0.5, 99.5])
        span = max(float(hi - lo), 1.0)
        scaled = np.clip((blended - lo) / span * 255.0, 0.0, 255.0).astype(np.uint8)
    else:
        scaled = np.zeros_like(blended, dtype=np.uint8)

    if is_rgb:
        canvas_u8 = np.full((canvas_h, canvas_w, 3), 18, dtype=np.uint8)
        canvas_u8[valid_mask] = scaled[valid_mask]
    else:
        canvas_u8 = np.full((canvas_h, canvas_w), 18, dtype=np.uint8)
        canvas_u8[valid_mask] = scaled[valid_mask]

    zs = [t.z_um for t in tiles if t.z_um is not None]
    mean_z = float(np.mean(zs)) if zs else None

    return StitchedNavMap(
        canvas_u8=np.ascontiguousarray(canvas_u8),
        valid_mask=valid_mask,
        origin_x_um=origin_x_um,
        origin_y_um=origin_y_um,
        scale_x_um=canvas_sx,
        scale_y_um=canvas_sy,
        convention=conv,
        placements=tuple(placements),
        tile_fov_w_um=float(np.median([t.fov_width_um for t in tiles])),
        tile_fov_h_um=float(np.median([t.fov_height_um for t in tiles])),
        mean_z_um=mean_z,
        source_label=source_label,
        source_dir=source_dir,
        simulated=simulated,
        warnings=tuple(warnings),
    )


def _ncc(a: np.ndarray, b: np.ndarray) -> float:
    a0 = a.astype(np.float64) - float(a.mean())
    b0 = b.astype(np.float64) - float(b.mean())
    denom = float(np.linalg.norm(a0) * np.linalg.norm(b0))
    if denom <= 1e-12:
        return 0.0
    return float(np.sum(a0 * b0) / denom)


def verify_tile_overlap_orientation(
    tiles: Sequence[NavTile],
    convention: StageAxisConvention | None = None,
) -> dict:
    """Use overlapping tile strips to check whether single-frame images need X/Y flip."""
    conv = convention or StageAxisConvention()
    if len(tiles) < 2:
        return {
            "checked": False,
            "message": "至少需要 2 个相邻重叠图块才能自动检测单帧朝向。",
            "scores": {},
            "recommended": (conv.flip_tile_x, conv.flip_tile_y),
        }

    # Find overlapping pairs
    pairs: list[tuple[NavTile, NavTile, float, float]] = []
    for i in range(len(tiles)):
        for j in range(i + 1, len(tiles)):
            a, b = tiles[i], tiles[j]
            du_um = conv.x_sign * (b.x_um - a.x_um)
            dv_um = conv.y_sign * (b.y_um - a.y_um)
            ov_x = min(a.fov_width_um, b.fov_width_um) - abs(du_um)
            ov_y = min(a.fov_height_um, b.fov_height_um) - abs(dv_um)
            if ov_x > a.scale_x_um * 6 and ov_y > a.scale_y_um * 6:
                pairs.append((a, b, du_um, dv_um))
    if not pairs:
        return {
            "checked": False,
            "message": "未找到存在足够重叠区域（>6 px）的相邻图块对。",
            "scores": {},
            "recommended": (conv.flip_tile_x, conv.flip_tile_y),
        }

    scores: dict[tuple[bool, bool], float] = {}
    for fx in (False, True):
        for fy in (False, True):
            pair_scores = []
            for a, b, du_um, dv_um in pairs[:12]:
                ga = _to_gray_float(a.image)
                gb = _to_gray_float(b.image)
                if fx:
                    ga, gb = ga[:, ::-1], gb[:, ::-1]
                if fy:
                    ga, gb = ga[::-1, :], gb[::-1, :]
                du_px = int(round(du_um / a.scale_x_um))
                dv_px = int(round(dv_um / a.scale_y_um))
                h, w = min(ga.shape[0], gb.shape[0]), min(ga.shape[1], gb.shape[1])
                ga, gb = ga[:h, :w], gb[:h, :w]
                ax0, ax1 = max(0, du_px), min(w, w + du_px)
                ay0, ay1 = max(0, dv_px), min(h, h + dv_px)
                bx0, bx1 = max(0, -du_px), min(w, w - du_px)
                by0, by1 = max(0, -dv_px), min(h, h - dv_px)
                pw = min(ax1 - ax0, bx1 - bx0)
                ph = min(ay1 - ay0, by1 - by0)
                if pw >= 6 and ph >= 6:
                    pa = ga[ay0 : ay0 + ph, ax0 : ax0 + pw]
                    pb = gb[by0 : by0 + ph, bx0 : bx0 + pw]
                    pair_scores.append(_ncc(pa, pb))
            scores[(fx, fy)] = float(np.mean(pair_scores)) if pair_scores else 0.0

    best = max(scores, key=lambda k: scores[k])
    best_score = scores[best]
    cur_score = scores.get((conv.flip_tile_x, conv.flip_tile_y), 0.0)
    return {
        "checked": True,
        "pair_count": len(pairs),
        "recommended": best,
        "best_score": round(best_score, 4),
        "current_score": round(cur_score, 4),
        "scores": {f"flipX={int(k[0])},flipY={int(k[1])}": round(v, 4) for k, v in scores.items()},
        "message": (
            f"已比对 {len(pairs)} 对重叠图块：推荐单帧翻转 "
            f"(水平={best[0]}, 垂直={best[1]})，相关系数 {best_score:.3f}（当前设置 {cur_score:.3f}）。"
        ),
    }


@dataclass(frozen=True)
class NavGridPoint:
    point_id: str
    row: int
    col: int
    x_um: float
    y_um: float
    is_corner: bool = False


def generate_nav_grid(
    x_start_um: float,
    y_start_um: float,
    x_end_um: float,
    y_end_um: float,
    rows: int,
    cols: int,
    *,
    serpentine: bool = True,
    convention: StageAxisConvention | None = None,
) -> list[NavGridPoint]:
    """Generate an N×M measurement grid ordered top-left to bottom-right in sample view."""
    if rows < 1 or cols < 1:
        raise ValueError("网格行数与列数必须 >= 1")
    conv = convention or StageAxisConvention()

    # Order endpoints so index 0 is sample-left / sample-top and index -1 is sample-right / sample-bottom
    xs_pair = (x_start_um, x_end_um)
    ys_pair = (y_start_um, y_end_um)
    x_left, x_right = (max(xs_pair), min(xs_pair)) if conv.x_sign < 0 else (min(xs_pair), max(xs_pair))
    y_top, y_bottom = (max(ys_pair), min(ys_pair)) if conv.y_sign < 0 else (min(ys_pair), max(ys_pair))

    xs = np.linspace(x_left, x_right, cols) if cols > 1 else np.array([(x_left + x_right) * 0.5])
    ys = np.linspace(y_top, y_bottom, rows) if rows > 1 else np.array([(y_top + y_bottom) * 0.5])

    corners = {(0, 0), (0, cols - 1), (rows - 1, 0), (rows - 1, cols - 1)}
    points: list[NavGridPoint] = []
    idx = 1
    for r in range(rows):
        col_order = range(cols) if (not serpentine or r % 2 == 0) else range(cols - 1, -1, -1)
        for c in col_order:
            points.append(
                NavGridPoint(
                    point_id=f"P{idx:03d}",
                    row=r,
                    col=c,
                    x_um=round(float(xs[c]), 3),
                    y_um=round(float(ys[r]), 3),
                    is_corner=(r, c) in corners,
                )
            )
            idx += 1
    return points


def build_demo_tiles(
    center_x_um: float = 29675.0,
    center_y_um: float = 71000.0,
    z_um: float = 1863.0,
    rows: int = 3,
    cols: int = 3,
    convention: StageAxisConvention | None = None,
) -> list[NavTile]:
    """Generate a realistic synthetic multi-tile wafer/die pattern for offline simulation & UI testing."""
    conv = convention or StageAxisConvention()
    w_px, h_px = 288, 224
    sx = sy = 8.8736  # 2555.6 x 1987.7 µm FOV (same physical FOV as 5X Zoom 0.5)
    step_x = w_px * sx * 0.90  # 10% overlap
    step_y = h_px * sy * 0.90

    tiles: list[NavTile] = []
    m = 0
    for r in range(rows):
        col_iter = range(cols) if r % 2 == 0 else range(cols - 1, -1, -1)
        for c in col_iter:
            du = (c - (cols - 1) * 0.5) * step_x
            dv = (r - (rows - 1) * 0.5) * step_y
            x_um = center_x_um + conv.x_sign * du
            y_um = center_y_um + conv.y_sign * dv

            # Render physical sample features (grid lines + fiducial circles + die pads)
            # at exact sample coordinates so adjacent tiles stitch seamlessly!
            uu = (np.arange(w_px, dtype=np.float64) - w_px * 0.5) * sx + du
            vv = (np.arange(h_px, dtype=np.float64) - h_px * 0.5) * sy + dv
            U, V = np.meshgrid(uu, vv)

            base = 42.0 + 18.0 * np.sin(U / 900.0) * np.cos(V / 900.0)
            # Die street lines every 2200 µm
            street_x = np.abs(((U + 1100.0) % 2200.0) - 1100.0) < 45.0
            street_y = np.abs(((V + 1100.0) % 2200.0) - 1100.0) < 45.0
            base = np.where(street_x | street_y, 185.0, base)
            # Fiducial rings & central cross
            dist_c = np.hypot(U, V)
            ring = (dist_c > 520.0) & (dist_c < 620.0)
            cross = ((np.abs(U) < 35.0) & (np.abs(V) < 380.0)) | ((np.abs(V) < 35.0) & (np.abs(U) < 380.0))
            base = np.where(ring | cross, 235.0, base)
            # Corner alignment dots
            for cu, cv in ((-2200.0, -1600.0), (2200.0, -1600.0), (-2200.0, 1600.0), (2200.0, 1600.0)):
                dot = np.hypot(U - cu, V - cv) < 220.0
                base = np.where(dot, 220.0, base)

            img = np.clip(base, 0, 255).astype(np.uint8)
            if conv.flip_tile_x:
                img = img[:, ::-1]
            if conv.flip_tile_y:
                img = img[::-1, :]
            tiles.append(
                NavTile(
                    tile_id=f"M{m:03d}",
                    m_index=m,
                    x_um=round(x_um, 3),
                    y_um=round(y_um, 3),
                    z_um=z_um,
                    scale_x_um=sx,
                    scale_y_um=sy,
                    image=img,
                    filename=f"M{m:03d}.tif",
                )
            )
            m += 1
    return tiles


def export_points_csv(path: str | Path, points: Sequence[NavGridPoint]) -> Path:
    """Save taught or generated navigation points to UTF-8 CSV."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["point_id", "row", "col", "x_um", "y_um", "is_corner"])
        for pt in points:
            writer.writerow([pt.point_id, pt.row, pt.col, f"{pt.x_um:.3f}", f"{pt.y_um:.3f}", int(pt.is_corner)])
    return target
