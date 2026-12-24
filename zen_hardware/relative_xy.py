"""Session-only, single-use XY previews. No relative RPC exists on SimpleStage."""
from dataclasses import dataclass
from math import hypot, isfinite
from time import monotonic

from . import Motion


def read_point(device):
    if not getattr(device, "xy_enabled", True):
        raise ValueError("无 XY 模式不读取载台")
    xy = tuple(v * 1e6 for v in device.read_xy())
    if len(xy) != 2 or not all(map(isfinite, xy)):
        raise ValueError("XY 读回无效")
    return xy


def require_idle(device):
    if device.motion_state() is not Motion.IDLE:
        raise ValueError(getattr(device, "xy_block_reason", "") or "载台未确认空闲")


@dataclass(frozen=True)
class XYPlan:
    start_um: tuple
    origin_um: tuple
    offset_um: tuple
    target_um: tuple
    travel_um: float
    fixed: bool
    created: float
    device_id: int
    blocked: str

    @classmethod
    def preview(cls, device, dx, dy, origin=None):
        start = read_point(device)
        base = start if origin is None else origin
        target = (base[0] + dx, base[1] + dy)
        distance = hypot(target[0] - start[0], target[1] - start[1])
        if not all(map(isfinite, (*target, distance))):
            raise ValueError("请输入有限的 XY 偏移量")
        blocked = ""
        try:
            require_idle(device)
        except ValueError as error:
            blocked = str(error)
        return cls(start, base, (dx, dy), target, distance, origin is not None,
                   monotonic(), id(device), blocked)

    def check(self, device, params):
        if self.blocked:
            raise ValueError(self.blocked)
        if self.device_id != id(device) or self.target_um != (params['x_um'], params['y_um']):
            raise ValueError("连接或目标已变化，请重新预览")
        if self.travel_um == 0:
            raise ValueError("位移为零，无需运动")
        now = read_point(device)
        if hypot(now[0]-self.start_um[0], now[1]-self.start_um[1]) > 1.0:
            raise ValueError("起点已变化超过 1 µm，请重新预览")
        require_idle(device)
        if monotonic() - self.created > 30:
            raise ValueError("预览超过 30 秒，请重新预览")

    def evidence(self):
        return {k: getattr(self, k) for k in
                ('start_um','origin_um','offset_um','target_um','travel_um','fixed')}
