"""Read-only completion evidence for successful hardware single-step commands."""

from math import isfinite, hypot
from time import monotonic
from threading import Event
from . import Motion


def verify_completion(device, operation, parameters, timeout_s, stop, *, evidence=None):
    deadline = monotonic() + timeout_s
    waiter = stop or Event()
    previous = None
    stable = 0
    observations = {} if evidence is None else evidence
    exp = parameters.get("experiment_id") or getattr(device, "_experiment_id", None)
    needs_status = operation in ("load_experiment", "af", "snap", "run_experiment") or (operation=="readiness" and bool(exp))

    had_timeout = hasattr(device, "_timeout")
    old_timeout = getattr(device, "_timeout", None)

    def read(call, *args):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("动作完成读回超时")
        if waiter.is_set():
            raise InterruptedError("停止后完成状态尚未确认")
        device._timeout = min(timeout_s, remaining)
        value = call(*args)
        if monotonic() > deadline:
            raise TimeoutError("动作完成读回超时")
        return value

    try:
        while True:
            if stop is not None and stop.is_set():
                raise InterruptedError("停止后完成状态尚未确认")
            if monotonic() >= deadline:
                raise TimeoutError("动作完成读回超时")
            # These are reads only. Never resend the original action.
            z = read(device.read_z)
            if not isfinite(z):
                raise ValueError("Z 读回无效")
            xy = None
            if getattr(device, "xy_enabled", True):
                state = read(device.motion_state)
                if state not in (Motion.IDLE, Motion.MOVING):
                    raise ValueError(getattr(device, "xy_block_reason", "") or "XY 状态未知")
                if state is not Motion.IDLE:
                    stable = 0
                    waiter.wait(0.02)
                    continue
                xy = read(device.read_xy)
                if not all(isfinite(v) for v in xy):
                    raise ValueError("XY 读回无效")
            idle = True
            if needs_status:
                if not exp:
                    raise ValueError("缺少用于确认采集结束的实验 ID")
                try:
                    reply = read(
                        device.call_hardware_operation,
                        "experiment_status",
                        {"experiment_id": exp},
                    )
                except Exception as err:
                    code = getattr(err, "status", None)
                    if code is None and callable(getattr(err, "code", None)):
                        try:
                            code = err.code()
                        except Exception:
                            code = None
                    code_name = getattr(code, "name", "")
                    if operation in ("load_experiment", "readiness") and code_name in ("INVALID_ARGUMENT", "NOT_FOUND"):
                        # ZEN 3.14 returns INVALID_ARGUMENT for GetStatus on a freshly Load-ed
                        # (not yet run) or disposed experiment ID.
                        if operation == "readiness" and getattr(device, "_experiment_id", None) == exp:
                            device._experiment_id = None
                        observations["experiment_status"] = {
                            "unavailable_before_run": operation == "load_experiment",
                            "stale_id_cleared": operation == "readiness",
                            "code": code_name,
                        }
                        reply = None
                    else:
                        raise
                if reply is not None:
                    status = reply.get("status", reply)
                    if (
                        type(status.get("is_experiment_running")) is not bool
                        or type(status.get("is_acquisition_running")) is not bool
                    ):
                        raise ValueError("实验状态未明确提供运行标志")
                    idle = (
                        not status["is_experiment_running"]
                        and not status["is_acquisition_running"]
                    )
                    observations["experiment_status"] = status
            target_ok = True
            if operation == "move_z":
                target_ok = abs(z - parameters["z_um"] * 1e-6) <= 0.5e-6
            if operation == "move_xy":
                from .positioning import xy_deviation
                if xy is None:
                    raise ValueError("缺少 XY 到位反馈")
                deviation = xy_deviation((parameters["x_um"], parameters["y_um"]), xy)
                observations["xy_deviation"] = deviation
                target_ok = deviation["within_tolerance"]
            unchanged = (
                previous is not None
                and abs(z - previous[1]) <= 0.5e-6
                and (
                    xy is None
                    or hypot(xy[0] - previous[0][0], xy[1] - previous[0][1]) <= 1e-6
                )
            )
            stable = stable + 1 if idle and target_ok and unchanged else 0
            previous = (xy, z)
            if stable >= 2:
                return {
                    **observations,
                    "verified": True,
                    "source": "read_only_completion",
                    "xy_feedback_mode": getattr(device, "xy_feedback_mode", "standard"),
                    "xy_m": xy,
                    "z_m": z,
                    "samples": 3,
                    "note": "确认目标/稳定读回及所需实验空闲状态；不等于锁定转盘或图像有效性判定",
                }
            poll_s = 0.10 if getattr(device, "position_stability_compat", False) else 0.02
            waiter.wait(poll_s)
    finally:
        if had_timeout:
            device._timeout = old_timeout
        elif hasattr(device, "_timeout"):
            del device._timeout
