"""GUI-independent command catalogue and durable single-operation test session."""

from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from threading import Lock
from time import monotonic
import json
import os
import traceback
from uuid import uuid4

from zen_records import pending_recovery, utc_now, write_json, software_version
from .rpc_diagnostics import diagnostic_from_error
from .field_step import FieldStep, pending_step, stop_marker, before_step, verify_field, markers, action_flags


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    numeric: bool = False
    optional: bool = False


@dataclass(frozen=True)
class Operation:
    key: str
    title: str
    group: str
    fields: tuple = ()
    writes: bool = False
    may_move: bool = False
    xy_required: bool = False
    is_stop: bool = False
    help: str = ''


EXP = Field('experiment_id','已加载实验 ID（本次连接）')
NAME = Field('experiment_name','实验名称')
OUT = Field('output_name','输出文件名（可留空，不含路径/后缀）',optional=True)
CAM = Field('camera_id','相机 ID')
OPERATIONS = {op.key:op for op in (
    Operation('connect','连接通信（不读位置）','连接',help='仅建立 TLS/通道，不加载实验、不读 XY/Z；认证是否接受须通过后续只读请求验证。'),
    Operation('disconnect','断开通信','连接',help='只关闭客户端通道，不等于设备停止。'),
    Operation('list_services','列出已注册 gRPC 服务','连接',help='只读 reflection 服务清单，用于核对本机 ZEN 注册的服务命名空间（v1/v1beta 等）。'),
    Operation('read_z','读取 Z','位置',help='Focus v2 GetPosition，返回单位 m。'),
    Operation('move_z','Z MoveTo','位置',(Field('z_um','目标绝对 Z (µm)',True),),True,True,help='反馈受限时请用「XY 监控与初始化 → 受控单步 XY / Z」。只发送一次 Z MoveTo，随后只读检查目标到位和稳定；不重发，不自动 AF 或拍照。无法确认完成时保留恢复锁。'),
    Operation('stop_z','请求 Z Stop','位置',writes=True,may_move=True,is_stop=True,help='只请求 Focus.Stop，不代表 AF 或采集已结束；不能当硬件急停。'),
    Operation('read_xy','读取 XY','位置',xy_required=True),
    Operation('diagnose_xy','XY 载台只读诊断','位置',xy_required=True,
              help='对照两套位置、轴、速度、加速度、初始化及运动状态，短时监听事件。无事件不代表已停止。不会移动、初始化或解锁。'),
    Operation('read_stage_state','读取 XY 初始化状态','位置',xy_required=True,help='仅查询 GetStageState，不校准、不初始化、不运动。'),
    Operation('compare_xy','XY 目标偏差（只读）','位置',(Field('reference_x_um','参考 X (µm)',True),Field('reference_y_um','参考 Y (µm)',True)),xy_required=True,
              help='按单步 1 µm 公差计算当前坐标与参考值的偏差。不运动，数值接近不代表已停止或基准可靠。'),
    Operation('read_xy_motion','读取 XY 运动状态','位置',xy_required=True),
    Operation('move_xy','XY MoveTo','位置',(Field('x_um','目标绝对 X (µm)',True),Field('y_um','目标绝对 Y (µm)',True)),True,True,True,help='只发送一次 XY MoveTo，随后只读检查空闲、目标到位和稳定；不重发。无 XY 模式禁止。'),
    Operation('read_optics','读取转盘/倍率位置','位置',help='仅 GetPosition，不提供转动物镜的按钮。null 表示未提供，位置读到也不代表已锁定。'),
    Operation('list_experiments','列出实验名称','实验'),
    Operation('load_experiment','加载实验 Load','实验',(NAME,),True,True,help='执行一次 Load，随后只读检查轴稳定和实验空闲；不自动 Clone/AF/MoveTo/采集。加载实验本身可能应用硬件设置或换物镜，须先在 ZEN 确认安全。'),
    Operation('clone_experiment','克隆实验 Clone','实验',(EXP,),True,help='只调用 Clone，成功后显示新的实验 ID；不自动加载其他实验或启动动作。'),
    Operation('export_experiment','读取实验 XML 摘要','实验',(EXP,),help='只验证 Export，显示长度和 SHA-256；原始 XML 不进入共享日志。'),
    Operation('get_af','读取 AF 参数','AF',(EXP,)),
    Operation('set_af_range','设置局部 AF 范围','AF',(EXP,Field('low_um','AF 下限 Z (µm)',True),Field('high_um','AF 上限 Z (µm)',True)),True,help='先 GetAutofocusParameters 再 Set，保留模式；不自动 Clone、AF 或 Save。修改当前加载实例。'),
    Operation('af','执行一次 AF','AF',(EXP,Field('af_timeout_s','AF 服务端超时 (s)',True)),True,True,help='只调用 FindAutoFocus，沿用当前实验 AF 设置，可能运动 Z；不自动设置范围或 Clone。'),
    Operation('is_zstack','检查 Z-stack 是否启用','Z-stack',(EXP,)),
    Operation('get_zstack','读取 Z-stack 参数','Z-stack',(EXP,)),
    Operation('set_zstack','设置 Z-stack 起止/步距','Z-stack',(EXP,Field('first_um','首层绝对 Z (µm)',True),Field('last_um','末层绝对 Z (µm)',True),Field('interval_um','层间距 (µm)',True)),True,help='只修改当前实例的 Z-stack 范围，不自动启用维度、不执行扫描、不 Save。'),
    Operation('snap','执行一次 SNAP（相机）','采集',(EXP,OUT),True,True,help='执行一次 RunSnap，随后只读检查完成；不 Clone/AF/MoveTo/接收像素流；原始文件由 ZEN 保存。不是共聚焦采集的替代。'),
    Operation('run_experiment','运行当前实验（共焦/Z-stack）','采集',(EXP,OUT),True,True,help='执行一次 RunExperiment，随后只读检查完成；按 ZEN 已配置的实验运行，包括可能的 Z-stack/多通道与硬件动作，不自动修改维度。'),
    Operation('stop_experiment','请求停止指定实验','采集',(EXP,),True,True,is_stop=True,help='只对填写的实验 ID 调用 Stop，不使用空 ID 停止未知实验；返回不证明所有物理动作已结束。'),
    Operation('experiment_status','读取实验执行状态','采集',(EXP,)),
    Operation('image_output_path','读取 ZEN 图像保存目录','采集',help='只查询路径，不浏览、不删除文件；单步采集不自动转换为 TIFF。'),
    Operation('list_cameras','列出相机','相机'),
    Operation('get_camera','读取相机/曝光范围','相机',(CAM,)),
    Operation('set_exposure','设置相机曝光','相机',(CAM,Field('exposure_value','曝光值（API 原始单位）',True)),True,
              help='先 GetCamera 读取范围，再 ConfigureCamera，保留当前 binning/ROI。公开接口未标注曝光单位，不按 ms 猜换算；不等同共焦激光/扫描驻留时间。'),
)}


def validate(operation, values):
    if not isinstance(values, dict) or set(values)-{f.name for f in operation.fields}:
        raise ValueError('参数字段不匹配；不接受额外或凭据参数')
    result={}
    for field in operation.fields:
        value=values.get(field.name, '')
        if field.numeric:
            try:value=float(value)
            except (ValueError,TypeError,OverflowError):raise ValueError(field.label+' 请填写数字') from None
            if not isfinite(value):raise ValueError(field.label+' 必须是有限数字')
        else:
            if not isinstance(value,str) or len(value)>512 or any(ord(c)<32 for c in value):
                raise ValueError(field.label+' 格式无效')
            value=value.strip()
            if not value and not field.optional:raise ValueError('请填写 '+field.label)
        result[field.name]=value
    for key in ('af_timeout_s','interval_um','exposure_value'):
        if key in result and result[key]<=0:raise ValueError(key+' 必须为正数')
    if operation.key=='set_af_range' and result['low_um']>=result['high_um']:
        raise ValueError('AF 下限必须小于上限')
    if operation.key=='set_zstack' and result['first_um']==result['last_um']:
        raise ValueError('Z-stack 首层与末层不能相同')
    if result.get('output_name'):
        name=result['output_name']
        reserved={'CON','PRN','AUX','NUL','CLOCK$'}|{f'COM{i}' for i in range(1,10)}|{f'LPT{i}' for i in range(1,10)}
        if (any(c in name for c in '/\\:*?"<>|') or name in ('.','..') or name.endswith(('.',' '))
                or name.split('.')[0].upper() in reserved):
            raise ValueError('输出名为 Windows 保留名或包含非法字符')
    return result


class HardwareLibrary:
    """A plain adapter, callable without Workbench/Tk/angle/mark acquisition."""
    def __init__(self, device):self.device=device

    @property
    def connected(self):
        return bool(getattr(self.device,'connected',False))

    def execute(self, operation, values, *, stop=None):
        if operation.key=='connect':
            self.device.connect_transport()
            return {'channel_ready':True,'authentication_verified':False,'note':'通道就绪；请用独立只读调用验证认证与服务，不代表设备业务就绪'}
        if operation.key=='disconnect':
            self.device.close();return {'channel_ready':False,'physical_stop_verified':False}
        if not self.connected:raise ValueError('请先连接通信；连接不自动调用任何位置或实验接口')
        if operation.xy_required and not getattr(self.device,'xy_enabled',True):
            raise ValueError('当前无 XY 模式，禁止此 XY 请求')
        if operation.key == 'compare_xy':
            from .positioning import xy_deviation
            return xy_deviation((values['reference_x_um'], values['reference_y_um']), self.device.read_xy())
        if operation.key == 'diagnose_xy':
            from .xy_diagnostics import diagnose
            return diagnose(self.device, stop)
        return self.device.call_hardware_operation(operation.key,values)


def safe(value):
    if value is None or isinstance(value,(bool,int)):return value
    if isinstance(value,float):return value if isfinite(value) else '<non-finite>'
    if isinstance(value,str):return value[:32768]
    if isinstance(value,(list,tuple)):return [safe(v) for v in value[:512]]
    if isinstance(value,dict):return {str(k):safe(v) for k,v in value.items()}
    return '<'+type(value).__name__+'>'


# Deliberately excluded from OPERATIONS (batch and recipe catalogues).
STAGE_INIT = Operation('initialize_stage','载台全轴初始化','位置',
    (Field('model','载台型号'),Field('attestation','现场确认')),True,True,True)


class HardwareTestSession:
    """Serialises commands and records BEGIN/RESULT even for failed validation."""
    def __init__(self, root):
        self.root=Path(root)
        self.session_id=uuid4().hex
        self.directory=self.root/'hardware_logs'/self.session_id
        self.directory.mkdir(parents=True)
        self.log_path=self.directory/'session.log'
        self.jsonl_path=self.directory/'session.jsonl'
        self._gate=Lock();self._log_gate=Lock()
        self.library=None;self.simulated=False;self.running_id=None;self.uncertain=False

    def bind(self, device, *, simulated):
        if not self._gate.acquire(blocking=False):raise RuntimeError('已有单步调用')
        try:self.library=HardwareLibrary(device);self.simulated=simulated;self.uncertain=bool(getattr(device,"_actions_unverified",False))
        finally:self._gate.release()

    def append(self, event):
        payload=json.dumps(safe(event),ensure_ascii=False,allow_nan=False)
        with self._log_gate:
            for path,content in ((self.jsonl_path,payload+'\n'),(self.log_path,json.dumps(safe(event),ensure_ascii=False,indent=2,allow_nan=False)+'\n\n')):
                with path.open('a',encoding='utf-8') as stream:
                    stream.write(content);stream.flush();os.fsync(stream.fileno())

    def note_stop_request(self):
        self.append({'event':'stop_requested','at':utc_now(),'operation_id':self.running_id,
                     'note':'仅请求停止等待/后续动作；同步 RPC 可能仍在执行，不代表设备停止'})

    def execute(self, key, parameters=None, *, confirmed=False, timeout_s=60, stop=None, relative=None):
        if not self._gate.acquire(blocking=False):raise RuntimeError('已有单步调用，禁止并发')
        identity=uuid4().hex;self.running_id=identity;started=monotonic()
        operation=STAGE_INIT if key == STAGE_INIT.key else OPERATIONS.get(key)
        allowed={} if operation is None else {f.name:(parameters or {}).get(f.name,'') for f in operation.fields} if isinstance(parameters,dict) else {}
        report={'schema_version':1,'software_version':software_version(),'session_id':self.session_id,
                'operation_id':identity,'operation':key if operation else 'unknown','title':operation.title if operation else '未知操作',
                'started_at':utc_now(),'simulated':self.simulated,'parameters':safe(allowed),'timeout_s':safe(timeout_s),
                'parameter_labels':{f.name:f.label for f in operation.fields} if operation else {},
                'writes':bool(operation and operation.writes),'may_move':bool(operation and operation.may_move),
                'recovery_required':False,'rpc_trace':[]}
        field = isinstance(relative,FieldStep)
        owned_marker = None
        dispatched = False
        if relative is not None:
            report['relative_xy'] = safe(relative.evidence())
        if report['writes']:
            report.update(command_stage='本地检查', dispatch='未发送本次指令')
        run=None;old_timeout=None;had_timeout=False;device=None
        try:
            self.append({**report,'event':'begin'})  # No hardware request before durable logging.
            if operation is None:raise ValueError('未知硬件操作')
            p=validate(operation,parameters or {})
            timeout=float(timeout_s)
            if not isfinite(timeout) or timeout<=0:raise ValueError('RPC 超时必须为有限正数（秒）')
            if self.library is None:raise ValueError('请先创建连接或载入离线模拟')
            device=self.library.device
            had_timeout=hasattr(device,'_timeout');old_timeout=getattr(device,'_timeout',None)
            if hasattr(device,'clear_rpc_trace'):device.clear_rpc_trace()
            if operation.writes and not operation.is_stop and confirmed is not True:
                raise ValueError('本次写入/动作尚未人工确认；未发送设备请求')
            if operation.writes and not operation.is_stop and pending_recovery(self.root,simulated=self.simulated):
                raise RuntimeError('存在待确认动作；可继续只读检查或请求 Stop，确认设备结束后再执行写入')
            if stop and stop.is_set():raise InterruptedError('请求已取消，未发送设备请求')
            from zen_device_policy import manual_recovery_enabled
            self.uncertain=self.uncertain or bool(getattr(device,"_actions_unverified",False))
            if operation.writes and not operation.is_stop and (pending_step(self.root,self.simulated).exists() or stop_marker(self.root,self.simulated).exists()):
                raise ValueError('上次试动或停止尚未核验，请先检查设备状态')
            from .stage_init import init_marker
            if (operation.writes and not operation.is_stop and operation is not STAGE_INIT
                    and init_marker(self.root,self.simulated).exists()):
                raise ValueError('初始化结果未核验，请检查设备状态')
            if field:
                if key not in ('move_xy','move_z') or self.uncertain or init_marker(self.root,self.simulated).exists():
                    raise ValueError('不支持此试动或存在未确认动作')
                report['command_stage']='受控单步前核验'
                device._timeout=min(2,timeout)
                before_step(device,relative,key,p,report,stop,min(started+timeout,started+6))
            elif operation is STAGE_INIT:
                from .stage_init import check_before, init_marker
                marker = init_marker(self.root,self.simulated)
                if marker.exists():
                    raise ValueError('上次初始化尚未核验，禁止重发。请在设备端核实后执行只读就绪校验')
                if self.uncertain or p['attestation'] != '已按规程确认停稳及全行程安全':
                    raise ValueError('存在未核验动作或未完成现场确认')
                report['command_stage']='初始化前只读核验'
                device._timeout=min(1,timeout)
                check_before(device,report,stop,min(started+timeout,started+5))
            elif (operation.may_move and not operation.is_stop and getattr(device, 'xy_enabled', True)
                    and hasattr(device, 'require_xy_ready')):
                report['command_stage']='写入前状态核验'
                device._timeout=min(3, timeout)
                device.require_xy_ready()
            if self.uncertain and operation.writes and not operation.is_stop and not manual_recovery_enabled(self.root):
                from .completion import verify_completion
                report['command_stage']='写入前状态核验'
                report['pre_write_state']=verify_completion(device,'readiness',{},min(2,timeout),stop)
                self.uncertain=False

            if relative is not None and not field:
                if key != 'move_xy':
                    raise ValueError('相对预览仅用于 XY 单步')
                report['command_stage'] = '复核相对运动起点'
                device._timeout = min(timeout, 2)
                relative.check(device, p)
            if stop and stop.is_set():
                raise InterruptedError('已取消，未发送本次指令')
            if operation.may_move and not operation.is_stop:
                timeout_left = timeout - (monotonic() - started)
                if timeout_left <= 0:
                    raise TimeoutError('写入前核验超时，未发送本次指令')
                device._timeout = timeout_left
            else:
                device._timeout = timeout
            if operation.may_move:
                run=self.root/('demo' if self.simulated else 'field')/identity
                run.mkdir(parents=True)
                write_json(run/'status.json',{'kind':'hardware_test','state':'running','recovery_required':True,
                                              'result_valid':False,'started_at':report['started_at'],'failure_stage':operation.title})
                report['recovery_required']=True
            if operation is STAGE_INIT:
                from .stage_init import initialize
                write_json(marker, {'operation_id': identity, 'started_at':report['started_at']})
                initialize(device,report,stop,started+timeout)
                marker.unlink()
                return report
            if field:
                relative.validate(device,key,p)
                device._timeout=started+timeout-monotonic()
                if device._timeout<=0:
                    raise TimeoutError('试动超时，未发送')
            if stop and stop.is_set():
                raise InterruptedError("已取消，未发送本次指令")
            if field:
                path = pending_step(self.root,self.simulated)
                write_json(path,{'operation_id':identity,'key':key})
                owned_marker=path
                # A slow journal flush must not leave stale compatibility evidence.
                if hasattr(relative, 'corridor'):
                    proof = {}
                    device._timeout = min(1, max(.001, started+timeout-monotonic()))
                    before_step(device,relative,key,p,proof,stop,min(started+timeout,started+6))
                    report['dispatch_samples'] = proof['before']
                # fsync may take time. Recheck immediately before dispatch.
                relative.validate(device,key,p)
                device._timeout=started+timeout-monotonic()
                if device._timeout<=0 or (stop and stop.is_set()):
                    raise InterruptedError('已取消或超时，未发送本次指令')
            if operation.writes:
                dispatched=True
                report.update(command_stage='调用设备接口', dispatch='已进入调用，设备是否执行待核验')
            if field and key=='move_xy' and not self.simulated:
                changed=device.trial_move_xy(p['x_um']*1e-6,p['y_um']*1e-6)
                report['result']={'position_changed':changed}
            elif key == 'diagnose_xy' and self.simulated:
                if not getattr(device, 'xy_enabled', True):
                    raise ValueError('无 XY 模式不查询载台')
                report['result']={'simulation_only':True,'motion_authorized':False,
                                  'state':device.motion_state().value,'xy_m':list(device.read_xy())}
            elif key == 'diagnose_xy':
                report['result']=safe(self.library.execute(operation,p,stop=stop))
            else:
                report['result']=safe(self.library.execute(operation,p))
            if operation.writes:
                report.update(command_stage='接口已返回', dispatch='调用已返回，请核对完成状态')
            if field:
                report['command_stage']='试动返回，正在确认到位'
                report['completion']=verify_field(device,relative,key,report,stop,started+timeout)
                if stop and stop.is_set():
                    raise InterruptedError('已请求停止')
                pending_step(self.root,self.simulated).unlink()
                report.update(status='success',recovery_required=False,command_stage='试动读回通过',
                              note='仅本次位置读回验证，不放行自动路径',dispatch='已核验本次试动')
                return report
            report['status']='success'
            report['note']='RPC/逻辑操作已返回，不等于物理动作完成；不会自动执行下一步'
            if operation.may_move and (not operation.is_stop or not manual_recovery_enabled(self.root)):
                from .completion import verify_completion
                evidence = {}
                try:
                    report['completion']=verify_completion(device,'readiness' if operation.is_stop else key,p,max(.01,timeout-(monotonic()-started)),stop,evidence=evidence)
                except Exception as error:
                    report['command_stage']='完成状态未核验'
                    report['completion']={**evidence,'verified':False,'error':diagnostic_from_error(error) or {'code':type(error).__name__,'message':str(error)}}
                    report['note']='调用已返回，但完成状态未核验；可执行设备状态检查'
                else:
                    report.update(command_stage='完成核验通过', dispatch='已返回并核验')
                    report['recovery_required']=False
                    report['note']='调用成功，已通过只读完成检查；不自动执行下一步'

        except Exception as error:
            report['status']='failed'
            if field and not dispatched:
                report['recovery_required']=False
                if owned_marker:
                    try:
                        owned_marker.unlink(missing_ok=True)
                    except OSError:
                        report['recovery_required']=True
                        report['log_error']='未发指令，清理试动标记失败'
            diagnostic=diagnostic_from_error(error)
            report['error']=diagnostic or {'code':type(error).__name__,
                'message':str(error) or '调用或日志失败，请检查接口与日志目录'}
            report['client_stack']=[f'{Path(f.filename).name}:{f.lineno}:{f.name}' for f in traceback.extract_tb(error.__traceback__)]
        finally:
            if device is not None:
                if had_timeout:device._timeout=old_timeout
                elif hasattr(device,'_timeout'):del device._timeout
                if hasattr(device,'rpc_trace'):report['rpc_trace']=device.rpc_trace()
            report['finished_at']=utc_now();report['duration_ms']=round((monotonic()-started)*1000,3)
            report['stop_requested']=bool(stop and stop.is_set())
            try:
                if run is not None:
                    write_json(run/'hardware_operation.json',report)
                    write_json(run/'status.json',{'kind':'hardware_test','state':'complete' if report['status']=='success' else 'failed',
                        'recovery_required':report['recovery_required'],'result_valid':False,'started_at':report['started_at'],
                        'failure_stage':report['title'] if report['recovery_required'] else '', 'operation_id':identity})
                self.append({**report,'event':'result'})
            except (OSError,ValueError):
                report['log_error']='日志写入失败；若设备调用已发生，请现场确认状态并保留界面结果'
                report['status']='failed'
                if run is not None:report['recovery_required']=True
            pending=bool(markers(self.root,self.simulated))
            with action_flags:
                cancelled=bool(stop and stop.is_set())
                if report.get('recovery_required') or pending:
                    self.uncertain=True
                elif report.get('completion',{}).get('verified') and not cancelled:
                    self.uncertain=False
                if device is not None:
                    if cancelled or getattr(device,'_stop_xy_pending',False):
                        self.uncertain=self.uncertain or bool(getattr(device,'_actions_unverified',False))
                    device._actions_unverified=self.uncertain
            self.running_id=None;self._gate.release()
        return report
