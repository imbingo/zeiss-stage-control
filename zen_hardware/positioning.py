"""Read-only XY checks shared by real and simulated devices."""

from math import hypot, isfinite
from threading import Event
from time import monotonic

from . import Device, Motion, MoveFailed


class PositionCheckInterrupted(RuntimeError):
    """The caller requested that positioning checks stop."""


def check_xy(device: Device, target: tuple[float, float], tolerance_m: float):
    """Read XY and report whether the radial error is within tolerance."""
    if not isfinite(tolerance_m) or tolerance_m <= 0:
        raise ValueError("XY 容差必须为有限正数")
    if not all(map(isfinite, target)):
        raise ValueError("目标 XY 必须为有限坐标")
    x, y = device.read_xy()
    if not (isfinite(x) and isfinite(y)):
        raise MoveFailed("载物台返回无效 XY")
    return (x, y), hypot(x - target[0], y - target[1]) <= tolerance_m


def wait_for_arrival(
    device: Device,
    target: tuple[float, float],
    tolerance_m: float,
    timeout_seconds: float,
    stop: Event,
    *,
    on_read=None,
) -> tuple[float, float]:
    """Verify XY idle and position after a move, without issuing commands."""
    if not isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("到位超时必须为有限正数")
    deadline = monotonic() + timeout_seconds
    compat = bool(getattr(device, "position_stability_compat", False))
    stable_reads = 0
    previous_xy = None
    drift_limit = min(tolerance_m, 1e-6)
    while True:
        if stop.is_set():
            raise PositionCheckInterrupted("已请求停止后续采集，设备状态需独立确认")
        state = device.motion_state()
        if state not in (Motion.IDLE, Motion.MOVING):
            raise MoveFailed(getattr(device, "xy_block_reason", "") or "XY 运动状态无法确认")
        raw_motion = getattr(device, "last_xy_motion", {}).get("raw_state")
        use_stability = compat and raw_motion == 0
        if state is Motion.IDLE:
            xy, within_tolerance = check_xy(device, target, tolerance_m)
            if on_read is not None:
                on_read(xy)
            if stop.is_set():
                raise PositionCheckInterrupted("已请求停止后续采集，设备状态需独立确认")
            if not use_stability:
                if within_tolerance:
                    # A fresh in-tolerance read is a valid confirmation even if the
                    # deadline passed between polls; the timeout only bounds the wait.
                    return xy
            else:
                unchanged = (
                    previous_xy is None
                    or hypot(xy[0] - previous_xy[0], xy[1] - previous_xy[1]) <= drift_limit
                )
                if within_tolerance and unchanged:
                    stable_reads += 1
                    previous_xy = xy
                    if stable_reads >= 4:
                        return xy
                else:
                    stable_reads = 1 if within_tolerance else 0
                    previous_xy = xy if within_tolerance else None
        else:
            stable_reads = 0
            previous_xy = None
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise MoveFailed("XY 到位确认超时")
        wait_step = (0.20 if stable_reads == 3 else 0.10) if use_stability else 0.05
        stop.wait(min(remaining, wait_step))


def xy_deviation(target_um, actual_m):
    """Position evidence only. Even a perfect match cannot establish idle."""
    if not all(map(isfinite, (*target_um, *actual_m))):
        raise ValueError("XY 目标或位置读回无效")
    x, y = (v * 1e6 for v in actual_m)
    dx, dy = x - target_um[0], y - target_um[1]
    distance = hypot(dx, dy)
    if not isfinite(distance):
        raise ValueError("XY 偏差超出计算范围")
    return dict(target_um=list(target_um), actual_um=[x, y], dx_um=dx, dy_um=dy,
                distance_um=distance, tolerance_um=1.0, within_tolerance=distance <= 1.0)
