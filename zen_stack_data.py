"""Offline, calibrated Z-stack input. Never infer a plane Z from acquisition settings.

Supported: OME-XML with explicit Plane PositionZ and TIFF mappings, embedded
OME-TIFF, and the versioned ZenSurfaceStack manifest written by this application.
Z values are acquisition metadata, not independent encoder measurements.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import shutil
import tempfile
import xml.etree.ElementTree as ET

import numpy as np
import tifffile

MAX_BYTES = 512 * 1024 * 1024
MAX_XML_BYTES = 16 * 1024 * 1024


class PeakQualityError(ValueError):
    def __init__(self, roi_stats):
        self.roi_stats = roi_stats
        summary = "，".join(f"{label} {count}" for label, count in roi_stats["roi_rejection_counts"].items())
        super().__init__(
            f"Z-stack 峰值质检失败：有效 ROI {roi_stats['valid_roi_count']}/{roi_stats['roi_count']}（{summary}）"
        )


def _xml(data):
    if len(data) > MAX_XML_BYTES:
        raise ValueError("XML 超过 16 MiB 上限")
    # Decode before checking: also rejects DTD/entity declarations in UTF-16/32.
    if isinstance(data, bytes):
        if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            data = data.decode("utf-32")
        elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
            data = data.decode("utf-16")
        else:
            data = data.decode("utf-8-sig")
    if "\x00" in data or "<!DOCTYPE" in data.upper() or "<!ENTITY" in data.upper():
        raise ValueError("XML 不允许 DTD 或实体声明")
    return ET.fromstring(data)


def _tag(e):
    return e.tag.rsplit("}", 1)[-1]


def _children(e, name):
    return [c for c in e if _tag(c) == name]


def _um(value, unit):
    units = {"m": 1e6, "mm": 1e3, "µm": 1.0, "μm": 1.0, "um": 1.0, "nm": 1e-3}
    if unit not in units:
        raise ValueError(f"缺少或不支持的长度单位：{unit!r}")
    result = float(value) * units[unit]
    if not isfinite(result):
        raise ValueError("Z 或像素标定不是有限数值")
    return result


def _relative_file(root, name):
    # A manifest may only reference its own directory tree, on every OS.
    if not name or "\\" in name or ":" in name:
        raise ValueError("图像引用必须是 XML 目录内的相对路径")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError(f"图像不存在或不在 XML 目录内：{name}")
    return path


@dataclass
class StackData:
    pixels: np.ndarray  # ZYX, original integer pixel type
    z_um: np.ndarray
    scale_x_um: float
    scale_y_um: float
    planes: list
    source: str
    z_source: str
    metadata_sha256: str

    def algorithm_input(self):
        """The existing reconstruction algorithm can consume these exact two arrays."""
        return self.pixels, self.z_um.copy()

    def mip(self):
        """Compute maximum intensity projection (YX) preserving original pixel dtype."""
        return compute_mip(self.pixels)

    def fit_gaussian(self, roi_area_px=100, *, stage_xy_um=(None, None)):
        """Fit per-ROI Gaussian peak Z and map ROI centers relative to image center."""
        return fit_zstack_gaussian(
            self.pixels,
            self.z_um,
            scale_x_um=self.scale_x_um,
            scale_y_um=self.scale_y_um,
            roi_area_px=roi_area_px,
            stage_xy_um=stage_xy_um,
        )


def roi_block_side(roi_area_px):
    if isinstance(roi_area_px, bool):
        raise ValueError("最小区域像素数必须为正整数")
    try:
        area = float(roi_area_px)
    except (TypeError, ValueError):
        raise ValueError("最小区域像素数必须为正数") from None
    if not isfinite(area) or area < 1 or abs(area - round(area)) > 1e-6:
        raise ValueError("最小区域像素数必须为 >= 1 的整数")
    return max(1, int(round(int(round(area)) ** 0.5)))


def _peak_quality(signal, peak_index, peak, policy):
    competitor = np.maximum(signal[0], signal[-1])
    tail_count = np.zeros(len(peak), dtype=np.int64)
    tail_energy = np.zeros_like(peak)
    tail = 0.25 * peak
    plateau_start = np.zeros(len(peak), dtype=np.int64)
    rose_into_plateau = np.zeros(len(peak), dtype=bool)
    for i in range(1, len(signal)):
        prev, current = signal[i - 1], signal[i]
        quiet = (prev <= tail) & (current <= tail)
        tail_count += quiet
        tail_energy += np.where(quiet, (current - prev) ** 2, 0)
        separated = (i - 1 < peak_index - 1) | (plateau_start > peak_index + 1)
        local_max = rose_into_plateau & (current < prev) & separated
        competitor = np.maximum(competitor, np.where(local_max, prev, 0))
        changed = current != prev
        plateau_start[changed] = i
        rose_into_plateau[changed] = current[changed] > prev[changed]
    prominence = peak - competitor
    noise = np.maximum(1, np.sqrt(tail_energy / (2 * np.maximum(1, tail_count))))
    snr = prominence / noise
    index = np.arange(len(peak))
    neighbours = np.maximum(
        signal[np.maximum(peak_index - 1, 0), index],
        signal[np.minimum(peak_index + 1, len(signal) - 1), index],
    )
    flat = policy["reject_flat_top"] & (neighbours >= peak)
    reason = np.select(
        [flat, prominence < np.maximum(policy["min_prominence"], policy["min_prominence_fraction"] * peak),
         snr < policy["min_snr"]],
        ["flat_top", "low_prominence", "low_snr"],
        default="",
    )
    return prominence, snr, tail_count, reason


def normalize_xy_registration(value):
    if value is None:
        return None
    matrix = ("xx", "xy", "yx", "yy")
    offsets = ("offset_x_um", "offset_y_um")
    if not isinstance(value, dict) or not set(matrix) <= value.keys() <= set(matrix + offsets):
        raise ValueError("图像到设备 XY 配准须包含 xx、xy、yx、yy，可选 X/Y 中心偏移")
    result = {}
    for key in matrix + offsets:
        raw = value.get(key, 0)
        if key in offsets and (raw is None or (isinstance(raw, str) and not raw.strip())):
            raw = 0
        try:
            number = float(raw) if not isinstance(raw, bool) else float("nan")
        except (TypeError, ValueError, OverflowError):
            number = float("nan")
        if not isfinite(number):
            raise ValueError(f"图像到设备 XY 配准：{key} 须为有限数字")
        result[key] = number
    scale = max(abs(result[key]) for key in matrix)
    if not scale:
        raise ValueError("图像到设备 XY 配准矩阵不可逆")
    xx, xy, yx, yy = (result[key] / scale for key in matrix)
    if abs(xx * yy - xy * yx) <= 1e-12:
        raise ValueError("图像到设备 XY 配准矩阵不可逆或接近奇异")
    return result


def fit_zstack_gaussian(
    images_zyx,
    z_um,
    *,
    scale_x_um,
    scale_y_um,
    roi_area_px=100,
    stage_xy_um=(None, None),
    xy_registration=None,
    estimate_image_center=False,
    peak_quality=None,
):
    """Per-ROI axial Gaussian peak Z fitting with pixel-calibrated XY offsets.

    - `roi_area_px`: target pixel count per ROI block (1 -> 1x1 pixel,
      100 -> 10x10 pixel block; non-squares use round(sqrt(N)) x round(sqrt(N))).
    - ROI offsets in calibrated image µm are relative to the image center.
    - A supplied registration maps those offsets to stage axes and applies
      its center offset to the given stage position. Without registration,
      callers that supply a stage position explicitly assume aligned axes.
    """
    pixels = np.asarray(images_zyx)
    z = np.asarray(z_um, dtype=np.float64)
    if pixels.ndim != 3 or z.ndim != 1 or pixels.shape[0] != z.size:
        raise ValueError("Z-stack 图像必须为三维 (Z, Y, X) 且与逐层 Z 数量一致")
    n_planes, height, width = pixels.shape
    if n_planes < 3:
        raise ValueError("高斯峰值拟合至少需要 3 个 Z 平面")
    if height < 1 or width < 1:
        raise ValueError("图像尺寸无效")
    if not (
        isfinite(scale_x_um)
        and isfinite(scale_y_um)
        and scale_x_um > 0
        and scale_y_um > 0
    ):
        raise ValueError("像素标定无效")
    dz = np.diff(z)
    if not np.isfinite(z).all() or not ((dz > 0).all() or (dz < 0).all()):
        raise ValueError("逐层 Z 必须严格单调且为有限数字")
    side = roi_block_side(roi_area_px)
    if side > height or side > width:
        raise ValueError(
            f"最小区域边长 ({side} px) 超过图像尺寸 ({width} × {height} px)"
        )
    stage_x, stage_y = (
        (None, None) if stage_xy_um is None else (stage_xy_um[0], stage_xy_um[1])
    )
    has_stage_xy = stage_x is not None and stage_y is not None
    if has_stage_xy:
        stage_x, stage_y = float(stage_x), float(stage_y)
        if not (isfinite(stage_x) and isfinite(stage_y)):
            raise ValueError("轴组 XY 坐标不是有限数值")
    elif stage_x is not None or stage_y is not None:
        raise ValueError("轴组 XY 坐标不完整")
    registration = normalize_xy_registration(xy_registration)
    if registration is not None and not has_stage_xy:
        raise ValueError("图像到设备 XY 配准需要实测设备 XY")

    order = np.argsort(z)
    z_sorted = z[order]
    z_min, z_max = float(z_sorted[0]), float(z_sorted[-1])
    stack_sorted = pixels[order]

    n_rows = height // side
    n_cols = width // side
    if side == 1:
        profiles = stack_sorted.astype(np.float64).reshape(n_planes, height * width)
        r_idx, c_idx = np.divmod(np.arange(height * width), width)
        row_start = r_idx
        row_end = r_idx + 1
        col_start = c_idx
        col_end = c_idx + 1
    else:
        cropped = stack_sorted[:, : n_rows * side, : n_cols * side]
        blocks = cropped.reshape(n_planes, n_rows, side, n_cols, side)
        profiles = blocks.mean(axis=(2, 4), dtype=np.float64).reshape(
            n_planes, n_rows * n_cols
        )
        grid_r, grid_c = np.divmod(np.arange(n_rows * n_cols), n_cols)
        row_start = grid_r * side
        row_end = row_start + side
        col_start = grid_c * side
        col_end = col_start + side

    row_center = (row_start + row_end - 1) * 0.5
    col_center = (col_start + col_end - 1) * 0.5
    img_center_x = (width - 1) * 0.5
    img_center_y = (height - 1) * 0.5
    dx_px = col_center - img_center_x
    dy_px = row_center - img_center_y
    dx_um = dx_px * float(scale_x_um)
    dy_um = dy_px * float(scale_y_um)
    if registration is not None:
        x_um = stage_x + registration["offset_x_um"] + registration["xx"] * dx_um + registration["xy"] * dy_um
        y_um = stage_y + registration["offset_y_um"] + registration["yx"] * dx_um + registration["yy"] * dy_um
        if not np.isfinite(x_um).all() or not np.isfinite(y_um).all():
            raise ValueError("图像到设备 XY 配准结果无效")
        xy_coordinate_system = "stage_calibrated"
    elif has_stage_xy:
        x_um, y_um = stage_x + dx_um, stage_y + dy_um
        xy_coordinate_system = "stage_assumed_aligned"
    else:
        x_um = y_um = None
        xy_coordinate_system = "image_relative"

    n_rois = profiles.shape[1]
    baseline = np.min(profiles, axis=0)
    shifted = profiles - baseline
    peak_idx = np.argmax(shifted, axis=0)
    roi_indices = np.arange(n_rois)
    peak_signal = shifted[peak_idx, roi_indices]
    peak_raw = profiles[peak_idx, roi_indices]
    if peak_quality is not None:
        prominence, snr, tail_count, quality_reason = _peak_quality(
            shifted, peak_idx, peak_signal, peak_quality
        )

    # Parabolic log-Gaussian refinement around the discrete peak; weighted 5-point
    # log-Gaussian least squares when 5 interior planes are positive.
    interior = (peak_idx > 0) & (peak_idx < n_planes - 1) & (peak_signal > 0)
    idx_prev = np.clip(peak_idx - 1, 0, n_planes - 1)
    idx_next = np.clip(peak_idx + 1, 0, n_planes - 1)
    z0 = z_sorted[idx_prev]
    z1 = z_sorted[peak_idx]
    z2 = z_sorted[idx_next]

    floor = np.maximum(peak_signal * 1e-6, 1e-12)
    s0 = np.maximum(shifted[idx_prev, roi_indices], floor)
    s1 = np.maximum(shifted[peak_idx, roi_indices], floor)
    s2 = np.maximum(shifted[idx_next, roi_indices], floor)
    y0 = np.log(s0)
    y1 = np.log(s1)
    y2 = np.log(s2)

    u0 = z0 - z1
    u2 = z2 - z1
    denom = u0 * u2 * (u2 - u0)
    safe_denom = np.where(np.abs(denom) > 1e-18, denom, 1.0)
    a2 = (u2 * (y0 - y1) - u0 * (y2 - y1)) / safe_denom
    a1 = (u0 * u0 * (y2 - y1) - u2 * u2 * (y0 - y1)) / safe_denom

    # If >= 5 slices and peak has 2 neighbours on each side, refine with 5-point
    # amplitude-weighted quadratic log-Gaussian fit for noise robustness.
    if n_planes >= 5:
        wide = (
            (peak_idx >= 2)
            & (peak_idx < n_planes - 2)
            & (peak_signal > 0)
        )
        if peak_quality is not None:
            wide &= quality_reason == ""
        if np.any(wide):
            w_rois = np.flatnonzero(wide)
            offsets = np.arange(-2, 3)[:, None]
            win_idx = peak_idx[w_rois][None, :] + offsets
            win_z = z_sorted[win_idx] - z1[w_rois][None, :]
            win_s = np.maximum(
                shifted[win_idx, w_rois[None, :]], floor[w_rois][None, :]
            )
            win_y = np.log(win_s)
            weights = win_s * win_s
            for j, r_i in enumerate(w_rois):
                uj = win_z[:, j]
                wj = weights[:, j]
                yj = win_y[:, j]
                design = np.column_stack((np.ones(5), uj, uj * uj))
                lhs = design.T * wj @ design
                rhs = design.T @ (wj * yj)
                try:
                    c0, c1, c2 = np.linalg.solve(lhs, rhs)
                except np.linalg.LinAlgError:
                    continue
                if c2 < -1e-15:
                    cand = float(z1[r_i] - c1 / (2.0 * c2))
                    if z0[r_i] <= cand <= z2[r_i]:
                        a1[r_i] = c1
                        a2[r_i] = c2

    concave = interior & (a2 < -1e-15)
    safe_a2 = np.where(concave, a2, -1.0)
    delta = np.where(concave, -a1 / (2.0 * safe_a2), 0.0)
    peak_z = z1 + delta
    in_bracket = concave & (peak_z >= z0) & (peak_z <= z2) & np.isfinite(peak_z)
    peak_z = np.where(in_bracket, peak_z, z1)
    sigma_um = np.where(in_bracket, np.sqrt(-0.5 / safe_a2), 0.0)
    valid = in_bracket & (peak_z >= z_min) & (peak_z <= z_max)
    reason = np.where(valid, "", "invalid_fit")
    if peak_quality is not None:
        reason = np.where(quality_reason != "", quality_reason, reason)
        valid &= reason == ""
    rejected, counts = np.unique(reason[~valid], return_counts=True)
    roi_stats = dict(
        roi_count=int(n_rois),
        valid_roi_count=int(np.count_nonzero(valid)),
        roi_rejection_counts={str(label): int(count) for label, count in zip(rejected, counts)},
    )
    if peak_quality is not None and roi_stats["valid_roi_count"] < peak_quality["min_valid_roi_fraction"] * n_rois:
        raise PeakQualityError(roi_stats)

    if not np.any(valid):
        raise ValueError("Z-stack 高斯拟合未找到有效峰值平面（信号平坦或峰值位于边界层）")

    valid_z = peak_z[valid]
    median_z_um = float(np.median(valid_z))
    center_z_um = median_z_um
    center_z_method = "roi_median"
    if (has_stage_xy or estimate_image_center) and valid_z.size >= 3:
        vx = dx_um[valid]
        vy = dy_um[valid]
        if vx.min() <= 0 <= vx.max() and vy.min() <= 0 <= vy.max():
            design = np.column_stack((vx, vy, np.ones(vx.size)))
            coeffs, _, rank, _ = np.linalg.lstsq(design, valid_z, rcond=None)
            if rank == 3 and z_min <= coeffs[2] <= z_max:
                center_z_um = float(coeffs[2])
                center_z_method = "image_center_plane"

    rois = []
    for i in range(n_rois):
        rois.append(
            dict(
                roi_index=int(i),
                row_start=int(row_start[i]),
                row_end=int(row_end[i]),
                col_start=int(col_start[i]),
                col_end=int(col_end[i]),
                row_center_px=float(row_center[i]),
                col_center_px=float(col_center[i]),
                dx_px=float(dx_px[i]),
                dy_px=float(dy_px[i]),
                dx_um=float(dx_um[i]),
                dy_um=float(dy_um[i]),
                x_um=float(x_um[i]) if has_stage_xy else None,
                y_um=float(y_um[i]) if has_stage_xy else None,
                z_um=float(peak_z[i]) if valid[i] else None,
                discrete_peak_z_um=float(z1[i]),
                peak_intensity=float(peak_raw[i]),
                baseline_intensity=float(baseline[i]),
                gaussian_sigma_um=float(sigma_um[i]) if valid[i] else None,
                valid=bool(valid[i]),
                invalid_reason=str(reason[i]),
            )
        )
        if peak_quality is not None:
            rois[-1].update(
                peak_prominence=float(prominence[i]),
                peak_snr=float(snr[i]),
                noise_tail_pairs=int(tail_count[i]),
            )

    valid_xyz = np.column_stack(
        (
            x_um[valid] if has_stage_xy else dx_um[valid],
            y_um[valid] if has_stage_xy else dy_um[valid],
            valid_z,
        )
    )
    height_map = np.where(valid, peak_z, np.nan).reshape(n_rows, n_cols)
    return dict(
        method="gaussian_peak_z",
        roi_area_px=int(round(float(roi_area_px))),
        roi_side_px=int(side),
        grid_shape=[int(n_rows), int(n_cols)],
        image_shape=[int(n_planes), int(height), int(width)],
        image_center_px=[float(img_center_x), float(img_center_y)],
        scale_x_um=float(scale_x_um),
        scale_y_um=float(scale_y_um),
        stage_x_um=stage_x,
        stage_y_um=stage_y,
        xy_coordinate_system=xy_coordinate_system,
        xy_registration=registration,
        z_um=float(center_z_um),
        center_z_method=center_z_method,
        median_z_um=median_z_um,
        mean_z_um=float(np.mean(valid_z)),
        min_z_um=float(np.min(valid_z)),
        max_z_um=float(np.max(valid_z)),
        **roi_stats,
        peak_quality=peak_quality,
        rois=rois,
        valid_xyz_um=valid_xyz,
        height_map_um=height_map,
    )


def compute_mip(pixels):
    """Compute maximum intensity projection (YX) from a 3D ZYX stack without changing dtype."""
    arr = np.asarray(pixels)
    if arr.ndim != 3 or min(arr.shape) < 1:
        raise ValueError("MIP 最大光强投影要求非空三维 (Z, Y, X) 单通道堆栈")
    return np.max(arr, axis=0)


def save_mip_tiff(path, mip, *, scale_x_um=None, scale_y_um=None):
    """Atomically write a lossless 2D MIP TIFF and return basic intensity metadata."""
    arr = np.asarray(mip)
    if arr.ndim != 2 or min(arr.shape) < 1:
        raise ValueError("MIP 图像必须为非空二维数组")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tif.tmp")
    kwargs = {"photometric": "minisblack", "metadata": None}
    if (
        scale_x_um is not None
        and scale_y_um is not None
        and isfinite(float(scale_x_um))
        and isfinite(float(scale_y_um))
        and float(scale_x_um) > 0
        and float(scale_y_um) > 0
    ):
        # TIFF resolution in pixels per centimeter (1 cm = 1e4 um).
        kwargs["resolution"] = (1e4 / float(scale_x_um), 1e4 / float(scale_y_um))
        kwargs["resolutionunit"] = "CENTIMETER"
    try:
        with tmp.open("wb") as handle:
            tifffile.imwrite(handle, arr, **kwargs)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return {
        "file": path.name,
        "width": int(arr.shape[1]),
        "height": int(arr.shape[0]),
        "dtype": str(arr.dtype),
        "min": float(np.min(arr)),
        "max": float(np.max(arr)),
    }


def expand_height_map(height_map_um, target_shape, roi_side_px=1):
    """Expand a block-grid height map (n_rows, n_cols) onto full image shape (H, W)."""
    hmap = np.asarray(height_map_um, dtype=np.float64)
    if hmap.ndim != 2 or min(hmap.shape) < 1:
        raise ValueError("高度图必须为非空二维矩阵")
    height, width = int(target_shape[0]), int(target_shape[1])
    side = max(1, int(roi_side_px))
    if side == 1 and hmap.shape == (height, width):
        return hmap
    full = np.full((height, width), np.nan, dtype=np.float64)
    repeated = np.repeat(np.repeat(hmap, side, axis=0), side, axis=1)
    h_copy = min(height, repeated.shape[0])
    w_copy = min(width, repeated.shape[1])
    full[:h_copy, :w_copy] = repeated[:h_copy, :w_copy]
    return full


def render_height_view_png(
    mip,
    height_map_um,
    *,
    mode="overlay",
    roi_side_px=1,
    scale_x_um=None,
    scale_y_um=None,
    alpha=0.55,
    dpi=120,
):
    """Render 'mip', 'height', or 'overlay' (height colormap on MIP grayscale) as PNG bytes.

    Uses matplotlib's object-oriented Figure + FigureCanvasAgg so it is safe in worker threads.
    """
    import io
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    if mode not in ("mip", "height", "overlay"):
        raise ValueError(f"不支持的视图模式：{mode}")
    mip_arr = None if mip is None else np.asarray(mip)
    if mode in ("mip", "overlay") and (mip_arr is None or mip_arr.ndim != 2 or min(mip_arr.shape) < 1):
        raise ValueError("缺少有效的 MIP 二维灰度图像")
    hmap = None if height_map_um is None else np.asarray(height_map_um, dtype=np.float64)
    if mode in ("height", "overlay") and (hmap is None or hmap.ndim != 2 or min(hmap.shape) < 1):
        raise ValueError("缺少有效的二维高度图矩阵")

    if mip_arr is not None:
        img_h, img_w = mip_arr.shape
    else:
        img_h, img_w = hmap.shape
    aspect = img_w / max(img_h, 1)
    fig_w = min(8.0, max(4.8, 4.6 * aspect + 1.2))
    fig_h = max(3.6, min(6.2, fig_w / max(aspect, 0.5)))
    fig = Figure(figsize=(fig_w, fig_h), dpi=dpi)
    canvas = FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    use_um = (
        scale_x_um is not None
        and scale_y_um is not None
        and isfinite(float(scale_x_um))
        and isfinite(float(scale_y_um))
        and float(scale_x_um) > 0
        and float(scale_y_um) > 0
    )
    extent = (
        [0.0, img_w * float(scale_x_um), img_h * float(scale_y_um), 0.0]
        if use_um
        else None
    )

    if mode in ("mip", "overlay"):
        low, high = np.percentile(mip_arr, [1, 99.5])
        if high <= low:
            low, high = float(np.min(mip_arr)), float(np.max(mip_arr))
        if high <= low:
            high = low + 1.0
        ax.imshow(
            mip_arr,
            cmap="gray",
            vmin=float(low),
            vmax=float(high),
            extent=extent,
            interpolation="nearest",
        )

    if mode in ("height", "overlay"):
        full_h = (
            expand_height_map(hmap, (img_h, img_w), roi_side_px=roi_side_px)
            if mip_arr is not None
            else hmap
        )
        valid = np.isfinite(full_h)
        if np.any(valid):
            z_vals = full_h[valid]
            z_low, z_high = np.percentile(z_vals, [1, 99])
            if z_high <= z_low:
                z_low, z_high = float(np.min(z_vals)), float(np.max(z_vals))
            if z_high <= z_low:
                z_low -= 0.5
                z_high += 0.5
            masked = np.ma.masked_invalid(full_h)
            cmap = fig.canvas.figure.axes[0].figure.colormaps if hasattr(fig, "colormaps") else None
            import matplotlib
            cm = matplotlib.colormaps["turbo"].copy()
            cm.set_bad(alpha=0.0 if mode == "overlay" else 1.0, color="none" if mode == "overlay" else "#1e293b")
            im = ax.imshow(
                masked,
                cmap=cm,
                vmin=float(z_low),
                vmax=float(z_high),
                alpha=float(alpha) if mode == "overlay" else 1.0,
                extent=extent,
                interpolation="nearest",
            )
            cbar = fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
            cbar.set_label("Z (µm)")
        else:
            ax.text(
                0.5,
                0.5,
                "无有效高度数据",
                ha="center",
                va="center",
                transform=ax.transAxes,
                color="#f8fafc",
            )

    if use_um:
        ax.set_xlabel("X (µm)")
        ax.set_ylabel("Y (µm)")
    else:
        ax.set_xlabel("X (px)")
        ax.set_ylabel("Y (px)")
    fig.tight_layout()
    buf = io.BytesIO()
    canvas.print_png(buf)
    return buf.getvalue()


def save_height_mip_overlay(
    path,
    mip,
    height_map_um,
    *,
    roi_side_px=1,
    scale_x_um=None,
    scale_y_um=None,
    alpha=0.55,
    png_bytes=None,
):
    """Atomically write a height-colormap + MIP-grayscale overlay PNG."""
    if png_bytes is None:
        png_bytes = render_height_view_png(
            mip,
            height_map_um,
            mode="overlay",
            roi_side_px=roi_side_px,
            scale_x_um=scale_x_um,
            scale_y_um=scale_y_um,
            alpha=alpha,
        )
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".png.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(png_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path.name


def save_gaussian_result(
    folder, fit_result, *, pixels=None, z_um=None, mip=None, overlay_png=None, include_mip=True
):
    """Persist ROI CSV, JSON summary, MIP fusion TIFF, height+MIP overlay PNG and numpy arrays atomically."""
    import csv

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    mip_info = None
    overlay_file = None
    if pixels is not None:
        np.save(folder / "images_zyx.npy", np.asarray(pixels), allow_pickle=False)
        if include_mip and mip is None:
            mip = compute_mip(pixels)
    if include_mip and mip is not None:
        mip_info = save_mip_tiff(
            folder / "mip.tif",
            mip,
            scale_x_um=fit_result.get("scale_x_um"),
            scale_y_um=fit_result.get("scale_y_um"),
        )
        overlay_file = save_height_mip_overlay(
            folder / "height_mip_overlay.png",
            mip,
            fit_result["height_map_um"],
            roi_side_px=fit_result.get("roi_side_px", 1),
            scale_x_um=fit_result.get("scale_x_um"),
            scale_y_um=fit_result.get("scale_y_um"),
            png_bytes=overlay_png,
        )
    if z_um is not None:
        np.save(
            folder / "z_um.npy",
            np.asarray(z_um, dtype=np.float64),
            allow_pickle=False,
        )
    np.save(
        folder / "roi_xyz_um.npy",
        np.asarray(fit_result["valid_xyz_um"], dtype=np.float64),
        allow_pickle=False,
    )
    np.save(
        folder / "roi_height_map_um.npy",
        np.asarray(fit_result["height_map_um"], dtype=np.float64),
        allow_pickle=False,
    )
    csv_fields = [
        "roi_index",
        "row_start",
        "row_end",
        "col_start",
        "col_end",
        "col_center_px",
        "row_center_px",
        "dx_px",
        "dy_px",
        "dx_um",
        "dy_um",
        "x_um",
        "y_um",
        "z_um",
        "discrete_peak_z_um",
        "peak_intensity",
        "baseline_intensity",
        "gaussian_sigma_um",
        "peak_prominence",
        "peak_snr",
        "noise_tail_pairs",
        "invalid_reason",
        "valid",
    ]
    csv_target = folder / "roi_gaussian.csv"
    csv_tmp = csv_target.with_suffix(".csv.tmp")
    with csv_tmp.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        for r in fit_result["rois"]:
            writer.writerow(
                {k: ("" if r.get(k) is None else r.get(k)) for k in csv_fields}
            )
        stream.flush()
        os.fsync(stream.fileno())
    csv_tmp.replace(csv_target)

    summary = {
        k: v
        for k, v in fit_result.items()
        if k not in ("valid_xyz_um", "height_map_um", "rois")
    }
    summary["roi_csv"] = "roi_gaussian.csv"
    summary["roi_xyz_npy"] = "roi_xyz_um.npy"
    summary["roi_height_map_npy"] = "roi_height_map_um.npy"
    if mip_info is not None:
        summary["mip_file"] = mip_info["file"]
        summary["mip_stats"] = mip_info
    if overlay_file is not None:
        summary["overlay_file"] = overlay_file
    if len(fit_result["rois"]) <= 4096:
        summary["rois"] = fit_result["rois"]
    from zen_records import write_json

    write_json(folder / "gaussian_fit.json", summary)
    return summary



def _check_stack_read_budget(pixel_bytes):
    if pixel_bytes * 2 > MAX_BYTES:
        raise ValueError("堆栈工作内存超过 512 MiB 上限")


def validate_stack_import_metadata(z, scale, pixel_bytes=0):
    if not 2 <= len(z) <= 4096:
        raise ValueError("需要 2 至 4096 个完整 Z 平面")
    if not all(isfinite(v) and v > 0 for v in scale):
        raise ValueError("尺寸或像素标定无效")
    dz = np.diff(z)
    if not np.isfinite(z).all() or not ((dz > 0).all() or (dz < 0).all()):
        raise ValueError("逐层 Z 必须严格递增或递减，不能重复或混序")
    _check_stack_read_budget(pixel_bytes)


def _read_planes(specs, size, scale, source, z_source, digest):
    z = np.array([s["z_um"] for s in specs], dtype=np.float64)
    validate_stack_import_metadata(z, scale)
    pixels, dtype, seen, hashes, count = [], None, set(), {}, 0
    signatures = {}

    def signature(path):
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino

    for spec in specs:
        path = Path(spec["file"])
        key = (str(path), spec["page"])
        if key in seen:
            raise ValueError("同一图像页被重复映射")
        seen.add(key)
        if path not in hashes:
            signatures[path] = signature(path)
            h = sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(block)
            hashes[path] = h.hexdigest()
        with tifffile.TiffFile(path) as tif:
            if not 0 <= spec["page"] < len(tif.pages):
                raise ValueError("TIFF 图像页缺失")
            page = tif.pages[spec["page"]]
            if len(page.shape) != 2 or tuple(page.shape) != size:
                raise ValueError("只支持同尺寸的二维灰度平面，拒绝颜色或隐式展平")
            if page.dtype.kind != "u" or page.dtype.itemsize not in (1, 2):
                raise ValueError("仅支持无损 uint8/uint16 灰度数据")
            if dtype is not None and page.dtype != dtype:
                raise ValueError("各层位深不一致")
            dtype = page.dtype
            count += int(np.prod(size)) * dtype.itemsize
            # Reserve room for the final contiguous array as well as individual planes.
            _check_stack_read_budget(count)
            pixels.append(page.asarray())
        spec["sha256"] = hashes[path]
    if any(signature(path) != initial for path, initial in signatures.items()):
        raise ValueError("读取期间源图像发生变化，请等待保存完成后重新导入")
    return StackData(np.stack(pixels), z, *scale, specs, str(source), z_source, digest)


def load_stack(path, *, channel=0, timepoint=0, image_index=0):
    """Load actual per-plane metadata. No first+step fallback, no automatic acquisition."""
    path = Path(path).resolve()
    if any(type(v) is not int or v < 0 for v in (channel, timepoint, image_index)):
        raise ValueError("图像、通道、时间索引必须是非负整数")
    embedded = path.suffix.lower() in (".tif", ".tiff")
    if embedded:
        with tifffile.TiffFile(path) as tif:
            data = tif.ome_metadata
        if not data:
            raise ValueError("TIFF 没有 OME 元数据；请选择配套 XML")
        data = data.encode("utf-8")
    else:
        if path.stat().st_size > MAX_XML_BYTES:
            raise ValueError("XML 超过 16 MiB 上限")
        data = path.read_bytes()
    root = _xml(data)
    digest = sha256(data).hexdigest()
    specs = []
    if _tag(root) == "ZenSurfaceStack":
        if root.get("version") != "1" or root.get("complete") != "true":
            raise ValueError("不是受支持的完整堆栈清单")
        if channel or timepoint or image_index:
            raise ValueError("工作站清单只包含已选择的单通道、单时刻数据")
        size = (int(root.attrib["height"]), int(root.attrib["width"]))
        scale = tuple(
            _um(root.attrib[k], root.get("unit")) for k in ("scale_x", "scale_y")
        )
        planes = _children(root, "Plane")
        if int(root.attrib["count"]) != len(planes):
            raise ValueError("清单层数不完整")
        for index, p in enumerate(planes):
            if int(p.attrib["index"]) != index:
                raise ValueError("清单层号不连续或重复")
            specs.append(
                dict(
                    index=index,
                    file=str(_relative_file(path.parent, p.get("file"))),
                    page=int(p.get("page", "0")),
                    z_um=_um(p.attrib["z"], root.get("unit")),
                )
            )
        z_source = root.get("z_source", "metadata")
    elif _tag(root) == "OME":
        images = _children(root, "Image")
        if image_index >= len(images):
            raise ValueError("所选 Image 不存在")
        blocks = _children(images[image_index], "Pixels")
        if len(blocks) != 1:
            raise ValueError("缺少唯一 Pixels 定义")
        p = blocks[0]
        sizes = {a: int(p.attrib["Size" + a]) for a in "XYZCT"}
        if sizes["C"] <= channel or sizes["T"] <= timepoint:
            raise ValueError("所选通道或时间点不存在")
        if not 2 <= sizes["Z"] <= 4096 or min(sizes.values()) < 1:
            raise ValueError("OME 维度无效或 Z 层数超限")
        size = (sizes["Y"], sizes["X"])
        scale = tuple(
            _um(p.attrib["PhysicalSize" + a], p.get("PhysicalSize" + a + "Unit", "µm"))
            for a in "XY"
        )
        if any(
            int(c.get("SamplesPerPixel", "1")) != 1 for c in _children(p, "Channel")
        ):
            raise ValueError("不支持 RGB/交错采样通道")
        order = p.get("DimensionOrder", "")
        if not order.startswith("XY") or set(order) != set("XYZCT") or len(order) != 5:
            raise ValueError("OME DimensionOrder 无效")
        axes = order[2:]
        positions = {}
        for plane in _children(p, "Plane"):
            c, t, z = (int(plane.attrib["The" + a]) for a in "CTZ")
            if not (
                0 <= c < sizes["C"] and 0 <= t < sizes["T"] and 0 <= z < sizes["Z"]
            ):
                raise ValueError("OME Plane 索引越界")
            if c != channel or t != timepoint:
                continue
            if z in positions:
                raise ValueError("OME Plane 层号重复")
            if "PositionZ" not in plane.attrib:
                raise ValueError("OME 缺少逐层 PositionZ，拒绝用步进补值")
            positions[z] = _um(
                plane.attrib["PositionZ"], plane.get("PositionZUnit", "µm")
            )
        mapping = {}
        for td in _children(p, "TiffData"):
            start = {a: int(td.get("First" + a, "0")) for a in axes}
            if any(not 0 <= start[a] < sizes[a] for a in axes):
                raise ValueError("OME TiffData 首层索引越界")
            uuids = _children(td, "UUID")
            if len(uuids) > 1:
                raise ValueError("OME 图像文件引用不唯一")
            name = uuids[0].get("FileName") if uuids else None
            file = (
                _relative_file(path.parent, name)
                if name
                else (path if embedded else None)
            )
            if file is None:
                raise ValueError("外置 OME-XML 缺少 TIFF FileName")
            with tifffile.TiffFile(file) as tif:
                n_pages = len(tif.pages)
            n = int(td.get("PlaneCount", "1" if "IFD" in td.attrib else str(n_pages)))
            if n < 1 or n > sizes["Z"] * sizes["C"] * sizes["T"]:
                raise ValueError("OME PlaneCount 无效")
            if int(td.get("IFD", "0")) < 0 or int(td.get("IFD", "0")) + n > n_pages:
                raise ValueError("TIFF 图像页缺失")
            if n > 262144:
                raise ValueError("OME 映射数量超出支持上限")
            offset, stride = 0, 1
            for a in axes:
                offset += start[a] * stride
                stride *= sizes[a]
            for j in range(n):
                remaining = offset + j
                coords = {}
                for a in axes:
                    coords[a] = remaining % sizes[a]
                    remaining //= sizes[a]
                if remaining:
                    raise ValueError("OME TiffData 映射超出维度")
                if coords["C"] != channel or coords["T"] != timepoint:
                    continue
                z = coords["Z"]
                if z in mapping:
                    raise ValueError("OME TIFF 层映射重复")
                mapping[z] = (file, int(td.get("IFD", "0")) + j)
        if set(positions) != set(range(sizes["Z"])) or set(mapping) != set(positions):
            raise ValueError("OME 缺层：图像映射与逐层 Z 元数据必须完整对应")
        for index in range(sizes["Z"]):
            file, page = mapping[index]
            specs.append(
                dict(
                    index=index,
                    file=str(file),
                    page=page,
                    z_um=positions[index],
                    channel=channel,
                    timepoint=timepoint,
                    image_index=image_index,
                )
            )
        z_source = "ome_plane_position_z"
    else:
        raise ValueError(
            "尚不支持此 XML 格式；支持 OME-XML 和工作站堆栈清单。实验配置不能代替采集元数据"
        )
    if min(size) < 1:
        raise ValueError("尺寸或像素标定无效")
    return _read_planes(specs, size, scale, path, z_source, digest)


def write_stack_xml(path, planes, *, width, height, scale_x_um, scale_y_um, z_source, complete=True):
    """Write app-owned schema; incomplete captures are diagnostic only."""
    root = ET.Element(
        "ZenSurfaceStack",
        version="1",
        complete="true" if complete else "false",
        count=str(len(planes)),
        width=str(width),
        height=str(height),
        unit="µm",
        scale_x=str(scale_x_um),
        scale_y=str(scale_y_um),
        z_source=z_source,
    )
    for index, plane in enumerate(planes):
        ET.SubElement(
            root,
            "Plane",
            index=str(index),
            file=plane["file"],
            page=str(plane.get("page", 0)),
            z=repr(float(plane["z_um"])),
        )
    path = Path(path)
    tmp = path.with_suffix(".xml.tmp")
    created = False
    try:
        with tmp.open("xb") as stream:
            created = True
            ET.ElementTree(root).write(stream, encoding="utf-8", xml_declaration=True)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            raise FileExistsError("堆栈 XML 已存在，拒绝覆盖")
        tmp.rename(path)
    finally:
        if created:
            tmp.unlink(missing_ok=True)


def export_stack(stack, destination, *, roi_area_px=None, stage_xy_um=(None, None)):
    """Portable TIFF+XML and algorithm arrays. Publish directory only after all saves succeed."""
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("请选择不存在的输出子目录，拒绝覆盖已有结果")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".stack-", dir=destination.parent))
    try:
        planes = []
        for i, image in enumerate(stack.pixels):
            name = f"z_{i:04d}.tif"
            tifffile.imwrite(
                temporary / name, image, photometric="minisblack", metadata=None
            )
            planes.append(dict(file=name, z_um=float(stack.z_um[i])))
        write_stack_xml(
            temporary / "stack.xml",
            planes,
            width=stack.pixels.shape[2],
            height=stack.pixels.shape[1],
            scale_x_um=stack.scale_x_um,
            scale_y_um=stack.scale_y_um,
            z_source=stack.z_source,
        )
        np.save(temporary / "images_zyx.npy", stack.pixels, allow_pickle=False)
        np.save(temporary / "z_um.npy", stack.z_um, allow_pickle=False)
        mip_arr = stack.mip()
        mip_info = save_mip_tiff(
            temporary / "mip.tif",
            mip_arr,
            scale_x_um=stack.scale_x_um,
            scale_y_um=stack.scale_y_um,
        )
        fit_summary = None
        if roi_area_px is not None:
            fit_result = stack.fit_gaussian(roi_area_px, stage_xy_um=stage_xy_um)
            fit_summary = save_gaussian_result(temporary, fit_result, mip=mip_arr)
        provenance = dict(
            schema_version=1,
            source=stack.source,
            z_source=stack.z_source,
            metadata_sha256=stack.metadata_sha256,
            planes=stack.planes,
            axes="ZYX",
            z_unit="µm",
            mip_file=mip_info["file"],
            mip_stats=mip_info,
            height_map_computed=fit_summary is not None,
        )
        if fit_summary is not None:
            provenance["overlay_file"] = fit_summary.get("overlay_file")
        if fit_summary is not None:
            provenance["gaussian_fit"] = {
                "roi_area_px": fit_summary["roi_area_px"],
                "roi_side_px": fit_summary["roi_side_px"],
                "z_um": fit_summary["z_um"],
                "roi_count": fit_summary["roi_count"],
                "valid_roi_count": fit_summary["valid_roi_count"],
                "roi_csv": fit_summary["roi_csv"],
            }
        (temporary / "source.json").write_text(
            json.dumps(provenance, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return destination
