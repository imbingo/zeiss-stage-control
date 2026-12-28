"""Bounded engineering steps only. Never translate missing feedback to IDLE."""
from dataclasses import dataclass
from math import dist, isfinite
from threading import Event, Lock
from time import monotonic
import grpc

from .stage_init import sample
from pathlib import Path


# Serialize only in-memory completion/Stop bookkeeping, never a hardware call.
action_flags = Lock()


def pending_step(root, simulated):
    return Path(root) / ("demo" if simulated else "field") / "field_step_pending.json"


@dataclass(frozen=True)
class FieldStep:
    reference: tuple  # operator-checked ZEN X/Y and safe Z in micrometres
    clearance: float  # verified unobstructed radius around reference
    device_id: int
    created: float
    expected: tuple
    target: tuple

    def evidence(self):
        return dict(reference_um=self.reference,clearance_um=self.clearance,target_um=self.target)

    def within_clearance(self, travel):
        return travel+1 <= self.clearance

    def validate(self, d, key, p):
        if id(d)!=self.device_id or monotonic()-self.created > 30:
            raise ValueError('连接已变化或确认超过 30 秒')
        if not all(map(isfinite, (*self.reference,self.clearance,*self.target))):
            raise ValueError('坐标或安全半径无效')
        if key=='move_xy':
            if self.target != (p['x_um'],p['y_um']) or self.target==(0,0):
                raise ValueError('目标不符或为绝对零点')
            if sum(a!=b for a,b in zip(self.reference,self.target))!=1:
                raise ValueError('仅允许单轴试动')
            travel=dist(self.reference[:2],self.target)
        elif key=='move_z' and self.target==(p['z_um'],):
            travel=abs(p['z_um']-self.reference[2])
        else:
            raise ValueError('仅限单步 XY 或 Z')
        if not (2 < travel <= 500 and self.within_clearance(travel)):
            raise ValueError('试动须大于 2 µm、不超过 500 µm，且距安全边界至少 1 µm')


def idle_experiment(d):
    # GetStatus without an ID queries the active experiment; no active experiment
    # can be reported as an exception. Never accept an arbitrary RPC failure.
    try:
        reply=d.call_hardware_operation('experiment_status',{'experiment_id':''})
    except grpc.RpcError as exc:
        # ZEISS zen_api_utils.experiment.get_running_experiment_status: only
        # for GetStatus with no experiment ID, never for a write or named ID.
        if exc.code() == grpc.StatusCode.FAILED_PRECONDITION:
            return 'no_active_experiment'
        raise
    status=reply.get('status',reply)
    if any(status.get(k) is not False for k in ('is_experiment_running','is_acquisition_running')):
        raise ValueError('实验或采集未确认空闲')
    return 'idle'


def observe(d, stop, deadline):
    def budget():
        if stop.is_set():
            raise InterruptedError('已请求停止，须确认运动结束')
        remaining=deadline-monotonic()
        if remaining<=0:
            raise TimeoutError('状态复核超时')
        d._timeout=min(1,remaining/4)
    budget()
    row=sample(d)
    budget()
    row['z_um']=d.read_z()*1e6
    if not isfinite(row['z_um']):
        raise ValueError('Z 读数异常')
    budget()
    return row


def before_step(d, step, key, p, report, stop, deadline):
    stop=stop or Event()
    step.validate(d,key,p)
    report['field_step']=dict(reference_um=step.reference,clearance_um=step.clearance,
                              expected=step.expected,operator_confirmed=True)
    corridor = getattr(step, 'corridor', None)
    if corridor:
        from .compat_step import optics
        if optics(d) != corridor.optics:
            raise ValueError('物镜或倍率已变化')
    report['experiment_before']=idle_experiment(d)
    rows=report['before']=[]
    for i in range(2):
        if i:
            stop.wait(.15)
        row=observe(d,stop,deadline)
        rows.append(row)
        state=(row['stage'],row['motion'])
        if state not in ((5,0),(5,3),(3,0),(3,3)) or state != step.expected:
            raise ValueError('状态变化或未满足试动条件')
        if (dist(row['xy_um'],step.reference[:2])>1 or abs(row['z_um']-step.reference[2])>.5
                or dist(row['xy_um'],rows[0]['xy_um'])>1 or abs(row['z_um']-rows[0]['z_um'])>.5):
            raise ValueError('读数与现场确认值不符或起点未停稳')
        if corridor:
            corridor.check((*row['xy_um'],row['z_um']))
        actual = dist(row['xy_um'],step.target) if key=='move_xy' else abs(row['z_um']-step.target[0])
        if actual<=2 or actual>500:
            raise ValueError('实际行程须大于 2 且不超过 500 µm')
    step.validate(d,key,p)


def verify_field(d, step, key, report, stop, deadline):
    stop=stop or Event()
    samples=report['after']=[]
    stable=[]
    while True:
        row=observe(d,stop,deadline)
        samples.append(row)
        del samples[:-16]
        if row['stage']!=step.expected[0] or row['motion'] not in (0,3,4):
            raise ValueError('状态异常或坐标基准变化')
        if hasattr(step,'corridor') and row['motion'] not in (0,4):
            raise ValueError('兼容反馈模式变化，请重新核实')
        if row['motion']==0 and step.expected[1]!=0:
            raise ValueError('运动反馈意外丢失')
        xy=key=='move_xy'
        if not xy and row['motion']==4:
            raise ValueError('Z 单步期间 XY 正在运动')
        if hasattr(step, 'corridor'):
            step.corridor.check((*row['xy_um'],row['z_um']))
        offset=dist(row['xy_um'],step.reference[:2])
        dz=abs(row['z_um']-step.reference[2])
        if (xy and dz>.5) or (not xy and offset>1) or (not hasattr(step,'corridor') and max(offset,dz)>step.clearance):
            raise ValueError('非目标轴变化或超出核实区域')
        error=dist(row['xy_um'],step.target) if xy else abs(row['z_um']-step.target[0])
        row['error_um']=error
        if any(dist(row['xy_um'],s['xy_um'])>1 or abs(row['z_um']-s['z_um'])>.5 for s in stable):
            stable.clear()
        if row['motion']==4 or error>(1 if xy else .5):
            stable.clear()
        else:
            stable.append(row)
        if len(stable)==4:
            if hasattr(step, 'corridor'):
                from .compat_step import optics
                if optics(d) != step.corridor.optics:
                    raise ValueError('试动期间物镜或倍率变化')
            report['experiment_after']=idle_experiment(d)
            if stop.is_set() or monotonic()>=deadline:
                raise InterruptedError('结果待确认')
            return dict(verified=True,source='position_stability',samples=4,xy_displacement_um=offset,
                        error_um=error,stage=row['stage'],motion=row['motion'],automatic_authorized=False)
        stop.wait(.2 if len(stable)==3 else .1)


def stop_marker(root, simulated):
    return pending_step(root,simulated).with_name('xy_stop_pending.json')


def markers(root,simulated):
    from .stage_init import init_marker
    return [p for p in (pending_step(root,simulated),stop_marker(root,simulated),
                        init_marker(Path(root),simulated)) if p.exists()]


def recover_stationary(d,stop,deadline,allowed):
    """Evidence for manual recovery only. Never report an uncertain move as a success."""
    stop=stop or Event()
    d._timeout=1
    idle_experiment(d)
    rows=[]
    for i in range(4):
        if i:
            stop.wait(.2)
        row=observe(d,stop,deadline)
        if (row['stage'],row['motion']) not in allowed:
            raise ValueError('恢复核验时载台状态不符合条件')
        if any((s['motion'],s['stage'])!=(row['motion'],row['stage']) or
               dist(row['xy_um'],s['xy_um'])>1 or abs(row['z_um']-s['z_um'])>.5 for s in rows):
            raise ValueError('恢复核验时读数变化')
        rows.append(row)
    idle_experiment(d)
    if stop.is_set() or monotonic()>=deadline:
        raise InterruptedError('恢复核验已取消或超时')
    return rows
