"""Native ZEN TilesService read-only capability probe and experiment preparation.

Official ZEISS OAD service paths:
- ZEN 3.12:      zen_api.lm.acquisition.v1beta.TilesService
- ZEN 3.14/3.15: zen_api.lm.acquisition.v1.TilesService

All API length fields (center_x, center_y, width, height, z) are strictly in
METRES (m). UI inputs use MICROMETRES (µm) and are converted explicitly here.

Safety invariants:
1. Stage 1 (probe_tile_scan_capabilities) is strictly READ-ONLY: NEVER calls
   Load, Clone, Clear, Save, RunExperiment, MoveTo, or AF.
2. Stage 2 (prepare_tile_experiment) NEVER calls Clear or AddRectangleTileRegion
   on the original loaded experiment ID; it only operates on a verified distinct
   cloned experiment ID and stops in 'prepared' state without starting scanning.
3. Never retries another write RPC after PERMISSION_DENIED or DEADLINE_EXCEEDED.
"""

from math import isclose, isfinite
from time import monotonic
from zen_records import utc_now

TILES_V1_SERVICE = "zen_api.lm.acquisition.v1.TilesService"
TILES_V1BETA_SERVICE = "zen_api.lm.acquisition.v1beta.TilesService"
EXPERIMENT_SERVICE = "zen_api.acquisition.v1beta.ExperimentService"
EXPERIMENT_STREAMING_SERVICE = "zen_api.acquisition.v1beta.ExperimentStreamingService"

TILES_METHODS = (
    "IsTilesExperiment",
    "AddRectangleTileRegion",
    "AddEllipseTileRegion",
    "AddPolygonTileRegion",
    "AddPositions",
    "Clear",
)

# Reference configuration from user's ZEN 3.12 5X/Zoom0.5 confocal screenshot.
# Used ONLY for UI example defaults, simulation, and theoretical estimation;
# NEVER hardcoded as real hardware acquisition parameters.
DEFAULT_EXAMPLE_SPEC = {
    "source_note": "示例参考配置（来自 ZEN 3.12 5X/Zoom0.5 截图），仅用于界面默认与模拟估算，不作为实机硬编码参数",
    "zen_version_reference": "3.12",
    "acquisition_mode": "LSM 共聚焦",
    "laser_nm": 405,
    "objective": "5X / NA 0.2",
    "scan_zoom": 0.5,
    "resolution_px": (144, 112),
    "fov_um": (2555.6, 1987.7),
    "pixel_size_um": 17.75,
    "frame_time_ms": 203.64,
    "pixel_time_us": 5.41,
    "scan_speed": 8,
    "direction": "单向",
    "averaging": "无",
    "bit_depth": 8,
    "overlap_ratio": 0.10,
    "small_trial_2x2_width_um": 4855.6,
    "small_trial_2x2_height_um": 3776.6,
    "wafer_30x30mm_tiles_estimate": 221,
    "wafer_30x30mm_laser_only_s": 45.0,
}


class TileCapabilityError(RuntimeError):
    """TilesService or prerequisite hardware capability is missing or rejected."""


def um_to_m(value_um, label="坐标") -> float:
    if isinstance(value_um, bool):
        raise ValueError(f"{label} 必须为有效数值（µm）")
    try:
        v = float(value_um)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须为有效数值（µm）") from exc
    if not isfinite(v):
        raise ValueError(f"{label} 必须为有限数值（µm）")
    return v * 1e-6


def m_to_um(value_m) -> float | None:
    if value_m is None or isinstance(value_m, bool):
        return None
    try:
        v = float(value_m)
    except (TypeError, ValueError):
        return None
    return v * 1e6 if isfinite(v) else None


def _inspect_service_methods(device, service_name, timeout=5.0):
    """Return tuple of visible method names for `service_name`, or None if unknown."""
    if hasattr(device, "tile_reflection_methods"):
        return device.tile_reflection_methods(service_name)
    pool_fn = getattr(device, "_dyn_pool", None)
    if pool_fn is None or getattr(device, "_channel", None) is None:
        return None
    pool = pool_fn(service_name)
    if pool is None:
        return None
    try:
        svc = pool.FindServiceByName(service_name)
        return tuple(sorted(svc.methods_by_name.keys()))
    except Exception:
        return None


def _discover_services(device, timeout=5.0):
    """Return (reflection_state, services_tuple_or_None)."""
    if hasattr(device, "tile_reflection_services"):
        return device.tile_reflection_services()
    channel = getattr(device, "_channel", None)
    if channel is None:
        return ("模拟/非Gateway设备", None)
    from .reflection import list_services

    try:
        names = tuple(list_services(channel, timeout=timeout))
        return ("可用", names)
    except ImportError:
        return ("不可用（缺少 grpcio-reflection）", None)
    except Exception as exc:
        return (f"不可用（未知：{exc}）", None)


def _read_zen_version(device):
    """Best-effort read-only ZEN version inspection; never guesses."""
    if hasattr(device, "reported_zen_version"):
        ver = getattr(device, "reported_zen_version")
        if callable(ver):
            try:
                ver = ver()
            except Exception:
                ver = None
        if ver:
            return str(ver)
    return "未知（Gateway 未暴露版本号接口）"


def _active_tiles_service(device, services=None):
    """Return preferred registered TilesService full name, or None."""
    if services is None:
        _, services = _discover_services(device)
    if services is not None:
        if TILES_V1_SERVICE in services:
            return TILES_V1_SERVICE
        if TILES_V1BETA_SERVICE in services:
            return TILES_V1BETA_SERVICE
        return None
    # When reflection is unavailable, attempt official v1 first (with v1beta fallback ONLY on UNIMPLEMENTED).
    return TILES_V1_SERVICE


def _call_tiles_rpc(device, method_name, fields_dict, *, timeout=10.0):
    """Invoke a TilesService method on either a mock/simulated device or real Gateway.

    Never retries another write method on PERMISSION_DENIED or DEADLINE_EXCEEDED.
    Only tries v1beta after v1 when v1 returns UNIMPLEMENTED (or when reflection
    shows only v1beta is registered).
    """
    if hasattr(device, "call_tiles_rpc"):
        return device.call_tiles_rpc(method_name, fields_dict, timeout=timeout)

    import grpc
    from google.protobuf import message_factory
    from google.protobuf.wrappers_pb2 import DoubleValue

    if getattr(device, "_channel", None) is None:
        raise TileCapabilityError("请先连接 Gateway")

    _, services = _discover_services(device, timeout=min(timeout, 5.0))
    candidates = []
    if services is not None:
        for svc in (TILES_V1_SERVICE, TILES_V1BETA_SERVICE):
            if svc in services:
                candidates.append(svc)
        if not candidates:
            raise TileCapabilityError(
                "Gateway 未注册 TilesService（v1 与 v1beta 均未发现），已停止调用"
            )
    else:
        candidates = [TILES_V1_SERVICE, TILES_V1BETA_SERVICE]

    last_unimplemented = None
    for service_name in candidates:
        # 1) Try generated stub if present for v1
        if service_name == TILES_V1_SERVICE:
            try:
                from importlib import import_module

                pb2 = import_module("zen_api.lm.acquisition.v1.tiles_service_pb2")
                pb2_grpc = import_module(
                    "zen_api.lm.acquisition.v1.tiles_service_pb2_grpc"
                )
                stub = pb2_grpc.TilesServiceStub(device._channel)
                req_cls = getattr(pb2, f"TilesService{method_name}Request")
                kwargs = {}
                for k, v in fields_dict.items():
                    if k == "experiment_id":
                        kwargs[k] = str(v)
                    else:
                        kwargs[k] = DoubleValue(value=float(v))
                reply = device._rpc(
                    f"{service_name}.{method_name}",
                    getattr(stub, method_name),
                    req_cls(**kwargs),
                    timeout=timeout,
                )
                return service_name, reply
            except ImportError:
                pass
            except grpc.RpcError as exc:
                if exc.code() == grpc.StatusCode.UNIMPLEMENTED:
                    last_unimplemented = exc
                    continue
                raise

        # 2) Dynamic reflection-built message call (supports ZEN 3.12 v1beta & v1 without generated stub)
        pool = device._dyn_pool(service_name)
        if pool is None:
            continue
        try:
            svc_desc = pool.FindServiceByName(service_name)
            method_desc = svc_desc.methods_by_name.get(method_name)
            if method_desc is None:
                continue
            req_cls = message_factory.GetMessageClass(method_desc.input_type)
            resp_cls = message_factory.GetMessageClass(method_desc.output_type)
            req = req_cls()
            for k, v in fields_dict.items():
                fdesc = req.DESCRIPTOR.fields_by_name.get(k)
                if fdesc is None:
                    raise TileCapabilityError(
                        f"{service_name}.{method_name} 缺少预期字段 {k}"
                    )
                if fdesc.message_type is not None:
                    getattr(req, k).value = float(v)
                else:
                    setattr(req, k, v)
            call = device._channel.unary_unary(
                f"/{service_name}/{method_name}",
                request_serializer=lambda m: m.SerializeToString(),
                response_deserializer=resp_cls.FromString,
            )
            reply = device._rpc(
                f"{service_name}.{method_name}", call, req, timeout=timeout
            )
            return service_name, reply
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.UNIMPLEMENTED:
                last_unimplemented = exc
                continue
            raise

    if last_unimplemented is not None:
        raise last_unimplemented
    raise TileCapabilityError(
        f"无法解析 {method_name} 的服务端描述符或方法未实现（未尝试替代写入接口）"
    )


def probe_tile_scan_capabilities(
    device,
    *,
    recovery_locked: bool = False,
    existing_experiment_id: str | None = None,
    timeout: float = 5.0,
) -> dict:
    """Stage 1: Strictly READ-ONLY capability inspection.

    NEVER calls Load, Clone, Clear, Save, RunExperiment, MoveTo, or AF.
    May call IsTilesExperiment ONLY when `existing_experiment_id` is explicitly
    provided and the service method is confirmed read-only (NO_SIDE_EFFECTS).
    """
    t0 = monotonic()
    connected = bool(device is not None and getattr(device, "connected", True))
    simulated = bool(getattr(device, "simulated_tile_device", False)) or (
        device is not None and "Simulated" in type(device).__name__
    )
    xy_enabled = bool(getattr(device, "xy_enabled", False)) if connected else False

    reflection_status = "未连接"
    services = None
    if connected:
        reflection_status, services = _discover_services(device, timeout=timeout)

    def _svc_status(full_name):
        if not connected:
            return "未连接"
        if services is None:
            return "未知（反射不可用）"
        return "已注册" if full_name in services else "未注册"

    v1beta_status = _svc_status(TILES_V1BETA_SERVICE)
    v1_status = _svc_status(TILES_V1_SERVICE)
    exp_status = _svc_status(EXPERIMENT_SERVICE)
    stream_status = _svc_status(EXPERIMENT_STREAMING_SERVICE)

    visible_methods = {}
    active_service = None
    if connected and services is not None:
        for svc_name in (TILES_V1_SERVICE, TILES_V1BETA_SERVICE):
            if svc_name in services:
                methods = _inspect_service_methods(device, svc_name, timeout=timeout)
                if methods is not None:
                    visible_methods[svc_name] = methods
                if active_service is None:
                    active_service = svc_name

    def _method_status(method_name):
        if not connected:
            return "未连接"
        if services is None:
            return "未知（反射不可用）"
        if not active_service:
            return "服务未注册"
        methods = visible_methods.get(active_service)
        if methods is None:
            return "未知（未获取方法描述符）"
        return "方法定义可见" if method_name in methods else "未在服务描述符中发现"

    # Read current Z (safe read-only)
    z_m = None
    z_status = "未连接"
    if connected:
        try:
            z_val = device.read_z()
            if isfinite(z_val):
                z_m = float(z_val)
                z_status = "可用"
            else:
                z_status = "读数无效"
        except Exception as exc:
            z_status = f"读取失败（{exc}）"

    # Read XY & motion state ONLY when motorized XY is enabled
    xy_m = None
    motion_str = "不适用（无电动 XY）"
    if connected and xy_enabled:
        try:
            rx, ry = device.read_xy()
            if isfinite(rx) and isfinite(ry):
                xy_m = (float(rx), float(ry))
        except Exception:
            xy_m = None
        try:
            st = device.motion_state()
            motion_str = getattr(st, "name", str(st))
        except Exception as exc:
            motion_str = f"读取失败（{exc}）"

    # Optional read-only IsTilesExperiment ONLY when caller already holds a valid experiment_id
    tiles_dim_status = "尚未检查（只读阶段不自动 Load 实验）"
    is_tiles_result = None
    if (
        connected
        and existing_experiment_id
        and active_service is not None
        and _method_status("IsTilesExperiment") == "方法定义可见"
    ):
        try:
            used_svc, reply = _call_tiles_rpc(
                device,
                "IsTilesExperiment",
                {"experiment_id": existing_experiment_id},
                timeout=timeout,
            )
            is_tiles_result = bool(getattr(reply, "is_tiles_experiment", False))
            tiles_dim_status = (
                f"方法实际调用成功：已启用 Tiles（{used_svc}）"
                if is_tiles_result
                else f"方法实际调用成功：未启用 Tiles（{used_svc}）"
            )
        except Exception as exc:
            tiles_dim_status = f"调用失败（{exc}）"

    zen_version = _read_zen_version(device) if connected else "未连接"
    gateway_label = (
        ("模拟设备已连接（非现场）" if simulated else "已连接")
        if connected
        else "未连接"
    )
    recovery_label = "已锁定（需先核验解除）" if recovery_locked else "未锁定"
    xy_cap_label = "可用（电动 XY）" if (connected and xy_enabled) else ("未安装 / 仅 Z 模式" if connected else "未连接")
    xy_coord_label = (
        f"X={m_to_um(xy_m[0]):.2f} µm, Y={m_to_um(xy_m[1]):.2f} µm"
        if xy_m is not None
        else ("不适用（无电动 XY）" if not xy_enabled else "读取不可用")
    )
    z_coord_label = f"{m_to_um(z_m):.2f} µm" if z_m is not None else "不可用"

    rows = [
        ("Gateway 连接状态", gateway_label, "仅建立通信状态检查"),
        ("ZEN 版本", zen_version, "仅在接口可靠暴露时显示"),
        ("gRPC 反射", reflection_status, "反射不可用时不直接认定不支持"),
        ("TilesService v1beta (ZEN 3.12)", v1beta_status, TILES_V1BETA_SERVICE),
        ("TilesService v1 (ZEN 3.14/3.15)", v1_status, TILES_V1_SERVICE),
        ("IsTilesExperiment", _method_status("IsTilesExperiment"), "只读监测方法（NO_SIDE_EFFECTS）"),
        ("AddRectangleTileRegion", _method_status("AddRectangleTileRegion"), "控制方法 · 单位 m"),
        ("Clear", _method_status("Clear"), "控制方法 · 仅限克隆实验"),
        ("AddEllipseTileRegion", _method_status("AddEllipseTileRegion"), "第一阶段仅识别能力"),
        ("AddPolygonTileRegion", _method_status("AddPolygonTileRegion"), "第一阶段仅识别能力"),
        ("AddPositions", _method_status("AddPositions"), "第一阶段仅识别能力"),
        ("ExperimentService", exp_status, EXPERIMENT_SERVICE),
        ("ExperimentStreamingService", stream_status, EXPERIMENT_STREAMING_SERVICE),
        ("电动 XY 能力", xy_cap_label, "无电动 XY 允许只读检测，禁止启动实际 Tile Scan"),
        ("电动 Z 能力", z_status, "FocusService 只读位置查询"),
        ("当前 XY 坐标", xy_coord_label, "µm"),
        ("当前 Z 坐标", z_coord_label, "µm"),
        ("运动状态", motion_str, "StageService.GetStageMotionState"),
        ("Recovery Lock", recovery_label, "锁定时禁止执行控制与扫描操作"),
        ("实验 Tiles 维度", tiles_dim_status, "仅对已有实验 ID 且只读安全时查询"),
        ("实际小区域扫描", "尚未验证", "须在电动 XY 设备通过阶段②与阶段③实测"),
    ]

    return {
        "kind": "tile_scan_capability_probe",
        "recorded_at": utc_now(),
        "elapsed_s": round(monotonic() - t0, 4),
        "simulated": simulated,
        "connected": connected,
        "zen_version": zen_version,
        "reflection_status": reflection_status,
        "services_registered": list(services) if services is not None else None,
        "active_tiles_service": active_service,
        "visible_methods": {k: list(v) for k, v in visible_methods.items()},
        "xy_enabled": xy_enabled,
        "xy_m": list(xy_m) if xy_m is not None else None,
        "z_m": z_m,
        "motion_state": motion_str,
        "recovery_locked": recovery_locked,
        "is_tiles_experiment": is_tiles_result,
        "device_write_calls_performed": False,
        "verification_levels": {
            "official_definition_exists": True,
            "service_registered": active_service is not None,
            "method_definition_visible": bool(
                active_service
                and visible_methods.get(active_service)
                and "AddRectangleTileRegion" in visible_methods[active_service]
            ),
            "method_call_succeeded": is_tiles_result is not None,
            "experiment_supports_tiles": is_tiles_result,
            "hardware_supports_xy_motion": bool(connected and xy_enabled),
            "full_acquisition_verified": False,
        },
        "matrix": [{"item": a, "result": b, "note": c} for a, b, c in rows],
        "rpc_trace": device.rpc_trace() if hasattr(device, "rpc_trace") else [],
    }


def _snapshot_hardware_state(device):
    snap = {"xy_m": None, "z_m": None, "optics": None}
    try:
        z = device.read_z()
        if isfinite(z):
            snap["z_m"] = float(z)
    except Exception:
        pass
    if getattr(device, "xy_enabled", False):
        try:
            x, y = device.read_xy()
            if isfinite(x) and isfinite(y):
                snap["xy_m"] = (float(x), float(y))
        except Exception:
            pass
    try:
        if hasattr(device, "read_optics"):
            snap["optics"] = device.read_optics()
    except Exception:
        pass
    return snap


def _diff_hardware_state(before, after):
    changes = []
    if before["optics"] is not None and after["optics"] is not None:
        if before["optics"] != after["optics"]:
            changes.append(f"物镜/光路状态变化：{before['optics']} → {after['optics']}")
    if before["z_m"] is not None and after["z_m"] is not None:
        if not isclose(before["z_m"], after["z_m"], abs_tol=1e-7):
            changes.append(
                f"Z 位置变化：{before['z_m']*1e6:.2f} → {after['z_m']*1e6:.2f} µm"
            )
    if before["xy_m"] is not None and after["xy_m"] is not None:
        dx = abs(after["xy_m"][0] - before["xy_m"][0])
        dy = abs(after["xy_m"][1] - before["xy_m"][1])
        if dx > 1e-7 or dy > 1e-7:
            changes.append(
                f"XY 位置变化：({before['xy_m'][0]*1e6:.2f}, {before['xy_m'][1]*1e6:.2f}) → "
                f"({after['xy_m'][0]*1e6:.2f}, {after['xy_m'][1]*1e6:.2f}) µm"
            )
    return changes


def _load_experiment_id(device, experiment_name, timeout):
    if hasattr(device, "tile_load_experiment"):
        return device.tile_load_experiment(experiment_name, timeout=timeout)
    from zen_api.acquisition.v1beta.experiment_service_pb2 import (
        ExperimentServiceLoadRequest,
    )

    reply = device._rpc(
        f"{EXPERIMENT_SERVICE}.Load",
        device._experiments.Load,
        ExperimentServiceLoadRequest(experiment_name=experiment_name),
        timeout=timeout,
    )
    return getattr(reply, "experiment_id", "")


def _clone_experiment_id(device, experiment_id, timeout):
    if hasattr(device, "tile_clone_experiment"):
        return device.tile_clone_experiment(experiment_id, timeout=timeout)
    from zen_api.acquisition.v1beta.experiment_service_pb2 import (
        ExperimentServiceCloneRequest,
    )

    reply = device._rpc(
        f"{EXPERIMENT_SERVICE}.Clone",
        device._experiments.Clone,
        ExperimentServiceCloneRequest(experiment_id=experiment_id),
        timeout=timeout,
    )
    return getattr(reply, "experiment_id", "")


def _export_experiment_xml(device, experiment_id, timeout):
    if hasattr(device, "tile_export_experiment"):
        return device.tile_export_experiment(experiment_id, timeout=timeout)
    try:
        from zen_api.acquisition.v1beta.experiment_service_pb2 import (
            ExperimentServiceExportRequest,
        )

        reply = device._rpc(
            f"{EXPERIMENT_SERVICE}.Export",
            device._experiments.Export,
            ExperimentServiceExportRequest(experiment_id=experiment_id),
            timeout=timeout,
        )
        return getattr(reply, "experiment_xml", None) or getattr(reply, "xml", None)
    except Exception:
        return None


def prepare_tile_experiment(
    device,
    *,
    experiment_name: str,
    center_x_um: float,
    center_y_um: float,
    z_um: float,
    width_um: float,
    height_um: float,
    load_confirmed: bool = False,
    recovery_locked: bool = False,
    timeout: float = 15.0,
) -> dict:
    """Stage 2: Load -> IsTilesExperiment -> Clone -> Clear(clone) -> AddRectangleTileRegion(clone).

    - Requires explicit `load_confirmed=True` because Load may change optics/stage.
    - Audits hardware state before and after Load.
    - NEVER calls Clear or AddRectangleTileRegion on the original experiment ID.
    - NEVER calls Save permanently and NEVER starts acquisition automatically.
    """
    if device is None or not getattr(device, "connected", True):
        raise TileCapabilityError("设备未连接，无法准备 Tile Scan 实验")
    if recovery_locked:
        raise TileCapabilityError("设备处于 Recovery Lock 状态，禁止加载或修改实验")
    if not load_confirmed:
        raise ValueError(
            "Load 可能应用硬件状态、切换物镜或恢复位置，必须先勾选人工确认后再执行"
        )
    exp_name = str(experiment_name or "").strip()
    if not exp_name:
        raise ValueError("请填写 ZEN 实验模板名称")

    cx_m = um_to_m(center_x_um, "扫描中心 X")
    cy_m = um_to_m(center_y_um, "扫描中心 Y")
    z_m = um_to_m(z_um, "导航焦面 Z")
    w_m = um_to_m(width_um, "扫描区域宽度")
    h_m = um_to_m(height_um, "扫描区域高度")
    if w_m <= 0 or h_m <= 0:
        raise ValueError("扫描区域宽度与高度必须大于 0 µm")

    t_start = monotonic()
    timings = {}

    # 1. Pre-Load hardware snapshot + Load
    before_hw = _snapshot_hardware_state(device)
    t0 = monotonic()
    if hasattr(device, "require_xy_ready"):
        device.require_xy_ready()
    orig_id = str(_load_experiment_id(device, exp_name, timeout) or "").strip()
    timings["load_s"] = round(monotonic() - t0, 4)
    if not orig_id:
        raise TileCapabilityError("ExperimentService.Load 未返回有效原始实验 ID")
    after_hw = _snapshot_hardware_state(device)
    hw_changes = _diff_hardware_state(before_hw, after_hw)

    # 2. Check IsTilesExperiment (read-only)
    t0 = monotonic()
    used_service, is_tiles_reply = _call_tiles_rpc(
        device, "IsTilesExperiment", {"experiment_id": orig_id}, timeout=timeout
    )
    timings["is_tiles_s"] = round(monotonic() - t0, 4)
    is_tiles = bool(getattr(is_tiles_reply, "is_tiles_experiment", False))
    if not is_tiles:
        raise TileCapabilityError(
            f"ZEN 实验「{exp_name}」未启用 Tiles 维度（IsTilesExperiment=False）。"
            "请在 ZEN 中开启 Tiles 维度（TileMode，并预设至少一个 Tile Region）后重试。"
        )

    # 3. Clone (MUST produce a distinct, non-empty cloned ID)
    t0 = monotonic()
    cloned_id = str(_clone_experiment_id(device, orig_id, timeout) or "").strip()
    timings["clone_s"] = round(monotonic() - t0, 4)
    if not cloned_id or cloned_id == orig_id:
        raise TileCapabilityError(
            "ExperimentService.Clone 未返回独立有效的克隆实验 ID；"
            "绝对禁止直接修改原始实验，已中止准备流程。"
        )

    # 4. Clear ONLY the cloned experiment
    t0 = monotonic()
    _call_tiles_rpc(device, "Clear", {"experiment_id": cloned_id}, timeout=timeout)
    timings["clear_s"] = round(monotonic() - t0, 4)

    # 5. AddRectangleTileRegion ONLY on the cloned experiment (strictly metres)
    t0 = monotonic()
    used_service, _ = _call_tiles_rpc(
        device,
        "AddRectangleTileRegion",
        {
            "experiment_id": cloned_id,
            "center_x": cx_m,
            "center_y": cy_m,
            "width": w_m,
            "height": h_m,
            "z": z_m,
        },
        timeout=timeout,
    )
    timings["tile_region_config_s"] = round(monotonic() - t0, 4)

    # 6. Best-effort Export metadata (read-only)
    t0 = monotonic()
    xml_text = _export_experiment_xml(device, cloned_id, timeout)
    timings["export_s"] = round(monotonic() - t0, 4)
    timings["total_prepare_s"] = round(monotonic() - t_start, 4)

    warnings = []
    if hw_changes:
        warnings.append(
            "警告：Load 实验后检测到设备状态变化：" + "；".join(hw_changes)
        )
    if isinstance(xml_text, str) and "CarrierMode" in xml_text:
        warnings.append(
            "提示：实验 XML 提及 CarrierMode；蔡司官方示例注明 AddRectangleTileRegion 仅适用于 TileMode，请现场核实。"
        )

    return {
        "kind": "tile_scan_prepared",
        "state": "prepared_only",
        "recorded_at": utc_now(),
        "simulated": bool(getattr(device, "simulated_tile_device", False))
        or "Simulated" in type(device).__name__,
        "device_id": id(device),
        "tiles_service_used": used_service,
        "original_experiment_name": exp_name,
        "original_experiment_id": orig_id,
        "cloned_experiment_id": cloned_id,
        "is_tiles_experiment": True,
        "saved_permanently": False,
        "scan_started": False,
        "region_um": {
            "center_x_um": float(center_x_um),
            "center_y_um": float(center_y_um),
            "z_um": float(z_um),
            "width_um": float(width_um),
            "height_um": float(height_um),
        },
        "region_m": {
            "center_x": cx_m,
            "center_y": cy_m,
            "z": z_m,
            "width": w_m,
            "height": h_m,
        },
        "hardware_before_load": before_hw,
        "hardware_after_load": after_hw,
        "hardware_changed_on_load": bool(hw_changes),
        "hardware_changes": hw_changes,
        "exported_xml_excerpt": xml_text[:2000] if isinstance(xml_text, str) else None,
        "timings_s": timings,
        "warnings": warnings,
        "limitations": [
            "仅完成克隆实验准备，尚未启动实际扫描",
            "官方示例提示：模板须预含 Tile Region 且处于 TileMode（非 CarrierMode）",
            "参数配置成功不代表实际扫描或图块数据回传已通过验证",
        ],
    }
