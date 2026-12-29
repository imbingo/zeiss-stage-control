"""Stage 3 native ZEN Tile Scan multi-tile streaming reception, archival & simulator.

Kept strictly independent from `zen_hardware/mark_gateway.py` so existing
single-frame mark protection rules remain completely untouched.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
import csv
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace

from zen_hardware import Motion
from zen_hardware.tiles_gateway import (
    DEFAULT_EXAMPLE_SPEC,
    EXPERIMENT_SERVICE,
    EXPERIMENT_STREAMING_SERVICE,
    TILES_METHODS,
    TILES_V1_SERVICE,
    TILES_V1BETA_SERVICE,
    TileCapabilityError,
    m_to_um,
)
from zen_records import utc_now, write_json


@dataclass(frozen=True)
class TileFrame:
    tile_index: int
    frame_number: int
    width: int
    height: int
    pixel_type: int
    raw_data: bytes
    scale_x_m: float | None
    scale_y_m: float | None
    x_m: float | None
    y_m: float | None
    z_m: float | None
    experiment_id: str
    channel: int = 0
    z_index: int = 0
    t_index: int = 0
    s_index: int = 0
    h_index: int = 0
    is_partial: bool = False
    arrival_s: float = 0.0
    xy_valid: bool = False
    calibration_valid: bool = False
    anomalies: tuple = ()

    def to_array(self):
        import numpy as np

        formats = {1: ("u1", 1), 2: ("<u2", 1), 4: ("u1", 3), 5: ("<u2", 3)}
        if self.pixel_type not in formats:
            raise ValueError(f"不支持的像素类型 {self.pixel_type}")
        dtype, channels = formats[self.pixel_type]
        expected = self.width * self.height * np.dtype(dtype).itemsize * channels
        if len(self.raw_data) != expected:
            raise ValueError(
                f"像素字节数不匹配：收到 {len(self.raw_data)}，预期 {expected}"
            )
        shape = (
            (self.height, self.width)
            if channels == 1
            else (self.height, self.width, channels)
        )
        arr = np.frombuffer(self.raw_data, dtype=dtype).reshape(shape)
        return np.ascontiguousarray(arr if channels == 1 else arr[..., ::-1])

    def bit_depth_label(self) -> str:
        return {1: "8-bit Gray", 2: "16-bit Gray", 4: "24-bit RGB", 5: "48-bit RGB"}.get(
            self.pixel_type, f"type={self.pixel_type}"
        )


def _write_tile_tiff(path: Path, tile: TileFrame, metadata: dict):
    """Write lossless raw bit-depth TIFF without irreversible normalization."""
    import tifffile

    if path.exists():
        raise FileExistsError(f"目标文件已存在，拒绝覆盖：{path}")
    arr = tile.to_array()
    tmp = path.with_suffix(".tif.tmp")
    created = False
    try:
        with tmp.open("xb") as fh:
            created = True
            tifffile.imwrite(
                fh,
                arr,
                photometric="rgb" if arr.ndim == 3 else "minisblack",
                compression=None,
                metadata=None,
                description=json.dumps(metadata, ensure_ascii=False, allow_nan=False),
            )
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
    except BaseException:
        if created:
            tmp.unlink(missing_ok=True)
        raise


def _check_writable_dir(target: Path):
    if not str(target).strip() or not target.is_absolute():
        raise ValueError(f"输出目录必须为绝对路径：{target}")
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if not probe.exists() or not probe.is_dir() or not os.access(probe, os.W_OK):
        raise ValueError(f"输出目录不可写：{target}")


def _extract_stage_coord(stage, name):
    if stage is None:
        return None
    if hasattr(stage, "HasField"):
        try:
            if not stage.HasField(name):
                return None
            val = getattr(stage, name).value
        except Exception:
            return None
    else:
        raw = getattr(stage, name, None)
        if raw is None:
            return None
        val = getattr(raw, "value", raw)
    try:
        v = float(val)
        return v if isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _parse_stream_frame(msg, arrival_s: float) -> TileFrame:
    p = msg.pixel_data
    f = msg.frame_position
    stage = getattr(msg, "frame_stage_position", None)
    scaling = getattr(msg, "scaling", None)
    fw = int(msg.frame_size.width)
    fh = int(msg.frame_size.height)
    pw = int(p.size.width)
    ph = int(p.size.height)
    sx = int(p.start_position.x)
    sy = int(p.start_position.y)
    is_partial = bool(sx != 0 or sy != 0 or (pw, ph) != (fw, fh))

    x_m = _extract_stage_coord(stage, "x")
    y_m = _extract_stage_coord(stage, "y")
    z_m = _extract_stage_coord(stage, "z")
    xy_valid = x_m is not None and y_m is not None

    sc_x = getattr(scaling, "x", None) if scaling is not None else None
    sc_y = getattr(scaling, "y", None) if scaling is not None else None
    try:
        sc_x = float(sc_x) if sc_x is not None and isfinite(float(sc_x)) and float(sc_x) > 0 else None
        sc_y = float(sc_y) if sc_y is not None and isfinite(float(sc_y)) and float(sc_y) > 0 else None
    except (TypeError, ValueError):
        sc_x = sc_y = None
    cal_valid = sc_x is not None and sc_y is not None

    anomalies = []
    if is_partial:
        anomalies.append("partial_frame")
    if not xy_valid:
        anomalies.append("missing_xy")
    if z_m is None:
        anomalies.append("missing_z")
    if not cal_valid:
        anomalies.append("invalid_calibration")
    if int(f.c) != 0 or int(f.t) != 0 or int(f.z) != 0:
        anomalies.append(f"extra_dim(c={f.c},z={f.z},t={f.t})")

    return TileFrame(
        tile_index=int(f.m),
        frame_number=int(getattr(msg, "frame_number", 0)),
        width=pw if is_partial else fw,
        height=ph if is_partial else fh,
        pixel_type=int(p.pixel_type),
        raw_data=bytes(p.raw_data),
        scale_x_m=sc_x,
        scale_y_m=sc_y,
        x_m=x_m,
        y_m=y_m,
        z_m=z_m,
        experiment_id=str(getattr(msg, "experiment_id", "")),
        channel=int(f.c),
        z_index=int(f.z),
        t_index=int(f.t),
        s_index=int(f.s),
        h_index=int(f.h),
        is_partial=is_partial,
        arrival_s=arrival_s,
        xy_valid=xy_valid,
        calibration_valid=cal_valid,
        anomalies=tuple(anomalies),
    )


def _get_image_output_path(device, timeout=5.0):
    if hasattr(device, "tile_get_image_output_path"):
        try:
            return device.tile_get_image_output_path(timeout=timeout)
        except Exception:
            return None
    try:
        from zen_api.acquisition.v1beta.experiment_service_pb2 import (
            ExperimentServiceGetImageOutputPathRequest,
        )

        reply = device._rpc(
            f"{EXPERIMENT_SERVICE}.GetImageOutputPath",
            device._experiments.GetImageOutputPath,
            ExperimentServiceGetImageOutputPathRequest(),
            timeout=timeout,
        )
        return getattr(reply, "image_output_path", None)
    except Exception:
        return None


def _open_tile_stream(device, experiment_id, timeout_s):
    if hasattr(device, "tile_monitor_experiment"):
        return device.tile_monitor_experiment(experiment_id, timeout=timeout_s)
    from google.protobuf.wrappers_pb2 import Int32Value
    from zen_api.acquisition.v1beta.experiment_streaming_service_pb2 import (
        ExperimentStreamingServiceMonitorExperimentRequest,
    )

    stub = device._mark_stub(
        "zen_api.acquisition.v1beta.experiment_streaming_service_pb2_grpc",
        "ExperimentStreamingServiceStub",
    )
    return stub.MonitorExperiment(
        ExperimentStreamingServiceMonitorExperimentRequest(
            experiment_id=experiment_id,
            channel_index=Int32Value(value=0),
            enable_raw_data=False,
        ),
        timeout=timeout_s,
    )


def _start_tile_run_future(device, experiment_id, output_name, timeout_s):
    if hasattr(device, "tile_run_experiment_future"):
        return device.tile_run_experiment_future(
            experiment_id, output_name, timeout=timeout_s
        )
    from zen_api.acquisition.v1beta.experiment_service_pb2 import (
        ExperimentServiceRunExperimentRequest,
    )

    return device._experiments.RunExperiment.future(
        ExperimentServiceRunExperimentRequest(
            experiment_id=experiment_id, output_name=output_name
        ),
        timeout=timeout_s,
    )


def _get_experiment_status(device, experiment_id, timeout_s):
    if hasattr(device, "tile_get_status"):
        return device.tile_get_status(experiment_id, timeout=timeout_s)
    from zen_api.acquisition.v1beta.experiment_service_pb2 import (
        ExperimentServiceGetStatusRequest,
    )

    reply = device._rpc(
        f"{EXPERIMENT_SERVICE}.GetStatus",
        device._experiments.GetStatus,
        ExperimentServiceGetStatusRequest(experiment_id=experiment_id),
        timeout=timeout_s,
    )
    return reply.status


def _stop_experiment(device, experiment_id, timeout_s):
    if hasattr(device, "tile_stop_experiment"):
        return device.tile_stop_experiment(experiment_id, timeout=timeout_s)
    from zen_api.acquisition.v1beta.experiment_service_pb2 import (
        ExperimentServiceStopRequest,
    )

    return device._rpc(
        f"{EXPERIMENT_SERVICE}.Stop",
        device._experiments.Stop,
        ExperimentServiceStopRequest(experiment_id=experiment_id),
        timeout=timeout_s,
    )


def run_tile_scan_trial(
    device,
    prepared: dict,
    *,
    output_dir: str | Path,
    output_name: str = "TileScan_Trial",
    timeout_s: float = 120.0,
    stop_event: Event | None = None,
    recovery_locked: bool = False,
    safety_confirmed: bool = False,
    expected_tiles: int | None = None,
    max_region_um: float = 10000.0,
) -> dict:
    """Stage 3: Execute small-region native ZEN Tile Scan via RunExperiment + MonitorExperiment.

    Strictly forbids:
    - Running without motorized XY
    - Running under Recovery Lock or without explicit safety confirmation
    - Falling back to RunSnap or workstation point-by-point scan
    - Reporting complete success when tiles are missing, duplicated, partial,
      composite-only, uncalibrated, missing XY, stream-interrupted, or unsaved
    """
    t_total_start = monotonic()
    stop = stop_event if stop_event is not None else Event()

    if device is None or not getattr(device, "connected", True):
        raise TileCapabilityError("设备未连接，无法执行小区域 Tile Scan")
    if recovery_locked:
        raise TileCapabilityError("设备处于 Recovery Lock 状态，禁止执行 Tile Scan")
    if not getattr(device, "xy_enabled", False):
        raise TileCapabilityError(
            "当前设备无电动 XY（或处于仅 Z 模式），允许只读接口检测，但禁止启动实际 Tile Scan"
        )
    if not safety_confirmed:
        raise ValueError(
            "ZEN 原生 Tile Scan 会在内部直接调度载台运动（不受工作站逐点安全 Z 覆盖），必须先确认运动包络与夹具间隙安全"
        )
    if not isinstance(prepared, dict) or prepared.get("kind") != "tile_scan_prepared":
        raise ValueError("请先完成阶段②「实验准备」，获取有效的克隆实验 ID")
    if prepared.get("device_id") is not None and prepared["device_id"] != id(device):
        raise ValueError("设备会话已更换，原克隆实验 ID 已失效，请重新执行阶段②实验准备")
    if not prepared.get("is_tiles_experiment"):
        raise TileCapabilityError("已准备的实验未启用 Tiles 维度，禁止启动")

    orig_id = str(prepared.get("original_experiment_id") or "")
    cloned_id = str(prepared.get("cloned_experiment_id") or "")
    if not cloned_id or cloned_id == orig_id:
        raise TileCapabilityError("克隆实验 ID 无效或与原实验相同，已阻止启动")

    reg = prepared.get("region_um") or {}
    if float(reg.get("width_um", 0)) > max_region_um or float(reg.get("height_um", 0)) > max_region_um:
        raise ValueError(
            f"首次小区域验证限制扫描尺寸不超过 {max_region_um:g}×{max_region_um:g} µm（约 2×2 视野），暂不允许直接执行 30×30 mm 整片扫描"
        )

    motion = device.motion_state()
    if motion is not Motion.IDLE:
        raise TileCapabilityError(f"XY 载台当前非空闲（{motion}），禁止启动 Tile Scan")

    out_root = Path(output_dir).expanduser()
    _check_writable_dir(out_root)
    if not isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("扫描超时必须大于 0 s")

    timings = dict(prepared.get("timings_s") or {})
    simulated = bool(getattr(device, "simulated_tile_device", False)) or (
        "Simulated" in type(device).__name__
    )

    # 1. Subscribe MonitorExperiment BEFORE RunExperiment to avoid start/stream race
    t_sub0 = monotonic()
    stream = _open_tile_stream(device, cloned_id, timeout_s)
    messages = Queue(maxsize=64)
    closing = Event()
    ready = Event()

    def _enqueue(item):
        while not closing.is_set():
            try:
                messages.put(item, timeout=0.05)
                return
            except Full:
                pass

    def _receive():
        ready.set()
        try:
            for reply in stream:
                fd = getattr(reply, "frame_data", reply)
                _enqueue(("frame", fd, monotonic()))
        except Exception as exc:
            if not closing.is_set():
                _enqueue(("error", exc, monotonic()))

    reader = Thread(target=_receive, daemon=True)
    reader.start()
    ready.wait(timeout=5.0)
    timings["stream_subscribe_s"] = round(monotonic() - t_sub0, 4)

    received_tiles: list[TileFrame] = []
    ignored_foreign_frames = 0
    stream_error = None
    run_error = None
    stop_requested = False
    end_status_dict = None
    completion_state = "unknown"
    requires_recovery = False
    future = None
    run_rpc_done = False
    t_run_start = monotonic()
    deadline = t_run_start + timeout_s
    first_frame_s = None
    tile_arrival_times: list[float] = []

    try:
        if stop.is_set():
            stop_requested = True
            completion_state = "stopped_before_start"
        else:
            from uuid import uuid4

            effective_output_name = (
                f"TileScan_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:6]}"
                if not output_name or output_name == "TileScan_Trial"
                else str(output_name)
            )
            future = _start_tile_run_future(device, cloned_id, effective_output_name, timeout_s)
            while True:
                if stop.is_set() and not stop_requested:
                    stop_requested = True
                    try:
                        _stop_experiment(device, cloned_id, min(5.0, timeout_s))
                    except Exception:
                        pass
                    completion_state = "stopped"
                    requires_recovery = True
                    break

                if monotonic() >= deadline:
                    completion_state = "timeout"
                    run_error = "Tile Scan 执行或图块接收超时；RPC 超时不等于实验或载台已停止"
                    requires_recovery = True
                    try:
                        _stop_experiment(device, cloned_id, 5.0)
                    except Exception:
                        pass
                    break

                # Drain available stream messages
                drained = False
                while True:
                    try:
                        kind, payload, ts = messages.get_nowait()
                    except Empty:
                        break
                    drained = True
                    if kind == "error":
                        stream_error = str(payload)
                    elif kind == "frame":
                        eid = str(getattr(payload, "experiment_id", ""))
                        if eid != cloned_id:
                            ignored_foreign_frames += 1
                            continue
                        rel_t = round(ts - t_run_start, 4)
                        if first_frame_s is None:
                            first_frame_s = rel_t
                        tile_arrival_times.append(rel_t)
                        received_tiles.append(_parse_stream_frame(payload, rel_t))

                if future is not None and future.done() and not run_rpc_done:
                    run_rpc_done = True
                    timings["run_experiment_rpc_s"] = round(
                        monotonic() - t_run_start, 4
                    )
                    try:
                        future.result()
                    except Exception as exc:
                        run_error = str(exc)
                        completion_state = "rpc_failed"
                        requires_recovery = True
                        break

                if run_rpc_done:
                    # Never finish merely because first frame arrived; always verify GetStatus!
                    try:
                        st = _get_experiment_status(
                            device, cloned_id, min(5.0, max(0.5, deadline - monotonic()))
                        )
                        end_status_dict = {
                            "is_experiment_running": bool(getattr(st, "is_experiment_running", False)),
                            "is_acquisition_running": bool(getattr(st, "is_acquisition_running", False)),
                            "images_count": int(getattr(st, "images_count", 0)),
                            "channels_count": int(getattr(st, "channels_count", 0)),
                            "zstack_slices_count": int(getattr(st, "zstack_slices_count", 0)),
                            "time_points_count": int(getattr(st, "time_points_count", 0)),
                            "scenes_count": int(getattr(st, "scenes_count", 0)),
                            "tiles_count": int(getattr(st, "tiles_count", 0)),
                            "cumulated_tiles_count": int(getattr(st, "cumulated_tiles_count", 0)),
                        }
                        if (
                            not end_status_dict["is_experiment_running"]
                            and not end_status_dict["is_acquisition_running"]
                        ):
                            # Drain one last time for trailing frames
                            stop.wait(0.05)
                            while True:
                                try:
                                    kind, payload, ts = messages.get_nowait()
                                except Empty:
                                    break
                                if kind == "error":
                                    stream_error = str(payload)
                                elif kind == "frame":
                                    eid = str(getattr(payload, "experiment_id", ""))
                                    if eid != cloned_id:
                                        ignored_foreign_frames += 1
                                        continue
                                    rel_t = round(ts - t_run_start, 4)
                                    if first_frame_s is None:
                                        first_frame_s = rel_t
                                    tile_arrival_times.append(rel_t)
                                    received_tiles.append(
                                        _parse_stream_frame(payload, rel_t)
                                    )
                            completion_state = "finished"
                            break
                    except Exception as exc:
                        run_error = f"GetStatus 核验失败：{exc}"
                        completion_state = "unknown_end_status"
                        requires_recovery = True
                        break

                if stream_error and not run_rpc_done:
                    # Stream dropped mid-acquisition; never report complete success
                    completion_state = "stream_interrupted"
                    requires_recovery = True
                    try:
                        _stop_experiment(device, cloned_id, 5.0)
                    except Exception:
                        pass
                    break

                if not drained:
                    stop.wait(0.02)
    finally:
        closing.set()
        if hasattr(stream, "cancel"):
            try:
                stream.cancel()
            except Exception:
                pass
        reader.join(timeout=1.5)

    timings["first_frame_s"] = first_frame_s
    timings["tile_arrival_times_s"] = tile_arrival_times
    if len(tile_arrival_times) >= 2:
        intervals = [
            b - a for a, b in zip(tile_arrival_times[:-1], tile_arrival_times[1:])
        ]
        timings["mean_tile_interval_s"] = round(sum(intervals) / len(intervals), 4)
    else:
        timings["mean_tile_interval_s"] = None
    timings["actual_experiment_s"] = round(monotonic() - t_run_start, 4)

    zen_output_path = _get_image_output_path(device)

    # Analyze tile stream integrity
    m_counts = Counter(t.tile_index for t in received_tiles)
    duplicate_indices = sorted(m for m, c in m_counts.items() if c > 1)
    unique_m = sorted(m_counts.keys())
    reported_tiles_count = (
        max(
            end_status_dict.get("tiles_count", 0),
            end_status_dict.get("cumulated_tiles_count", 0),
        )
        if end_status_dict
        else None
    )
    target_count = expected_tiles or (reported_tiles_count if reported_tiles_count else None)
    missing_indices = []
    if target_count and target_count > 1:
        missing_indices = [i for i in range(target_count) if i not in m_counts]

    single_composite_suspected = bool(
        len(received_tiles) == 1
        and (
            (reported_tiles_count is not None and reported_tiles_count > 1)
            or (expected_tiles is not None and expected_tiles > 1)
        )
    )
    out_of_order = bool(
        len(received_tiles) >= 2
        and [t.tile_index for t in received_tiles] != sorted(t.tile_index for t in received_tiles)
    )
    partial_count = sum(1 for t in received_tiles if t.is_partial)
    missing_xy_count = sum(1 for t in received_tiles if not t.xy_valid)
    invalid_cal_count = sum(1 for t in received_tiles if not t.calibration_valid)

    issues = []
    if run_error:
        issues.append(run_error)
    if stream_error:
        issues.append(f"图像流异常中断：{stream_error}")
        requires_recovery = True
    if stop_requested:
        issues.append("用户已请求停止；软件停止不等于硬件急停，请单独核验设备物理停止状态")
    if ignored_foreign_frames:
        issues.append(f"已过滤 {ignored_foreign_frames} 帧非本次克隆实验 ID 的历史/串扰图像")
    if single_composite_suspected:
        issues.append(
            f"仅收到 1 张图像（状态/预期为 {target_count} 个图块），疑似返回了单张合成图或未逐图块回传"
        )
    if missing_indices:
        issues.append(f"缺少图块索引：{missing_indices}")
    if duplicate_indices:
        issues.append(f"存在重复图块索引：{duplicate_indices}（已使用独立文件名防覆盖）")
    if partial_count:
        issues.append(f"收到 {partial_count} 帧部分帧（partial frame），不满足完整图块要求")
    if missing_xy_count:
        issues.append(f"{missing_xy_count} 个图块缺少有效 XY 坐标（禁止用图块编号 m 替代坐标）")
    if invalid_cal_count:
        issues.append(f"{invalid_cal_count} 个图块缺少有效像素标定（scaling）")
    if completion_state != "finished":
        issues.append(f"实验结束状态未正常确认：{completion_state}")
    if not received_tiles:
        issues.append("未收到任何属于本次克隆实验的图块图像")

    # Export to TileScan_Test_<timestamp>/
    t_disk0 = monotonic()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = out_root / f"TileScan_Test_{stamp}"
    suffix = 1
    while run_dir.exists():
        run_dir = out_root / f"TileScan_Test_{stamp}_{suffix}"
        suffix += 1

    tile_records = []
    file_save_errors = []
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
        used_names = Counter()
        for seq_idx, tile in enumerate(received_tiles):
            base_id = f"M{tile.tile_index:03d}"
            used_names[base_id] += 1
            if used_names[base_id] == 1:
                tile_id = base_id
                filename = f"{base_id}.tif"
            else:
                tile_id = f"{base_id}_dup{used_names[base_id] - 1}"
                filename = f"{tile_id}.tif"

            status_txt = "完成" if not tile.anomalies else "异常:" + ",".join(tile.anomalies)
            if used_names[base_id] > 1:
                status_txt = "重复图块" + (f"({status_txt})" if tile.anomalies else "")

            tif_path = run_dir / filename
            saved_ok = False
            try:
                _write_tile_tiff(
                    tif_path,
                    tile,
                    {
                        "tile_id": tile_id,
                        "tile_index_m": tile.tile_index,
                        "sequence_received": seq_idx,
                        "experiment_id": tile.experiment_id,
                        "x_um": m_to_um(tile.x_m),
                        "y_um": m_to_um(tile.y_m),
                        "z_um": m_to_um(tile.z_m),
                        "scale_x_m": tile.scale_x_m,
                        "scale_y_m": tile.scale_y_m,
                        "bit_depth": tile.bit_depth_label(),
                        "is_partial": tile.is_partial,
                        "anomalies": list(tile.anomalies),
                        "simulated": simulated,
                    },
                )
                saved_ok = True
            except Exception as exc:
                file_save_errors.append(f"{filename} 保存失败：{exc}")
                status_txt = "保存失败"

            tile_records.append(
                {
                    "tile_id": tile_id,
                    "m_index": tile.tile_index,
                    "sequence_received": seq_idx,
                    "frame_number": tile.frame_number,
                    "x_um": m_to_um(tile.x_m),
                    "y_um": m_to_um(tile.y_m),
                    "z_um": m_to_um(tile.z_m),
                    "scale_x_um": m_to_um(tile.scale_x_m),
                    "scale_y_um": m_to_um(tile.scale_y_m),
                    "width": tile.width,
                    "height": tile.height,
                    "pixel_type": tile.pixel_type,
                    "bit_depth": tile.bit_depth_label(),
                    "is_partial": tile.is_partial,
                    "arrival_s": tile.arrival_s,
                    "anomalies": list(tile.anomalies),
                    "status": status_txt,
                    "filename": filename if saved_ok else "",
                    "path": str(tif_path) if saved_ok else "",
                }
            )

        # Write tiles.csv
        csv_path = run_dir / "tiles.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "tile_id",
                    "m_index",
                    "frame_number",
                    "x_um",
                    "y_um",
                    "z_um",
                    "width",
                    "height",
                    "bit_depth",
                    "scale_x_um",
                    "scale_y_um",
                    "arrival_s",
                    "status",
                    "filename",
                    "anomalies",
                ]
            )
            for row in tile_records:
                writer.writerow(
                    [
                        row["tile_id"],
                        row["m_index"],
                        row["frame_number"],
                        "" if row["x_um"] is None else f"{row['x_um']:.3f}",
                        "" if row["y_um"] is None else f"{row['y_um']:.3f}",
                        "" if row["z_um"] is None else f"{row['z_um']:.3f}",
                        row["width"],
                        row["height"],
                        row["bit_depth"],
                        "" if row["scale_x_um"] is None else f"{row['scale_x_um']:.4f}",
                        "" if row["scale_y_um"] is None else f"{row['scale_y_um']:.4f}",
                        row["arrival_s"],
                        row["status"],
                        row["filename"],
                        ";".join(row["anomalies"]),
                    ]
                )
            fh.flush()
            os.fsync(fh.fileno())

        # Write rpc_log.txt
        rpc_trace = device.rpc_trace() if hasattr(device, "rpc_trace") else []
        rpc_log_path = run_dir / "rpc_log.txt"
        with rpc_log_path.open("w", encoding="utf-8") as fh:
            for item in rpc_trace:
                fh.write(
                    f"{item.get('at', '')}\t{item.get('method', '')}\t{item.get('code', '')}\n"
                )
            fh.flush()
            os.fsync(fh.fileno())

        # Write experiment_metadata.json
        write_json(
            run_dir / "experiment_metadata.json",
            {
                "original_experiment_name": prepared.get("original_experiment_name"),
                "original_experiment_id": orig_id,
                "cloned_experiment_id": cloned_id,
                "tiles_service_used": prepared.get("tiles_service_used"),
                "region_um": prepared.get("region_um"),
                "region_m": prepared.get("region_m"),
                "hardware_before_load": prepared.get("hardware_before_load"),
                "hardware_after_load": prepared.get("hardware_after_load"),
                "hardware_changes": prepared.get("hardware_changes"),
                "zen_image_output_path": zen_output_path,
                "end_status": end_status_dict,
                "exported_xml_excerpt": prepared.get("exported_xml_excerpt"),
            },
        )
    except Exception as exc:
        file_save_errors.append(f"目录或元数据落盘失败：{exc}")

    timings["disk_save_s"] = round(monotonic() - t_disk0, 4)
    timings["total_test_s"] = round(monotonic() - t_total_start, 4)

    if file_save_errors:
        issues.extend(file_save_errors)

    # Verdict determination — strict honesty!
    if stop_requested:
        verdict = "stopped"
    elif completion_state in ("timeout", "rpc_failed", "stream_interrupted", "unknown_end_status"):
        verdict = "failed" if not received_tiles else "partial"
    elif (
        completion_state == "finished"
        and len(received_tiles) >= 1
        and not missing_indices
        and not duplicate_indices
        and not single_composite_suspected
        and partial_count == 0
        and missing_xy_count == 0
        and invalid_cal_count == 0
        and not file_save_errors
        and stream_error is None
    ):
        verdict = "complete"
    elif received_tiles:
        verdict = "partial"
    else:
        verdict = "unverified"

    # Estimate 30x30 mm duration ONLY when complete with >= 2 valid tiles
    estimate_30x30 = None
    if verdict == "complete" and timings.get("mean_tile_interval_s") is not None:
        est_s = round(
            timings["mean_tile_interval_s"]
            * DEFAULT_EXAMPLE_SPEC["wafer_30x30mm_tiles_estimate"],
            1,
        )
        estimate_30x30 = {
            "assumed_tiles": DEFAULT_EXAMPLE_SPEC["wafer_30x30mm_tiles_estimate"],
            "estimated_total_s": est_s,
            "note": "基于本次小区域实测图块到达平均间隔的估算（含载台移动与流传输开销），不等同于纯激光扫描时间",
        }

    report = {
        "kind": "tile_scan_trial_report",
        "recorded_at": utc_now(),
        "simulated": simulated,
        "data_source": "模拟设备（非现场实机数据）" if simulated else "现场 ZEN Gateway",
        "verdict": verdict,
        "completion_state": completion_state,
        "requires_recovery_verification": requires_recovery,
        "original_experiment_name": prepared.get("original_experiment_name"),
        "original_experiment_id": orig_id,
        "cloned_experiment_id": cloned_id,
        "tiles_service_used": prepared.get("tiles_service_used"),
        "requested_region_um": prepared.get("region_um"),
        "requested_region_m": prepared.get("region_m"),
        "expected_tiles": target_count,
        "expected_tiles_basis": (
            "调用方指定预期"
            if expected_tiles
            else ("ExperimentStatus.tiles_count" if reported_tiles_count else "未知（须核对实际返回）")
        ),
        "received_tiles_count": len(received_tiles),
        "unique_tile_indices": unique_m,
        "missing_tile_indices": missing_indices,
        "duplicate_tile_indices": duplicate_indices,
        "out_of_order_received": out_of_order,
        "ignored_foreign_frames": ignored_foreign_frames,
        "single_composite_suspected": single_composite_suspected,
        "partial_frames_count": partial_count,
        "missing_xy_count": missing_xy_count,
        "invalid_calibration_count": invalid_cal_count,
        "end_status": end_status_dict,
        "zen_image_output_path": zen_output_path,
        "timings_s": timings,
        "estimate_30x30mm": estimate_30x30,
        "issues": issues,
        "file_save_status": "failed" if file_save_errors else "saved",
        "file_save_errors": file_save_errors,
        "output_dir": str(run_dir),
        "tiles": tile_records,
        "rpc_trace": device.rpc_trace() if hasattr(device, "rpc_trace") else [],
    }
    try:
        if run_dir.exists():
            write_json(run_dir / "report.json", report)
    except Exception as exc:
        report["file_save_status"] = "failed"
        report["file_save_errors"].append(f"report.json 保存失败：{exc}")
        if report["verdict"] == "complete":
            report["verdict"] = "partial"
    return report


# =============================================================================
# Independent Mock / Simulated Tile Scan Device (covers all 28 test scenarios)
# =============================================================================


class _SimulatedFuture:
    def __init__(self, fn):
        self._done = Event()
        self._result = None
        self._error = None

        def run():
            try:
                self._result = fn()
            except Exception as exc:
                self._error = exc
            finally:
                self._done.set()

        Thread(target=run, daemon=True).start()

    def done(self):
        return self._done.is_set()

    def result(self):
        self._done.wait()
        if self._error is not None:
            raise self._error
        return self._result

    def cancel(self):
        return True


class _SimulatedStream:
    def __init__(self):
        self._q = Queue()
        self._cancelled = False

    def push(self, item):
        self._q.put(item)

    def close(self):
        self._q.put(StopIteration)

    def cancel(self):
        self._cancelled = True
        self._q.put(StopIteration)

    def __iter__(self):
        return self

    def __next__(self):
        item = self._q.get()
        if item is StopIteration or self._cancelled:
            raise StopIteration
        if isinstance(item, Exception):
            raise item
        return item


class SimulatedTileDevice:
    """Explicitly simulated ZEN Tile Scan device for automated & UI verification.

    Never connects to real hardware. Records exact RPC call counts and enforces
    real protocol semantics for ZEN 3.12 (v1beta) and ZEN 3.14/3.15 (v1).
    """

    simulated_tile_device = True

    def __init__(
        self,
        *,
        api_version: str = "v1beta",
        reflection_enabled: bool = True,
        missing_method: str | None = None,
        xy_enabled: bool = True,
        is_tiles_experiment: bool = True,
        clone_mode: str = "valid",
        load_mutates_hardware: str | None = None,
        tile_scenario: str = "normal_2x2",
        tile_delay_s: float = 0.01,
        zen_version: str = "3.12 (模拟)",
    ):
        self.api_version = api_version  # "v1beta" | "v1" | "none"
        self.reflection_enabled = reflection_enabled
        self.missing_method = missing_method
        self.xy_enabled = xy_enabled
        self.is_tiles_experiment = is_tiles_experiment
        self.clone_mode = clone_mode  # "valid" | "empty_id" | "same_id"
        self.load_mutates_hardware = load_mutates_hardware  # None | "optics" | "position"
        self.tile_scenario = tile_scenario
        self.tile_delay_s = tile_delay_s
        self.reported_zen_version = zen_version

        self.connected = True
        self.xy = (10000e-6, 10000e-6)
        self.z = 1250e-6
        self.optics = (1, 1)
        self._motion = Motion.IDLE
        self._trace = []
        self.call_counts = Counter()
        self.cleared_ids = []
        self.added_regions = []
        self.loaded_names = []
        self.stopped_ids = []
        self._next_id = 1
        self._streams = {}
        self._running = {}
        self._status_counts = {}

    def _rec(self, method, code="OK"):
        self.call_counts[method] += 1
        self._trace.append({"at": utc_now(), "method": method, "code": code})

    def rpc_trace(self):
        return list(self._trace)

    def read_z(self):
        self._rec("FocusService.GetPosition")
        return self.z

    def read_xy(self):
        if not self.xy_enabled:
            raise AssertionError("无电动 XY 设备禁止调用 read_xy")
        self._rec("SimpleStageService.GetPosition")
        return self.xy

    def move_xy(self, x, y):
        self._rec("MoveTo")
        self.xy = (x, y)

    def autofocus(self, timeout_s):
        self._rec("AF")
        return self.z

    def read_optics(self):
        return self.optics

    def motion_state(self):
        if not self.xy_enabled:
            raise AssertionError("无电动 XY 设备禁止调用 motion_state")
        return self._motion

    def tile_reflection_services(self):
        if not self.reflection_enabled:
            return ("不可用（未知）", None)
        services = [EXPERIMENT_SERVICE, EXPERIMENT_STREAMING_SERVICE]
        if self.api_version == "v1beta":
            services.append(TILES_V1BETA_SERVICE)
        elif self.api_version == "v1":
            services.append(TILES_V1_SERVICE)
        return ("可用（模拟反射）", tuple(services))

    def tile_reflection_methods(self, service_name):
        if not self.reflection_enabled:
            return None
        if service_name not in (TILES_V1_SERVICE, TILES_V1BETA_SERVICE):
            return None
        return tuple(m for m in TILES_METHODS if m != self.missing_method)

    def _service_name(self):
        if self.api_version == "v1":
            return TILES_V1_SERVICE
        if self.api_version == "v1beta":
            return TILES_V1BETA_SERVICE
        return None

    def call_tiles_rpc(self, method_name, fields_dict, timeout=10.0):
        import grpc
        from zen_hardware.rpc_diagnostics import GatewayCallError

        svc = self._service_name()
        if svc is None:
            self._rec(f"TilesService.{method_name}", "UNIMPLEMENTED")
            raise GatewayCallError(
                f"{TILES_V1_SERVICE}.{method_name}", grpc.StatusCode.UNIMPLEMENTED
            )
        if method_name == self.missing_method:
            self._rec(f"{svc}.{method_name}", "UNIMPLEMENTED")
            raise GatewayCallError(
                f"{svc}.{method_name}", grpc.StatusCode.UNIMPLEMENTED
            )
        if self.tile_scenario == "permission_denied" and method_name in (
            "Clear",
            "AddRectangleTileRegion",
        ):
            self._rec(f"{svc}.{method_name}", "PERMISSION_DENIED")
            raise GatewayCallError(
                f"{svc}.{method_name}", grpc.StatusCode.PERMISSION_DENIED
            )

        self._rec(method_name)
        if method_name == "IsTilesExperiment":
            return svc, SimpleNamespace(is_tiles_experiment=self.is_tiles_experiment)
        if method_name == "Clear":
            self.cleared_ids.append(fields_dict["experiment_id"])
            return svc, SimpleNamespace()
        if method_name == "AddRectangleTileRegion":
            self.added_regions.append(dict(fields_dict))
            return svc, SimpleNamespace()
        return svc, SimpleNamespace()

    def tile_load_experiment(self, name, timeout=10.0):
        self._rec("Load")
        self.loaded_names.append(name)
        if self.load_mutates_hardware == "optics":
            self.optics = (2, 1)
        elif self.load_mutates_hardware == "position":
            self.z += 50e-6
        eid = f"orig-exp-{self._next_id}"
        self._next_id += 1
        return eid

    def tile_clone_experiment(self, orig_id, timeout=10.0):
        self._rec("Clone")
        if self.clone_mode == "empty_id":
            return ""
        if self.clone_mode == "same_id":
            return orig_id
        cid = f"clone-exp-{self._next_id}"
        self._next_id += 1
        return cid

    def tile_export_experiment(self, eid, timeout=10.0):
        self._rec("Export")
        return f"<Experiment id='{eid}'><TilesMode>TileMode</TilesMode></Experiment>"

    def tile_get_image_output_path(self, timeout=5.0):
        self._rec("GetImageOutputPath")
        return "C:/ZEN_Data/TileScan_Demo"

    def tile_monitor_experiment(self, eid, timeout=60.0):
        self._rec("MonitorExperiment")
        st = _SimulatedStream()
        self._streams[eid] = st
        return st

    def tile_stop_experiment(self, eid, timeout=5.0):
        self._rec("Stop")
        self.stopped_ids.append(eid)
        self._running[eid] = False
        if eid in self._streams:
            self._streams[eid].close()

    def tile_get_status(self, eid, timeout=5.0):
        self._rec("GetStatus")
        if self.tile_scenario == "unknown_end_status":
            raise RuntimeError("模拟 GetStatus 不可用")
        cnt = self._status_counts.get(eid, 4)
        return SimpleNamespace(
            is_experiment_running=self._running.get(eid, False),
            is_acquisition_running=self._running.get(eid, False),
            images_count=cnt,
            channels_count=1,
            zstack_slices_count=1,
            time_points_count=1,
            scenes_count=1,
            tiles_count=cnt,
            cumulated_tiles_count=cnt,
        )

    @staticmethod
    def _make_frame_msg(
        eid,
        m_idx,
        frame_num,
        x_m,
        y_m,
        z_m,
        *,
        width=144,
        height=112,
        scale_x_m=17.75e-6,
        scale_y_m=17.75e-6,
        partial=False,
    ):
        import numpy as np

        pw = width // 2 if partial else width
        ph = height // 2 if partial else height
        yy, xx = np.indices((ph, pw))
        # Generate distinct synthetic confocal tile pattern (8-bit gray)
        base = 35 + ((m_idx * 41) % 120)
        grad = ((xx * 0.7 + yy * 0.5) % 80).astype(np.uint8)
        cross = np.where((np.abs(xx - pw // 2) < 3) | (np.abs(yy - ph // 2) < 3), 235, 0)
        img = np.clip(base + grad // 2 + cross, 0, 255).astype(np.uint8)

        stage = SimpleNamespace()
        if x_m is not None:
            stage.x = SimpleNamespace(value=x_m)
        if y_m is not None:
            stage.y = SimpleNamespace(value=y_m)
        if z_m is not None:
            stage.z = SimpleNamespace(value=z_m)

        return SimpleNamespace(
            experiment_id=eid,
            frame_number=frame_num,
            frame_size=SimpleNamespace(width=width, height=height),
            frame_position=SimpleNamespace(
                x=0, y=0, z=0, t=0, s=0, m=m_idx, c=0, h=0
            ),
            frame_stage_position=stage,
            scaling=SimpleNamespace(x=scale_x_m, y=scale_y_m, z=1e-6),
            pixel_data=SimpleNamespace(
                pixel_type=1,  # GRAY8 (matches 8-bit ZEN 3.12 screenshot)
                start_position=SimpleNamespace(x=10 if partial else 0, y=0),
                size=SimpleNamespace(width=pw, height=ph),
                raw_data=img.tobytes(),
            ),
        )

    def tile_run_experiment_future(self, eid, output_name, timeout=60.0):
        import time

        self._rec("RunExperiment")
        self._running[eid] = True
        self._status_counts[eid] = 4

        region = self.added_regions[-1] if self.added_regions else {}
        cx = float(region.get("center_x", 10000e-6))
        cy = float(region.get("center_y", 10000e-6))
        cz = float(region.get("z", self.z))
        # 2x2 tile centers spaced by ~2300 x 1789 um (5X Zoom 0.5, 10% overlap)
        dx, dy = 1150e-6, 894.5e-6
        coords = [
            (0, cx - dx, cy - dy),
            (1, cx + dx, cy - dy),
            (2, cx + dx, cy + dy),  # snake order
            (3, cx - dx, cy + dy),
        ]

        def worker():
            stream = self._streams.get(eid)
            sc = self.tile_scenario
            if sc == "timeout":
                time.sleep(max(0.2, timeout + 0.2))
                return
            if sc == "stream_drop":
                if stream:
                    m0, x0, y0 = coords[0]
                    stream.push(self._make_frame_msg(eid, m0, 1, x0, y0, cz))
                    time.sleep(self.tile_delay_s)
                    stream.push(RuntimeError("模拟流连接意外断开"))
                self._running[eid] = False
                return
            if sc == "single_composite":
                if stream:
                    stream.push(
                        self._make_frame_msg(eid, 0, 1, cx, cy, cz, width=288, height=224)
                    )
                    time.sleep(self.tile_delay_s)
                    stream.close()
                self._running[eid] = False
                return

            plan = list(coords)
            if sc == "out_of_order":
                plan = [coords[2], coords[0], coords[3], coords[1]]
            elif sc == "missing_tile":
                plan = [coords[0], coords[1], coords[3]]
            elif sc == "duplicate_tile":
                plan = [coords[0], coords[1], coords[1], coords[2], coords[3]]

            if sc == "foreign_frame" and stream:
                stream.push(self._make_frame_msg("stale-old-exp", 0, 99, cx, cy, cz))

            for idx, (m_idx, tx, ty) in enumerate(plan, 1):
                if not self._running.get(eid, True):
                    break
                time.sleep(self.tile_delay_s)
                if stream is None:
                    continue
                msg = self._make_frame_msg(
                    eid,
                    m_idx,
                    idx,
                    None if sc == "no_xy" else tx,
                    None if sc == "no_xy" else ty,
                    cz,
                    scale_x_m=0.0 if sc == "invalid_calibration" else 17.75e-6,
                    scale_y_m=0.0 if sc == "invalid_calibration" else 17.75e-6,
                    partial=(sc == "partial_frame" and idx == 2),
                )
                stream.push(msg)
            self._running[eid] = False
            if stream:
                stream.close()

        return _SimulatedFuture(worker)
