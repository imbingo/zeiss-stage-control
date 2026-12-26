"""Manual, single-shot StageService initialization. Never used for MoveTo."""
from math import dist
from time import monotonic, sleep

from zen_records import utc_now
from .relative_xy import read_point
from .simulator import SimulatedDevice
from . import Motion


def init_marker(root, simulated):
    return root / ('demo' if simulated else 'field') / 'stage_init_pending.json'


def sample(d):
    if not getattr(d, 'xy_enabled', True):
        raise ValueError('无 XY 模式不能监控或初始化')
    xy = read_point(d)
    if isinstance(d, SimulatedDevice):
        stage = getattr(d, 'demo_stage', 5)
        motion = {Motion.IDLE: 3 if stage == 3 else 0, Motion.MOVING: 4,
                  Motion.ERROR: 2}.get(d.motion_state(), 1)
    else:
        stage = d.read_stage_state()['raw_state']
        d.read_motion_feedback()
        motion = d.last_xy_motion['raw_state']
    return dict(at=utc_now(), xy_um=xy, stage=stage, motion=motion)


def monitor(d):
    old = getattr(d, '_timeout', None)
    try:
        d._timeout = 1
        row=sample(d)
        row['z_um']=d.read_z()*1e6
        from math import isfinite
        if not isfinite(row['z_um']):
            raise ValueError('Z 读数无效')
        return row
    finally:
        d._timeout = old


def check_before(d, report, stop, deadline):
    from zen_api.hardware.v1 import stage_service_pb2 as pb
    if not getattr(d,'xy_enabled',True):
        raise ValueError('无 XY 模式禁止初始化')
    if isinstance(d, SimulatedDevice):
        axes = [1,2]
    else:
        reply = d._rpc('zen_api.hardware.v1.StageService.GetAvailableStageAxis',
                       d._stage.GetAvailableStageAxis, pb.StageServiceGetAvailableStageAxisRequest(),
                       timeout=d._timeout)
        axes = sorted(reply.available_axis)
    report['axes'] = axes
    if axes != [1,2]:
        raise ValueError('初始化会作用于所有轴，仅允许明确只有 X、Y 两轴的载台')
    eid = getattr(d, '_experiment_id', None)
    if eid:
        status = d.call_hardware_operation('experiment_status', {'experiment_id':eid})['status']
        if any(status.get(k) is not False for k in ('is_experiment_running','is_acquisition_running')):
            raise ValueError('实验或采集未明确空闲')
    from math import isfinite
    values = report['before'] = []
    for i in range(3):
        if i:
            sleep(.15)
        if stop and stop.is_set():
            raise InterruptedError('已取消初始化')
        if monotonic() >= deadline:
            raise TimeoutError('初始化核验超时')
        row = sample(d)
        row['z_um'] = d.read_z()*1e6
        values.append(row)
        if not isfinite(row['z_um']) or abs(row['z_um']-values[0]['z_um']) > .5:
            raise ValueError('Z 未稳定，不能初始化')
        if row['stage'] != 5 or row['motion'] not in (0, 3):
            raise ValueError('仅限需要初始化的载台，当前状态不允许操作')
        if row['motion'] != values[0]['motion'] or dist(values[0]['xy_um'],row['xy_um']) > 1:
            raise ValueError('读数变化，请核实设备停稳')
    if monotonic() >= deadline:
        raise TimeoutError('初始化核验超时')


def initialize(d, report, stop, deadline):
    from zen_api.hardware.v1 import stage_service_pb2 as pb
    from .completion import verify_completion
    remaining = deadline - monotonic()
    if remaining <= 0 or (stop and stop.is_set()):
        raise InterruptedError('已取消或超时，未发送初始化')
    report.update(command_stage='初始化已进入调用', dispatch='请在设备端确认，不可重复操作')
    if isinstance(d, SimulatedDevice):
        d.demo_stage = 3
        success = True
    else:
        success = d._rpc('zen_api.hardware.v1.StageService.InitializeStage',
                         d._stage.InitializeStage, pb.StageServiceInitializeStageRequest(),
                         timeout=remaining).task_success
    report['result'] = {'task_success':success}
    report['command_stage'] = '初始化后只读核验'
    before = report['before'][-1]
    while True:
        if stop and stop.is_set():
            raise InterruptedError('已停止等待，初始化可能仍在执行')
        d._timeout = min(2, (deadline-monotonic())/3)
        if d._timeout <= 0:
            raise TimeoutError('未确认初始化结束')
        after = report['after'] = sample(d)
        report['comparison'] = '载台 {} → {}，运动 {} → {}'.format(
            before['stage'],after['stage'],before['motion'],after['motion'])
        if success is not True:
            raise ValueError('InitializeStage 未返回成功')
        if after['stage'] == 4 or (after['stage']==3 and after['motion']==4):
            sleep(.2)
            continue
        if (after['stage'],after['motion']) != (3,3):
            raise ValueError('未确认载台正常且空闲，请在设备端核实')
        break
    completion = verify_completion(d,'readiness',{},deadline-monotonic(),stop)
    report.update(completion=completion, status='success', recovery_required=False,
                  command_stage='已核验正常、空闲及稳定',dispatch='初始化返回成功，已核验',
                  note='坐标基准可能变化，请重新示教，禁止沿用旧路径直接运行')
