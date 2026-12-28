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


def state_payload(raw, response_type):
    reply = response_type.FromString(raw)
    return {**enum_details(reply), 'raw_wire_len':len(raw), 'raw_wire_hex':raw[:64].hex(),
            'populated_fields':[field.name for field,_ in reply.ListFields()]}


def stage_schema(channel, timeout):
    from .reflection import file_descriptor_protos
    deadline = monotonic()+timeout
    result = {}
    for name in ('StageState','StageMotionState'):
        left = deadline-monotonic()
        if left<=0:
            raise TimeoutError('反射查询超时')
        files=file_descriptor_protos(channel,'zen_api.hardware.v1.'+name,left)
        for file in files:
            if file.package=='zen_api.hardware.v1':
                for enum in file.enum_type:
                    if enum.name==name:
                        result[name]={v.name:v.number for v in enum.value}
        if not result.get(name):
            raise RuntimeError('反射未提供 '+name)
    return result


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
            if method in ('GetStageMotionState','GetStageState') and hasattr(device._channel,'unary_unary'):
                call = device._channel.unary_unary('/zen_api.hardware.v1.StageService/'+method,
                    request_serializer=lambda r:r.SerializeToString(), response_deserializer=lambda b:b)
                raw = device._rpc(name, call, request, timeout=remaining())
                cls = getattr(stage,service+method+'Response')
                checks[key] = {**state_payload(raw,cls), 'response':as_dict(cls.FromString(raw))}
                return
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
        if hasattr(device._channel,'stream_stream'):
            try:
                result['server_enums'] = stage_schema(device._channel,remaining())
            except (grpc.RpcError,RuntimeError,ImportError,TimeoutError) as exc:
                result['reflection_error'] = type(exc).__name__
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
    speed = checks.get('SimpleStageService.GetSpeed', {})
    err = speed.get('error', {})
    if (err.get('code') == 'FAILED_PRECONDITION'
            and err.get('server_detail') == 'This parameter is not supported by the device.'):
        result['speed_unsupported'] = True
    result["partial"] = bool(result.get("incomplete") or any("error" in c and not
                             (c is speed and result.get('speed_unsupported')) for c in checks.values())
                             or result.get("stream_status") not in ("END", "LIMIT", "DEADLINE_EXCEEDED"))
    return result
