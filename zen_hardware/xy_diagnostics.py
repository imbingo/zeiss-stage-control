"""Bounded, read-only XY probes. Never grant motion permission."""
from time import monotonic, sleep

import grpc

from .controls import as_dict
from .rpc_diagnostics import diagnostic_from_error


def enum_details(reply):
    value = int(reply.state)
    enum = reply.DESCRIPTOR.fields_by_name["state"].enum_type
    member = enum.values_by_number.get(value)
    return {"raw_state": value, "enum_name": member.name if member else "UNRECOGNIZED"}


def diagnose(device, stop=None):
    if not device.xy_enabled:
        raise ValueError("无 XY 模式不查询载台")
    from zen_api.hardware.v1 import stage_service_pb2 as stage
    from zen_api.hardware.v1 import simple_stage_service_pb2 as simple

    deadline = monotonic() + min(device._timeout, 12)
    result = {"read_only": True, "motion_authorized": False, "checks": {}}
    checks = result["checks"]

    def remaining():
        if stop and stop.is_set():
            raise InterruptedError("已停止后续只读诊断")
        left = deadline - monotonic()
        if left <= 0:
            raise TimeoutError("只读诊断总时限已到")
        return min(left, 1.5)

    def query(method, simple_xy=False, suffix=""):
        service = "SimpleStageService" if simple_xy else "StageService"
        stub, module = (device._xy, simple) if simple_xy else (device._stage, stage)
        name = "zen_api.hardware.v1." + service + "." + method
        key = service + "." + method + suffix
        try:
            request = getattr(module, service + method + "Request")()
            reply = device._rpc(name, getattr(stub, method), request, timeout=remaining())
            checks[key] = {"response": as_dict(reply)}
            if method in ("GetStageMotionState", "GetStageState"):
                checks[key].update(enum_details(reply))
        except grpc.RpcError as exc:
            checks[key] = {"error": diagnostic_from_error(exc) or {"code": exc.code().name}}

    try:
        query("GetStageMotionState")
        query("GetStageState")
        query("GetAvailableStageAxis")
        query("GetStagePosition")
        for index in range(3):
            if index:
                sleep(.1)
            query("GetPosition", True, f"#{index+1}")
        query("GetSpeed", True)
        query("GetAcceleration", True)
        # No event during a short subscription does not prove the stage is idle.
        events = result["motion_events"] = []
        method = "zen_api.hardware.v1.StageService.RegisterOnStageMotionStateChanged"
        stream = None
        try:
            stream = device._stage.RegisterOnStageMotionStateChanged(
                stage.StageServiceRegisterOnStageMotionStateChangedRequest(),
                timeout=min(1.0, remaining()))
            for event in stream:
                remaining()
                events.append(enum_details(event))
                if len(events) == 8:
                    break
            result["stream_status"] = "LIMIT" if len(events) == 8 else "END"
        except grpc.RpcError as exc:
            result["stream_status"] = exc.code().name
        finally:
            if stream is not None:
                stream.cancel()
        device._rpc_record(method, result["stream_status"])
        remaining()
    except TimeoutError:
        result["incomplete"] = "诊断超时，剩余项目未完成"
    result["partial"] = bool(result.get("incomplete") or any("error" in c for c in checks.values())
                             or result.get("stream_status") not in ("END", "LIMIT", "DEADLINE_EXCEEDED"))
    return result
