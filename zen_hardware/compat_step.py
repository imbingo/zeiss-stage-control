"""Session-scoped, operator-confirmed single-axis moves. No automatic fallback."""
from dataclasses import dataclass
from math import dist, isfinite

from .field_step import FieldStep


def coords(row):
    return (*row['xy_um'], row['z_um'])


def optics(d):
    values = tuple(d.read_optics())
    if len(values) != 2 or values[0] is None or any(v is not None and not isfinite(v) for v in values):
        raise ValueError('物镜或倍率未核实，禁止兼容运动')
    return values


@dataclass(frozen=True)
class Corridor:
    axis: int
    origin: tuple
    radius: float
    optics: tuple

    def check(self, point, margin=0):
        if not all(map(isfinite, (*point, *self.origin, self.radius))):
            raise ValueError('坐标或边界无效')
        for i, (v, start) in enumerate(zip(point, self.origin)):
            if i != self.axis and abs(v-start) > (.5 if i == 2 else 1):
                raise ValueError('非目标轴或转场 Z 偏离已确认基准')
        if abs(point[self.axis]-self.origin[self.axis])+margin > self.radius:
            raise ValueError('超出首次确认的安全范围或不足 1 µm 余量')

    def plan(self, device, current, value, absolute, created):
        self.check(current)
        target = list(current)
        target[self.axis] = value if absolute else current[self.axis]+value
        z = self.axis == 2
        key = 'move_z' if z else 'move_xy'
        values = (target[2],) if z else tuple(target[:2])
        params = dict(zip(('z_um',) if z else ('x_um','y_um'), values))
        step = CompatStep(current, self.radius, id(device), created, (3,0), values, self)
        step.validate(device, key, params)
        return key, params, step


@dataclass(frozen=True)
class CompatStep(FieldStep):
    corridor: Corridor

    def within_clearance(self, travel):
        # The approved interval is fixed around origin, not around each new start.
        # validate() checks both endpoints and the target reserve below.
        return travel <= 2*self.corridor.radius

    def validate(self, d, key, p):
        super().validate(d, key, p)
        c = self.corridor
        if self.expected != (3,0) or self.clearance != c.radius or c.axis not in (0,1,2):
            raise ValueError('兼容条件或安全边界不匹配')
        target = (*self.target,self.reference[2]) if key=='move_xy' else (*self.reference[:2],*self.target)
        if any(a != b for i,(a,b) in enumerate(zip(self.reference,target)) if i != c.axis):
            raise ValueError('禁止跨轴移动')
        c.check(self.reference)
        c.check(target, 1)

    def evidence(self):
        return dict(super().evidence(), mode='manual_3_0', origin_um=self.corridor.origin,
                    axis='XYZ'[self.corridor.axis], optics=self.corridor.optics)


@dataclass(frozen=True)
class Reference:
    session: object
    device: object
    generation: int
    corridor: Corridor
    last: tuple

    def matches(self, w, session, row):
        return (self.session is session and self.device is w.device
                and self.generation == w.action_generation
                and (row['stage'],row['motion']) == (3,0)
                and row.get('optics') == self.corridor.optics
                and dist(row['xy_um'],self.last[:2]) <= 1
                and abs(row['z_um']-self.last[2]) <= .5)
