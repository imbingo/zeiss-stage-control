"""Background task ownership and result publication for the workbench."""

from dataclasses import dataclass
from math import isfinite
from queue import SimpleQueue
from threading import Event, Lock, Thread

from zen_acquisition import AcquisitionFailed, acquire
from zen_hardware import AutofocusTimeout, DeviceDisconnected, Motion
from zen_hardware.gateway import connection_hint
from zen_hardware.field_step import markers, stop_marker, recover_stationary, action_flags
from zen_records import utc_now, write_json
from time import monotonic
from zen_hardware.interlock import enforces_safe_z
from zen_records import RunRecords, canonical_sha256, pending_recovery, utc_now


@dataclass(frozen=True)
class Recipe:
    name: str
    experiment: str
    targets: tuple
    tolerance_m: float
    af_timeout: float
    arrival_timeout: float
    sign_convention: str


class Workflow:
    def __init__(self, device, root, *, simulated, validate, fit):
        self.device = device
        self.compat_reference = None
        self.root = root
        self.simulated = simulated
        self.validate = validate
        self.fit = fit
        self.events = SimpleQueue()
        self._gate = Lock()
        self._stopping_xy = Lock()
        self.xy_trial = None
        self._stop = Event()
        self.result = None
        self.result_path = None
        self.state = "未连接"
        self.mark_run_path = None
        self.mark_output_path = None
        self.mark_diagnostic_report = None

    @property
    def xy_enabled(self):
        return getattr(self.device, "xy_enabled", True)

    @property
    def busy(self):
        return self._gate.locked() or self._stopping_xy.locked()

    def _launch(self, action, *, kind="action"):
        if kind=='action' and markers(self.root,self.simulated):
            raise RuntimeError('存在待核验的载台动作，请检查设备状态')
        if self._stopping_xy.locked() or not self._gate.acquire(blocking=False):
            raise RuntimeError("已有设备任务")
        self.task_kind=kind
        if kind!='read_only':
            self.compat_reference = None
            self.action_generation=getattr(self,'action_generation',0)+1
        self._stop.clear()

        def worker():
            try:
                action()
            finally:
                self._gate.release()

        try:
            Thread(target=worker, daemon=False).start()
        except BaseException:
            self._gate.release()
            raise

    def motion_device(self, *, safe_z_m, z_min_m, z_max_m, z_tolerance_m,
                      xy_tolerance_m, arrival_timeout_s, settle_s, tilt_z_m=None):
        """The only supported way for a new executor to get a writable device.

        A raw adapter has no safe-Z transfer and no command/readback pairing.
        Callers that bypass this factory must be treated as unsafe in review.
        """
        from zen_hardware.interlock import MotionInterlock
        return MotionInterlock(self.device, safe_z_m=safe_z_m, z_min_m=z_min_m,
                               z_max_m=z_max_m, z_tolerance_m=z_tolerance_m,
                               xy_tolerance_m=xy_tolerance_m,
                               arrival_timeout_s=arrival_timeout_s,
                               settle_s=settle_s, stop=self._stop,
                               tilt_z_m=tilt_z_m)

    @staticmethod
    def freeze_preflight(checked, plan, start):
        """Turn the in-memory read-only check into a durable record."""
        token = str((checked or {}).get('token', ''))
        xy = (checked or {}).get('xy') or ()
        optics = (checked or {}).get('optics') or ()
        return {
            'kind': 'preflight_record', 'model_version': '1.1',
            'recorded_at': utc_now(), 'result': 'passed',
            'checks': [
                {'key': 'xy_idle', 'result': 'passed'},
                {'key': 'position_readback_finite', 'result': 'passed'},
                {'key': 'z_within_task_range', 'result': 'passed'},
                {'key': 'sample_reference', 'result': 'operator_attestation_required'},
                {'key': 'capability_services', 'result': 'passed'},
                {'key': 'config_fingerprint', 'result': 'passed',
                 'value_sha256': canonical_sha256({'token': token})},
            ],
            'readbacks': {
                'xy_m': list(xy), 'z_m':(checked or {}).get('z_m'), 'optics': list(optics),
                'confirmed_start_xy_m': list(start),
                'z_min_m': plan.z_min_m, 'z_max_m': plan.z_max_m,
                'safe_z_m': plan.safe_z_m,
            },
            'limitations': [
                '只读检查未测试 AF / 曝光 / 实验加载行为',
                '未锁定物镜转盘；服务注册不证明每个方法已通过实机验证',
            ],
        }

    def _state(self, state, index=0, detail=""):
        if state != "通信就绪（硬件单步）":
            self.compat_reference = None
        self.state = state
        self.events.put(("state", state, index, detail))

    def _save_capabilities(self):
        try:
            capabilities = getattr(self.device, "capabilities", None)
            if capabilities is not None:
                capabilities.save(self.root / "capability_report.json")
        except OSError:
            pass

    def connect(self):
        def action():
            self.result = None
            self.result_path = None
            self._state("连接检查")
            capabilities_path = self.root / "capability_report.json"
            try:
                from zen_hardware.capability import CapabilityMatrix
                if hasattr(self.device, "capabilities"):
                    self.device.capabilities = CapabilityMatrix.load(capabilities_path)
            except Exception:
                pass
            try:
                self.device.connect()
                if self.xy_enabled:
                    xy = self.device.read_xy()
                    if not all(map(isfinite, xy)):
                        raise ValueError("无效 XY")
                    self.events.put(("xy", xy))
                    motion = self.device.motion_state()
                else:
                    z = self.device.read_z()
                    if not isfinite(z):
                        raise ValueError("无效 Z")
                    self.events.put(("z_only", z))
                    motion = None
                recovery = pending_recovery(self.root, simulated=self.simulated)
            except Exception as exc:
                detail = "模拟连接检查失败" if self.simulated else (connection_hint(exc) if self.xy_enabled else self._mark_hint(exc))
                self._state("未连接", detail=detail)
            else:
                self.xy_trial = None
                if recovery or markers(self.root,self.simulated):
                    self._state("设备状态待确认")
                elif self.xy_enabled and self.limited_xy() and not (
                    getattr(self.device, "position_stability_compat", False) and motion is Motion.IDLE
                ):
                    self._state("通信就绪（硬件单步）", detail='XY 反馈受限，只读或受控单步，禁止自动运行')
                elif self.xy_enabled and motion is not Motion.IDLE:
                    self._state("设备状态待确认", detail=getattr(self.device, "xy_block_reason", "") or "XY 未空闲，请在设备端检查后重新连接")
                else:
                    capabilities = getattr(self.device, "capabilities", None)
                    unimplemented = capabilities.unimplemented() if capabilities is not None else []
                    parts = []
                    if getattr(self.device, "xy_feedback_mode", "standard") == "position_stability_3_0":
                        parts.append("3/0 位置稳态兼容模式（MotionState=UNSPECIFIED，已启用连续坐标稳态到位核验）")
                    if unimplemented:
                        parts.append(f"能力矩阵：{len(unimplemented)} 个方法在此系统未实现，详见 capability_report.json")
                    self._state("就绪", detail="；".join(parts))
            self._save_capabilities()

        self._launch(action,kind='connect')

    def limited_xy(self):
        return (getattr(self.device,'stage_feedback',{}).get('raw_state'),
                getattr(self.device,'last_xy_motion',{}).get('raw_state')) in ((5,0),(5,3),(3,0))

    def clear_recovery_flags(self):
        with action_flags:
            if not self._stop.is_set() and not self._stopping_xy.locked():
                self.device._actions_unverified=False
                self.device._stop_xy_pending=False

    def verify_ready(self, *, external_check=False):
        """Authenticate/read actual readiness without reconnecting or loading."""
        def action():
            self._state('就绪校验')
            try:
                if pending_recovery(self.root,simulated=self.simulated):
                    self._state('设备状态待确认',detail='存在待恢复记录');return
                z=self.device.read_z()
                if not isfinite(z):raise ValueError('Z 读回无效')
                self.events.put(('z_only',z))
                if getattr(self.device,'_experiment_id',None):
                    try:
                        reply=self.device.call_hardware_operation('experiment_status',{'experiment_id':self.device._experiment_id})
                    except Exception as err:
                        code=getattr(err,'status',None)
                        if code is None and callable(getattr(err,'code',None)):
                            try:code=err.code()
                            except Exception:code=None
                        if getattr(code,'name','') in ('INVALID_ARGUMENT','NOT_FOUND'):
                            self.device._experiment_id=None
                            reply=None
                        else:
                            raise
                    if reply is not None:
                        status=reply.get('status',reply)
                        if status.get('is_experiment_running') is not False or status.get('is_acquisition_running') is not False:raise ValueError('实验/采集未明确空闲')
                if self.xy_enabled:
                    if self.device.motion_state() is not Motion.IDLE:
                        pending=markers(self.root,self.simulated)
                        if self.limited_xy() and pending and external_check:
                            allowed={(3,0),(5,0),(5,3)}
                            old=self.device._timeout
                            try:
                                rows=recover_stationary(self.device,self._stop,monotonic()+6,allowed)
                            finally:
                                self.device._timeout=old
                            message='人工确认与稳定读回通过，动作结果仍未知，未放行自动运行'
                            if rows[-1]['stage']==5:
                                message='载台仍为 5，坐标基准待核实，未放行自动运行'
                                if any(m.name=='stage_init_pending.json' for m in pending):
                                    message='初始化未达到 NORMAL(3)，'+message
                            for m in pending:
                                write_json(m.with_suffix('.'+str(monotonic())+'.review.json'),
                                           dict(at=utc_now(),external_check=True,samples=rows,note=message,source=m.read_text(encoding='utf8')))
                                m.unlink()
                            self.clear_recovery_flags()
                            self.events.put(('field_recovered',))
                            self._state('通信就绪（硬件单步）',detail=message)
                            return
                        raise ValueError(getattr(self.device,'xy_block_reason','') or 'XY 未空闲')
                    xy=self.device.read_xy()
                    if not all(map(isfinite,xy)):raise ValueError('XY 读回无效')
                    self.events.put(('xy',xy))
                    pending=markers(self.root,self.simulated)
                    if pending:
                        from zen_hardware.completion import verify_completion
                        verify_completion(self.device,'readiness',{},5,self._stop)
                        for marker in pending:
                            marker.unlink()
                        self.events.put(('field_recovered',))
            except Exception as error:
                self._state('通信就绪（硬件单步）',detail='就绪校验失败：'+self._mark_hint(error))
            else:
                self.clear_recovery_flags()
                self._state('就绪',detail='只读位置与空闲检查通过，未重新加载实验')
        self._launch(action,kind="read_only")

    def start(self, recipe, *, path_confirmed, single_point=False, confirmed_start=None):
        if not self.xy_enabled:
            raise RuntimeError("无 XY 模式仅支持单点采图，不支持角度扫描或角度单点 AF")
        if not path_confirmed:
            raise ValueError("请确认运动顺序及物镜间隙")
        if not self.simulated and not single_point and confirmed_start is None:
            raise ValueError("现场批量须确认路径起点")
        if single_point:
            if not recipe.name.strip() or not recipe.experiment.strip():
                raise ValueError("配方与实验名称不能为空")
            if not all(isfinite(value) and value > 0 for value in (
                recipe.tolerance_m, recipe.af_timeout, recipe.arrival_timeout,
            )):
                raise ValueError("容差和超时必须为有限正数")
        else:
            self.validate(recipe)

        def action():
            self.result = None
            self.result_path = None
            records = None
            rows = []
            try:
                targets = recipe.targets
                if single_point:
                    targets = (self.device.read_xy(),)
                records = RunRecords(
                    self.root, name=recipe.name, experiment=recipe.experiment,
                    targets=targets, tolerance_m=recipe.tolerance_m,
                    af_timeout=recipe.af_timeout, arrival_timeout=recipe.arrival_timeout,
                    sign_convention=recipe.sign_convention, simulated=self.simulated,
                    confirmed_start=confirmed_start,
                )
                if not single_point and not enforces_safe_z(self.device):
                    records.log('安全提示：本次 XY 移动未经软件安全 Z 互锁，依赖现场人工路径确认')

                def persist(row):
                    records.append(row)
                    rows.append(row)
                    self.events.put(("row", row))

                def progress(stage, index):
                    records.log(stage, index)
                    if not self._stop.is_set():
                        self._state(stage, index)

                acquire(
                    self.device, targets, recipe.experiment, recipe.tolerance_m,
                    recipe.af_timeout, recipe.arrival_timeout, self._stop, persist, progress,
                    move=not single_point,
                    confirmed_start=confirmed_start,
                )
                result = None if single_point else self.fit(tuple(rows))
                records.finish("complete", recovery_required=False, result=result)
                self.result = result
                if single_point:
                    self.events.put(("verified_xy", rows[0].after_af))
                    self._state("就绪", 1, "单点 AF 验证完成")
                else:
                    self.result_path = records.path
                    self.events.put(("result", result, records.path))
                    self._state("完成")
            except AcquisitionFailed as exc:
                if isinstance(exc.__cause__, AutofocusTimeout):
                    reason = "AF 超时"
                elif isinstance(exc.__cause__, DeviceDisconnected):
                    reason = "Gateway 连接中断"
                elif exc.stopped:
                    reason = "已停止后续采集"
                else:
                    reason = "采集失败"
                try:
                    records.log(reason, exc.index)
                    records.finish("stopped" if exc.stopped else "failed",
                                   recovery_required=exc.recovery_required,
                                   index=exc.index, stage=exc.stage)
                except OSError:
                    self._state("设备状态待确认", exc.index, "写入运行状态失败")
                else:
                    state = "设备状态待确认" if exc.recovery_required else "已中止"
                    self._state(state, exc.index, f"{exc.stage} · {reason} · 本轮无有效角度")
            except Exception:
                self._state("设备状态待确认", detail="运行记录或计算失败")

        if self.state not in {"就绪", "完成", "已中止"}:
            raise RuntimeError("当前状态禁止启动")
        self._launch(action)

    def request_xy_stop(self,session):
        # Runs independently even when MoveTo holds both ordinary task locks.
        d=self.device
        if not self.xy_enabled or not getattr(d,'connected',False):
            raise RuntimeError('没有已连接的 XY 载台')
        if not self._stopping_xy.acquire(blocking=False):
            raise RuntimeError('XY Stop 正在请求中')
        with action_flags:
            self._stop.set()
            d._stop_xy_pending=True
            d._actions_unverified=True
        self.xy_trial=None
        self.action_generation=getattr(self,'action_generation',0)+1
        self._state('设备状态待确认',detail='已请求 XY Stop，未确认停稳')
        def send():
            started=monotonic()
            row=dict(event='stop_xy',at=utc_now(),simulated=self.simulated,
                     method='zen_api.hardware.v1.SimpleStageService.Stop',recovery_required=True)
            try:
                if not self.simulated:
                    d.stop_xy_direct()
                row['status']='returned'
            except Exception as exc:
                from zen_hardware.rpc_diagnostics import diagnostic_from_error
                row.update(status='failed',error=diagnostic_from_error(exc) or {'code':type(exc).__name__})
            finally:
                try:
                    row['duration_ms']=round((monotonic()-started)*1000,2)
                    marker=stop_marker(self.root,self.simulated)
                    marker.parent.mkdir(parents=True,exist_ok=True)
                    write_json(marker,row)
                    session.append(row)
                except (OSError,ValueError):
                    row['log_error']='停止记录写入失败'
                finally:
                    d._actions_unverified=True
                    self._state('设备状态待确认',detail='XY Stop '+row['status']+'，请在设备端确认停稳')
                    self.events.put(('xy_stop_result',row))
                    self._stopping_xy.release()
        Thread(target=send,daemon=False).start()

    def stop(self):
        self.compat_reference = None
        if self.busy:
            self._stop.set()
            self.events.put(("stop", "已请求停止后续采集"))

    def teach_xy(self):
        if not self.xy_enabled:
            raise RuntimeError("无 XY 模式不能示教 XY")
        if self.state not in {"就绪", "完成", "已中止"}:
            raise RuntimeError("当前状态禁止示教")

        def action():
            try:
                if pending_recovery(self.root, simulated=self.simulated):
                    raise RuntimeError("设备状态待确认")
                if self.device.motion_state() is not Motion.IDLE:
                    raise RuntimeError("XY 未空闲")
                xy = self.device.read_xy()
                if not all(map(isfinite, xy)):
                    raise ValueError("无效 XY")
            except Exception:
                self._state("设备状态待确认", detail="示教读取失败，请检查设备后重新连接")
            else:
                self.events.put(("taught", xy))

        self._launch(action)

    def invalidate(self):
        if self.busy:
            raise RuntimeError("运行期间锁定配方与点位")
        self.result = None
        self.result_path = None

    def read_mark_z(self, layer):
        if layer not in ('upper','lower'):raise ValueError('未知的 mark 层')
        def action():
            try:
                z=self.device.read_z()
                if not isfinite(z):raise ValueError('无效 Z 读回')
                self.events.put(('mark_z',layer,z,None))
            except Exception as error:self.events.put(('mark_error',self._mark_hint(error)))
        self._launch(action,kind="read_only")

    @staticmethod
    def _mark_hint(error):
        from zen_hardware.rpc_diagnostics import diagnostic_from_error
        diagnostic = diagnostic_from_error(error)
        if diagnostic:
            message = diagnostic["message"]
            if "ExperimentSwAutofocusService" in diagnostic.get("method", ""):
                message += "；软件 AF 参数接口在此 ZEN 版本不可用，可关闭采图配置中的自动对焦改用无 AF 手动示教"
            return message
        from zen_hardware.mark_gateway import MarkCapabilityError
        if isinstance(error, (MarkCapabilityError, ValueError, TimeoutError, InterruptedError)):
            return str(error)
        if isinstance(error, ImportError):
            return "缺少采图依赖或存根，请使用完整新版安装包"
        if isinstance(error, OSError) and not isinstance(error, DeviceDisconnected):
            return "图像或运行记录读写失败，请检查目录权限和剩余空间"
        try:
            import grpc
            if isinstance(error, grpc.RpcError) and error.code() == grpc.StatusCode.UNIMPLEMENTED:
                return "现场未提供所需的 Z／实验采集／图像流接口；不会自动改用相机拍照，请核对 ZEN 版本及实验"
        except ImportError:
            pass
        return "采图接口调用失败，请检查设备和 ZEN 实验；详细位置见运行阶段"

    def start_mark_capture(self, recipe, output, *, layers=("upper", "lower"), confirmed=False, experiment_loading_confirmed=False):
        from pathlib import Path
        from zen_marks import MarkRecords, capture_marks, CaptureStopped
        if not confirmed:
            raise ValueError("请先确认两层 Z 路径、搜索范围、物镜间隙和拍摄参数")
        if not experiment_loading_confirmed:
            raise ValueError("未确认 ZEN 实验加载/运行不会换物镜或恢复位置，禁止加载和拍摄；读到 Z 不代表转盘已锁定")
        recipe.validate(layers)
        if (recipe.xy_mode == "motorized") != self.xy_enabled:
            raise ValueError("采图配置的 XY 模式与当前连接不同，请重新选择模式并连接")
        if self.state not in {"就绪", "完成", "已中止"}:
            raise RuntimeError("请先连接并确认设备就绪")
        if pending_recovery(self.root, simulated=self.simulated):
            raise RuntimeError("存在未确认的设备状态，请先完成恢复确认")
        if Path(output).expanduser().resolve().is_relative_to(self.root.resolve()):
            raise ValueError("图像输出请选择运行记录目录之外的位置")
        previous = self.state
        self.mark_run_path = None
        self.mark_output_path = None
        def action():
            records, starting = None, False
            if hasattr(self.device, "clear_rpc_trace"):
                self.device.clear_rpc_trace()
            try:
                # Capability checks are read-only. Missing optional services do
                # not disable the existing angle-scanning capability.
                self.device.read_z()
                self.device.read_optics()
                records = MarkRecords(self.root, output, recipe, layers, self.simulated)
                starting = True
                self.mark_run_path, self.mark_output_path = records.path, records.output
                self.result = None
                self.result_path = None
                capture_marks(self.device, recipe, layers, self._stop, records,
                              lambda detail: self._state("对位采图", detail=detail))
                records.document["rpc_trace"] = self.device.rpc_trace() if hasattr(self.device, "rpc_trace") else []
                records.document["operator_experiment_loading_confirmed"] = experiment_loading_confirmed
                records.finish("complete", recovery=False)
                final = "下 mark" if layers[-1] == "lower" else "上 mark"
                self._state("就绪", detail=f"采图完成，停留在{final}焦面；图片目录：{records.output}")
            except Exception as error:
                stopped = isinstance(error, (CaptureStopped, InterruptedError)) or self._stop.is_set()
                detail = "已停止后续拍摄" if stopped else self._mark_hint(error)
                if records is not None:
                    from zen_hardware.rpc_diagnostics import diagnostic_from_error
                    records.document["error"] = diagnostic_from_error(error)
                    records.document["rpc_trace"] = self.device.rpc_trace() if hasattr(self.device, "rpc_trace") else []
                    records.document["operator_experiment_loading_confirmed"] = experiment_loading_confirmed
                    try:
                        records.finish("stopped" if stopped else "failed", recovery=True,
                                       stage=records.document["status"]["failure_stage"] + " · " + detail)
                    except OSError:
                        detail = "图像或状态写入失败，请检查运行记录与输出目录"
                # A run record may exist even when starting is False: MarkRecords
                # writes its fail-closed status before creating the output dir.
                recovery_open = starting or bool(pending_recovery(self.root, simulated=self.simulated))
                if recovery_open:
                    self._state("设备状态待确认", detail=detail + "；请确认 XY、Z、AF 与拍摄均已结束")
                else:
                    self._state(previous, detail=detail)
                from zen_hardware.rpc_diagnostics import diagnostic_from_error
                from zen_records import utc_now
                self.mark_diagnostic_report = {
                    "kind": "capture_failure", "checked_at": utc_now(), "simulated": self.simulated,
                    "error": diagnostic_from_error(error) or {"message": detail},
                    "rpc_trace": self.device.rpc_trace() if hasattr(self.device, "rpc_trace") else [],
                    "recovery_required": recovery_open, "device_actions_possible": recovery_open,
                }
                self.events.put(("mark_diagnostic", self.mark_diagnostic_report))
                self.events.put(("mark_error", detail))
            self._save_capabilities()
        self._launch(action)

    def inspect_mark_experiments(self, names, *, reported_zen_version=""):
        if self.state == "未连接":
            raise RuntimeError("请先连接 Gateway；此检查不会加载实验或动作")
        def action():
            if hasattr(self.device, "clear_rpc_trace"):
                self.device.clear_rpc_trace()
            try:
                report = self.device.inspect_mark_experiments(tuple(names))
            except Exception as error:
                from zen_hardware.rpc_diagnostics import diagnostic_from_error
                report = {"kind": "read_only_experiment_check", "device_actions_performed": False,
                          "errors": [diagnostic_from_error(error) or {"message": self._mark_hint(error)}]}
            from zen_records import utc_now
            report.update({"checked_at": utc_now(), "simulated": self.simulated,
                           "reported_zen_version": reported_zen_version, "version_source": "operator"})
            self.mark_diagnostic_report = report
            self.events.put(("mark_diagnostic", report))
            self._save_capabilities()
        self._launch(action,kind="read_only")

    def run_hardware_test(self, session, operation, parameters, *, confirmed=False, timeout_s=60, relative=None):
        """Use the same device task gate as both production measurement flows."""
        if session.library is None or session.library.device is not self.device:
            raise ValueError("测试会话与当前设备不一致，请重新绑定")
        from zen_hardware.compat_step import CompatStep, Reference, coords
        compat = isinstance(relative, CompatStep)
        if compat and self.state in ('未连接','设备状态待确认'):
            raise ValueError('请先完成连接及恢复核验')
        def action():
            generation = self.action_generation
            try:
                extra = {'relative':relative} if relative is not None else {}
                report=session.execute(operation,parameters,confirmed=confirmed,timeout_s=timeout_s,stop=self._stop, **extra)
            except Exception as error:
                from zen_hardware.rpc_diagnostics import diagnostic_from_error
                from zen_hardware.library import safe
                report={'operation':operation,'parameters':safe(parameters),'status':'failed','writes':True,
                        'recovery_required':True,'result':None,
                        'note':'单步调用未按预期返回；须现场确认设备动作已结束',
                        'error':diagnostic_from_error(error) or {'code':type(error).__name__,
                            'message':str(error) or '调用失败，请检查接口与日志目录'}}
            if operation in ('connect','disconnect','initialize_stage','move_xy'):
                self.xy_trial=None
            if report.get('field_step') and operation=='move_xy' and report.get('completion',{}).get('verified') and not self._stop.is_set():
                self.xy_trial=report['completion']
            if report['recovery_required'] or markers(self.root,self.simulated) or self._stopping_xy.locked():
                self._state("设备状态待确认",detail="硬件单步已返回或失败；须现场核对动作结束，日志中保留实际结果")
            elif operation=='disconnect':
                self._state("未连接",detail="客户端通道已断开，不代表物理动作已停止")
            elif operation=='connect' and report['status']=='success':
                self._state("通信就绪（硬件单步）",detail="仅通道已连接；认证/位置/业务就绪须分别验证")
            elif report.get('field_step'):
                self._state('通信就绪（硬件单步）',detail='试动仅核验本次读回，未放行自动运行')
            elif report.get('completion',{}).get('verified'):
                self._state('就绪',detail='硬件操作已通过只读完成检查')
            elif report['writes'] and self.state not in ('就绪','完成','已中止'):
                self._state('通信就绪（硬件单步）',detail='通道已连接；请执行只读就绪校验')
            if (compat and report['status']=='success' and not report['recovery_required']
                    and self.state=='通信就绪（硬件单步）' and not self._stop.is_set()
                    and report.get('completion',{}).get('verified')):
                self.compat_reference = Reference(session, self.device, generation,
                                                  relative.corridor, coords(report['after'][-1]))
            self._save_capabilities()
            self.events.put(("hardware_result",report))
        self._launch(action,kind="hardware")

    def run_hardware_batch(self,session,plan,*,timeout_s,zero_z=False,zero_xy=False):
        if session.library is None or session.library.device is not self.device:raise ValueError('请先绑定当前设备')
        from copy import deepcopy
        snapshot=deepcopy(plan)
        def action():
            from zen_hardware.batch import execute_batch
            self._state('硬件批量测试')
            try:
                report=execute_batch(session,snapshot,timeout_s=timeout_s,stop=self._stop,zero_z=zero_z,zero_xy=zero_xy,progress=lambda r:self.events.put(('hardware_batch_progress',r)))
                self.events.put(('hardware_batch_result',report))
            except Exception as error:
                self._state('设备状态待确认',detail='批量测试日志/执行异常：'+str(error));return
            if session.uncertain:self._state('设备状态待确认',detail='测试已报告异常；请执行只读设备状态检查')
            elif not getattr(self.device,'connected',False):self._state('未连接')
            elif any(r.get('report',{}).get('completion',{}).get('verified') for r in report['items']):self._state('就绪',detail='批量测试结束，详见逐项报告')
            else:self._state('通信就绪（硬件单步）',detail='批量测试结束，业务采集前执行只读就绪检查')
        self._launch(action)

    def read_only(self, tag, query):
        """Run a side query under the same device gate as motion and capture."""
        def action():
            try:
                result = query(self.device)
            except Exception as error:
                self.events.put(('read_only_error', tag, error))
            else:
                self.events.put(('read_only_result', tag, result))
        self._launch(action,kind="read_only")

    def start_sequence(self, plan, output, *, confirmed=False,
                       experiment_loading_confirmed=False, confirmed_start=None,
                       session=None, preflight=None, attestations=None):
        from pathlib import Path
        from zen_sequence import execute_sequence, validate_capabilities
        from zen_fit import FIELD_CONVENTION
        if not confirmed or not experiment_loading_confirmed:
            raise ValueError('须确认全部路径/安全 Z 与实验不会改变物镜或恢复位置')
        if not self.xy_enabled:
            raise ValueError('Sequence 需要电动 XY，无 XY 模式不可执行')
        if self.state not in {'就绪','完成','已中止'} or pending_recovery(self.root,simulated=self.simulated):
            raise RuntimeError('设备未就绪或存在待恢复记录')
        plan.validate(self.validate)
        validate_capabilities(self.device,plan.measure_enabled)
        if not self.simulated and (plan.simulated_configuration or plan.tilt.sign_convention != FIELD_CONVENTION):
            raise ValueError('演示配置不能用于现场任务，请新建现场任务并核对测角配方')
        if confirmed_start is None or len(confirmed_start)!=2 or not all(isfinite(v) for v in confirmed_start):
            raise ValueError('请先完成执行前起点检查')
        if Path(output).expanduser().resolve().is_relative_to(self.root.resolve()):
            raise ValueError('Sequence 图像目录请选择运行记录目录之外的位置')
        # Freeze a snapshot before starting the worker; edits cannot affect an active run.
        from copy import deepcopy
        snapshot=deepcopy(plan);start=tuple(confirmed_start)
        info={k:str((session or {}).get(k,''))[:512] for k in ('sample','operator')}
        record=self.freeze_preflight(preflight,plan,start) if preflight else None
        signed=list(attestations or [])
        self._launch(lambda:execute_sequence(self,snapshot,output,start,info,
                                             preflight=record,attestations=signed))

    def start_program(self, plan, output, *, session, preflight, confirmed=False):
        from copy import deepcopy
        from pathlib import Path
        from zen_program import execute_program
        from zen_steps import capability_issues, validate_program

        plan = validate_program(
            {
                "program_steps": list(plan.steps),
                "common_params": plan.common,
                "coordinate_system": "设备绝对坐标（装夹基准须人工核对）",
                "product_family": plan.name,
                "example": plan.simulated_configuration,
            },
            plan.recipe_identity,
            scope=plan.execution_scope,
        )
        if not confirmed:
            raise ValueError("请确认本次运动路径与实验行为")
        if self.state not in {"就绪", "完成", "已中止"} or pending_recovery(
            self.root, simulated=self.simulated
        ):
            raise RuntimeError("设备未就绪或存在待恢复记录")
        issues = capability_issues(plan, self.device)
        if issues:
            raise ValueError("\n".join(issues))
        if not self.simulated and plan.simulated_configuration:
            raise ValueError("演示配置不可用于真实设备")
        target = Path(output).expanduser().resolve()
        if (
            not str(output).strip()
            or not Path(output).is_absolute()
            or target.is_relative_to(self.root.resolve())
        ):
            raise ValueError("请选择运行记录目录之外的图像绝对路径")
        snapshot = deepcopy(plan)
        info = deepcopy(session)
        checked = deepcopy(preflight)
        self._launch(lambda: execute_program(self, snapshot, target, info, checked))
