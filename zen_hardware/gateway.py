"""ZEN 2026.11.1 adapter using official generated Python gRPC modules.

The channel factory owns TLS and token configuration. It must return a
secure, authenticated channel with retries disabled for device commands.
"""

from . import AutofocusTimeout, DeviceDisconnected, Motion
from .mark_gateway import GatewayMarkMixin
from .rpc_diagnostics import RpcDiagnosticsMixin
from .controls import GatewayControlsMixin


def connection_hint(error):
    """Return operator guidance without exposing RPC details or credentials."""
    if isinstance(error, ImportError):
        return "缺少 Gateway 依赖，请从完整 Windows 便携包启动"
    if isinstance(error, OSError) and not isinstance(error, DeviceDisconnected):
        return "无法读取 CA 证书，请检查文件路径和权限"
    if isinstance(error, DeviceDisconnected):
        return ("Gateway 连接超时。先确认托盘中的 Gateway 已启动，并核对客户端地址和监听端口。"
                "若 Gateway 无法启动，请检查端口是否被占用或保留。端口正确时，再核对主机名和 Gateway 的 CA 证书。")
    if isinstance(error, ValueError):
        return "Gateway 配置或 XY 读数无效，请检查证书、令牌和载物台"
    try:
        import grpc
    except ImportError:
        return "缺少 Gateway 依赖，请从完整 Windows 便携包启动"
    if isinstance(error, grpc.RpcError):
        return {
            grpc.StatusCode.UNAUTHENTICATED: "Gateway 认证失败。从当前 Gateway 的托盘菜单复制全局控制令牌，填入连接设置后重试。",
            grpc.StatusCode.PERMISSION_DENIED: "Gateway 拒绝该调用。请启用 Unsupervised API Mode（ZEN：Tools → Options → ZEN API；ZEN core：主页 API Mode），确认 ZEN API toolkit 已激活，再核对令牌是否来自当前 Gateway。",
            grpc.StatusCode.UNIMPLEMENTED: "当前 ZEN/Gateway 未注册该方法。请核对 ZEN 版本与本软件所需 API（2026.11.1）是否匹配，以及 ZEN API toolkit 是否已激活。",
            grpc.StatusCode.UNAVAILABLE: "请启动 ZEN 或 ZEN Core。将鼠标移到 Gateway 托盘图标，确认 ZEN 已连接并注册服务，再核对当前配置是否提供 XY 方法。",
            grpc.StatusCode.DEADLINE_EXCEEDED: "XY 读取超时。查看 Gateway 托盘提示，确认 ZEN 正在运行并已注册服务，再重新检查。",
        }.get(error.code(), "XY 服务调用失败，请检查 ZEN 和 Gateway 状态")
    return "连接或状态读取失败，请检查 ZEN 和 Gateway 状态"


def secure_channel(address, certificate, token):
    """Open a TLS channel using the Gateway's documented control-token header."""
    import grpc

    if not address or not certificate or not token or not token.isascii() or any(
        not 33 <= ord(character) <= 126 for character in token
    ):
        raise ValueError("需提供有效的 Gateway 地址、PEM 证书和控制令牌")

    def metadata(context, callback):
        callback((("control-token", token),), None)

    credentials = grpc.composite_channel_credentials(
        grpc.ssl_channel_credentials(root_certificates=certificate),
        grpc.metadata_call_credentials(metadata),
    )
    return grpc.secure_channel(address, credentials, options=(("grpc.enable_retries", 0), ("grpc.max_receive_message_length", 256 * 1024 * 1024)))


class GatewayDevice(GatewayMarkMixin, GatewayControlsMixin, RpcDiagnosticsMixin):
    def __init__(self, channel_factory, *, rpc_timeout=5.0, xy_enabled=True,
                 allow_focus_v1=False, allow_unverified_af=False,
                 allow_definite_focus=False, position_stability_compat=False):
        self.clear_rpc_trace()
        self.xy_enabled = xy_enabled
        # Explicit opt-in only: Focus v1 reports micrometres where v2 reports
        # metres. Never enabled silently; see read_z/move_z.
        self.allow_focus_v1 = allow_focus_v1
        # Explicit opt-in only: when neither AF parameter read nor write exists,
        # FindAutoFocus would run the experiment's stored search range which we
        # cannot verify. Never enabled silently.
        self.allow_unverified_af = allow_unverified_af
        # Explicit opt-in only: DefiniteFocusService is a different engine
        # (infrared-reflection surface detection, ZEN-bounded range). It is the
        # fallback when the software AF service is absent; never silent.
        self.allow_definite_focus = allow_definite_focus
        # Explicit opt-in only: for field-verified LSM stages reporting
        # StageState=3 (NORMAL) and StageMotionState=0 (UNSPECIFIED), use
        # bounded multi-sample position readback stability instead of IDLE.
        self.position_stability_compat = bool(position_stability_compat)
        self.xy_feedback_note = ""
        from .capability import CapabilityMatrix
        self.capabilities = CapabilityMatrix()
        self._channel_factory = channel_factory
        self._timeout = rpc_timeout
        self._channel = None
        self._experiment_id = None

    @property
    def connected(self):
        return self._channel is not None

    def close(self):
        channel, self._channel = self._channel, None
        self._experiment_id = None
        self._dyn_pools = {}  # reflection schemas belong to the closed Gateway
        if channel is not None:
            channel.close()

    def connect(self):
        self.connect_transport()
        try:
            self.probe_services()
            return self.read_xy() if self.xy_enabled else self.read_z()
        except Exception:
            self.close()
            raise

    def connect_transport(self):
        """TLS/channel only: no experiment, position, motion or acquisition RPC."""
        import grpc
        from zen_api.acquisition.v1beta import experiment_service_pb2_grpc
        from zen_api.hardware.v1 import simple_stage_service_pb2_grpc, stage_service_pb2_grpc
        from zen_api.lm.acquisition.v1 import experiment_sw_autofocus_service_pb2_grpc

        self.close()
        self._channel = self._channel_factory()
        if self.xy_enabled:
            self._xy = simple_stage_service_pb2_grpc.SimpleStageServiceStub(self._channel)
            self._stage = stage_service_pb2_grpc.StageServiceStub(self._channel)
        self._experiments = experiment_service_pb2_grpc.ExperimentServiceStub(self._channel)
        self._af = experiment_sw_autofocus_service_pb2_grpc.ExperimentSwAutofocusServiceStub(
            self._channel
        )
        try:
            grpc.channel_ready_future(self._channel).result(timeout=self._timeout)
        except grpc.FutureTimeoutError:
            self.close()
            raise DeviceDisconnected("Gateway TLS 连接超时") from None
        except Exception:
            self.close()
            raise

    def probe_services(self, timeout=3.0):
        """List Gateway-registered services into the capability matrix.

        Read-only and never raises: a Gateway without reflection support
        simply leaves the matrix service-blind. Candidate services that are
        absent mark their methods unsupported so they fail fast afterwards.
        """
        if self._channel is None:
            return None
        from .reflection import OPTIONAL_SERVICES, REQUIRED_SERVICES, list_services
        try:
            names = list_services(self._channel, timeout=timeout)
        except Exception:
            return None
        candidates = set(REQUIRED_SERVICES["motorized" if self.xy_enabled else "no_xy"])
        candidates.update(OPTIONAL_SERVICES)
        self.capabilities.note_services(names, candidates)
        return names

    def _xy_rpc(self, method, request):
        """Explicit equivalent metre-based Stage route for documented ZEN 3.12.

        The generic hardware.v1.StageService is a different multi-axis API;
        it is never selected as a substitute for this two-axis service.
        """
        import grpc
        primary='zen_api.hardware.v1.SimpleStageService'
        try:
            return self._rpc(primary+'.'+method,getattr(self._xy,method),request,timeout=self._timeout)
        except grpc.RpcError as error:
            if error.code()!=grpc.StatusCode.UNIMPLEMENTED:raise
            original=error
        legacy='zen_api.lm.hardware.v2.StageService'
        names=getattr(self.capabilities,'services',None)
        if names is None:
            from .reflection import list_services
            names=list_services(self._channel,timeout=self._timeout)
        if legacy in names:
            reply=self._dyn_call(legacy,method,request,self._timeout)
            if reply is not None:return reply
        raise original

    def read_xy(self):
        if not self.xy_enabled:
            raise RuntimeError("无 XY 单点采图模式不提供 XY 操作")
        from zen_api.hardware.v1.simple_stage_service_pb2 import SimpleStageServiceGetPositionRequest

        reply = self._xy_rpc("GetPosition", SimpleStageServiceGetPositionRequest())
        return reply.x, reply.y

    def read_motion_feedback(self):
        if not self.xy_enabled:
            raise RuntimeError("无 XY 单点采图模式不提供 XY 操作")
        from zen_api.hardware.v1.stage_service_pb2 import StageServiceGetStageMotionStateRequest
        from zen_api.hardware.v1 import stage_motion_state_pb2 as states

        reply = self._rpc("zen_api.hardware.v1.StageService.GetStageMotionState", self._stage.GetStageMotionState,
            StageServiceGetStageMotionStateRequest(), timeout=self._timeout
        )
        from .xy_diagnostics import enum_details
        self.last_xy_motion = enum_details(reply)
        if getattr(self, "_rpc_trace", None):
            self._rpc_trace[-1].update(self.last_xy_motion)
        return {
            states.STAGE_MOTION_STATE_IDLE: Motion.IDLE,
            states.STAGE_MOTION_STATE_MOVING: Motion.MOVING,
            states.STAGE_MOTION_STATE_ERROR: Motion.ERROR,
        }.get(reply.state, Motion.UNKNOWN)

    def read_stage_state(self):
        if not self.xy_enabled:
            raise RuntimeError("无 XY 模式不查询载台")
        from zen_api.hardware.v1.stage_service_pb2 import StageServiceGetStageStateRequest
        from .xy_diagnostics import enum_details
        reply = self._rpc("zen_api.hardware.v1.StageService.GetStageState",
                          self._stage.GetStageState, StageServiceGetStageStateRequest(),
                          timeout=self._timeout)
        info = enum_details(reply)
        if getattr(self, "_rpc_trace", None):
            self._rpc_trace[-1].update(info)
        return info

    @property
    def xy_feedback_mode(self):
        if (
            self.position_stability_compat
            and getattr(self, "stage_feedback", {}).get("raw_state") == 3
            and getattr(self, "last_xy_motion", {}).get("raw_state") == 0
        ):
            return "position_stability_3_0"
        return "standard"

    def motion_state(self):
        """Effective motion interlock. Keep raw, independent RPCs available for diagnostics."""
        import grpc
        from math import hypot, isfinite
        from time import monotonic, sleep
        self.xy_block_reason = ""
        self.xy_feedback_note = ""
        self.stage_feedback = {}
        self.last_xy_motion = {}
        original = self._timeout
        deadline = monotonic() + original
        try:
            self.stage_feedback = self.read_stage_state()
            self._timeout = deadline - monotonic()
            if self._timeout <= 0:
                raise TimeoutError("载台状态核验超时")
            motion = self.read_motion_feedback()
        except (grpc.RpcError, TimeoutError) as error:
            self.xy_block_reason = f"载台状态未核验：{error}"
            return Motion.UNKNOWN
        finally:
            self._timeout = original
        code = self.stage_feedback['raw_state']
        if code != 3:
            self.xy_block_reason = {
                5: "ZEN 报告载台需要初始化，绝对坐标可能不可靠；请核对设备配置，未自动初始化",
                4: "载台正在初始化，请等待设备端完成",
                2: "载台报告设备错误，请在 ZEN 检查",
            }.get(code, "载台状态未明确正常，请执行 XY 载台只读诊断")
            self.xy_block_reason += " · " + self.stage_feedback['enum_name']
            return Motion.ERROR if code == 2 else Motion.UNKNOWN
        if (
            motion is Motion.UNKNOWN
            and self.position_stability_compat
            and self.last_xy_motion.get("raw_state") == 0
        ):
            # Explicit 3/0 position-stability compat mode: raw MotionState stays
            # 0 (UNSPECIFIED), and stationary status is verified via 2 bounded
            # readback samples rather than faking IDLE.
            try:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("位置稳态核验超时")
                self._timeout = min(original, remaining)
                xy1 = self.read_xy()
                if not all(isfinite(v) for v in xy1):
                    raise ValueError("XY 位置回读无效")
                wait_s = min(0.05, max(0.0, (deadline - monotonic()) / 3.0))
                if wait_s > 0:
                    sleep(wait_s)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("位置稳态核验超时")
                self._timeout = min(original, remaining)
                xy2 = self.read_xy()
                if not all(isfinite(v) for v in xy2):
                    raise ValueError("XY 位置回读无效")
            except (grpc.RpcError, TimeoutError, ValueError) as error:
                self.xy_block_reason = f"位置稳态核验失败：{error}"
                return Motion.UNKNOWN
            finally:
                self._timeout = original
            if hypot(xy2[0] - xy1[0], xy2[1] - xy1[1]) > 1e-6:
                self.xy_block_reason = "位置稳态核验检测到 XY 正在变化（外部或未结束运动）"
                return Motion.MOVING
            self.xy_feedback_note = "3/0 位置稳态兼容模式（MotionState=UNSPECIFIED，已通过双采稳态核验）"
            return Motion.IDLE
        if motion is not Motion.IDLE:
            self.xy_block_reason = {Motion.ERROR:"XY 运动错误", Motion.MOVING:"XY 正在运动"}.get(
                motion, "XY 运动反馈未指定或未知") + " · " + self.last_xy_motion["enum_name"]
        return motion

    def require_xy_ready(self):
        if self.xy_enabled and self.motion_state() is not Motion.IDLE:
            raise ValueError(self.xy_block_reason or "XY 未空闲")

    def trial_move_xy(self,x,y):
        # Dedicated validation of this RPC only, without any version fallback.
        from google.protobuf.wrappers_pb2 import DoubleValue
        from zen_api.hardware.v1.simple_stage_service_pb2 import SimpleStageServiceMoveToRequest
        if not self.xy_enabled or not self.connected:
            raise RuntimeError('XY 通道不可用')
        req=SimpleStageServiceMoveToRequest(x=DoubleValue(value=x),y=DoubleValue(value=y))
        return self._rpc('zen_api.hardware.v1.SimpleStageService.MoveTo',self._xy.MoveTo,
                         req,timeout=self._timeout).position_changed

    def stop_xy_direct(self):
        # Independent deadline and log. Never mutate the motion thread's trace.
        from zen_api.hardware.v1.simple_stage_service_pb2 import SimpleStageServiceStopRequest
        if not self.xy_enabled or not self.connected:
            raise RuntimeError('XY 通道不可用')
        import grpc
        from .rpc_diagnostics import GatewayCallError
        try:
            self._xy.Stop(SimpleStageServiceStopRequest(),timeout=2.0)
        except grpc.RpcError as exc:
            raise GatewayCallError('zen_api.hardware.v1.SimpleStageService.Stop',
                                   exc.code() or grpc.StatusCode.UNKNOWN,exc.details()) from exc

    def move_xy(self, x, y):
        if not self.xy_enabled:
            raise RuntimeError("无 XY 单点采图模式不提供 XY 操作")
        from google.protobuf.wrappers_pb2 import DoubleValue
        from zen_api.hardware.v1.simple_stage_service_pb2 import SimpleStageServiceMoveToRequest

        reply = self._xy_rpc("MoveTo", SimpleStageServiceMoveToRequest(
            x=DoubleValue(value=x), y=DoubleValue(value=y)))

        changed = getattr(reply, "position_changed", None)
        if getattr(self, "_rpc_trace", None):
            self._rpc_trace[-1]["position_changed"] = changed
        return changed

    def load_experiment(self, name):
        from zen_api.acquisition.v1beta.experiment_service_pb2 import ExperimentServiceLoadRequest

        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("实验名称不能为空")
        self._experiment_id = None
        self._prepared_af = None
        reply = self._rpc("zen_api.acquisition.v1beta.ExperimentService.Load", self._experiments.Load,
            ExperimentServiceLoadRequest(experiment_name=clean_name), timeout=self._timeout
        )
        if not reply.experiment_id:
            raise RuntimeError("Gateway 未返回已加载的实验 ID")
        self._experiment_id = reply.experiment_id

    def autofocus(self, timeout_seconds):
        import grpc
        from google.protobuf.wrappers_pb2 import DoubleValue
        from zen_api.lm.acquisition.v1.experiment_sw_autofocus_service_pb2 import (
            ExperimentSwAutofocusServiceFindAutoFocusRequest,
        )

        if self._experiment_id is None:
            raise RuntimeError("请先加载实验")
        if getattr(self, '_prepared_af', None) == (self._experiment_id, 'definite_focus'):
            return self.definite_focus_surface(timeout_seconds)
        request = ExperimentSwAutofocusServiceFindAutoFocusRequest(
            experiment_id=self._experiment_id, timeout=DoubleValue(value=timeout_seconds)
        )
        try:
            reply = self._af_rpc('FindAutoFocus', request, timeout_seconds + self._timeout)
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                raise AutofocusTimeout("AF 调用超时，设备状态待确认") from exc
            if exc.code() == grpc.StatusCode.UNAVAILABLE:
                raise DeviceDisconnected("AF 期间 Gateway 不可用，设备状态待确认") from exc
            if exc.code() == grpc.StatusCode.UNIMPLEMENTED and self.allow_definite_focus:
                # Software AF service absent (ZEN 3.12): hardware Definite
                # Focus finds the surface within its ZEN-configured range.
                return self.definite_focus_surface(timeout_seconds)
            raise
        return reply.focus_position
