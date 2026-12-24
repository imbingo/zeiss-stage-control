"""Explicitly simulated two-plane capture; never connects to hardware."""

from dataclasses import replace
from .simulator import SimulatedDevice
from . import AutofocusTimeout
from zen_images import RawFrame


class SimulatedMarkDevice(SimulatedDevice):
    def __init__(self, *, fault=None, xy_enabled=True):
        super().__init__(delay_seconds=0)
        self.xy_enabled = xy_enabled
        self.capture_kinds = []
        self.mark_fault = fault
        self.z = 100e-6
        self.z_moves = []
        self.capture_count = 0
        self.prepared = []
        self.optics = (1, 1)
        self.bounds = (90e-6, 110e-6)
        self._experiment_id = None
        self.lab_calls = []
        self.lab_exposure = 10.0
        self.lab_stack = {"first_slice":100e-6,"last_slice":110e-6,"interval":1e-6,"num_slices":11}

    def read_xy(self):
        if not self.xy_enabled:
            raise AssertionError("无 XY 设备不应收到 XY 读取")
        return super().read_xy()

    def motion_state(self):
        if not self.xy_enabled:
            raise AssertionError("无 XY 设备不应收到 XY 状态查询")
        return super().motion_state()

    def move_xy(self, x, y):
        if not self.xy_enabled:
            raise AssertionError("无 XY 设备不应收到 XY 移动")
        return super().move_xy(x, y)

    def read_z(self):
        self._require_connection()
        return self.z

    def read_optics(self):
        self._require_connection()
        return self.optics

    def move_z(self, z):
        self._require_connection()
        self.z_moves.append(z)
        self.z = z

    def prepare_mark_experiment(self, name, low, high, *, use_autofocus=True):
        self.load_experiment(name)
        self.bounds = low, high
        self.prepared.append((name, low, high))
        if self.mark_fault == 'optics':
            self.optics = (2, 1)
        return {"lower_m": low, "upper_m": high, "experiment_id": f"demo-{len(self.prepared)}"}

    def prepare_loaded_autofocus(self, low, high):
        if not self._experiment_id:raise ValueError('请先加载实验')
        self.bounds=(low,high)
        if self.mark_fault=='optics':self.optics=(2,1)
        return {'lower_m':low,'upper_m':high,'experiment_id':self._experiment_id}

    def autofocus(self, timeout_seconds):
        self._require_connection()
        self.af_attempts += 1
        if self.experiment in ("Demo Z1", "Demo Z2", "Demo Z3"):
            index=("Demo Z1", "Demo Z2", "Demo Z3").index(self.experiment)
            self.z=(100,160,230)[index]*1e-6 + (0.0002,0.00025,0.0001)[index]*self.xy[0] - 0.0001*self.xy[1]
            return self.z
        if self.mark_fault == 'af_timeout':
            raise AutofocusTimeout("模拟局部 AF 超时")
        self.z = sum(self.bounds) / 2
        if self.mark_fault == 'wrong_plane':
            self.z = self.bounds[1] + 50e-6
        return self.z

    def capture_frame(self, timeout_s, stop, output_name, *, kind="camera_snap"):
        import numpy as np
        self._require_connection()
        if stop.is_set():
            raise InterruptedError("已请求停止拍摄")
        self.capture_kinds.append(kind)
        self.capture_count += 1
        if self.mark_fault == 'lower_capture' and self.capture_count == 2:
            raise TimeoutError("模拟下层拍摄超时")
        if self.mark_fault == 'xy':
            self.xy = (self.xy[0] + 10e-6, self.xy[1])
        y, x = np.indices((96, 128))
        offset = 2 if self.capture_count == 2 else 0
        image = np.where((abs(x - 64-offset) < 3) | (abs(y-48) < 3), 50000, 1000).astype('<u2')
        frame = RawFrame(128, 96, 2, image.tobytes(), .2e-6, .2e-6,
                         (*(self.xy if self.xy_enabled else (None, None)), self.z),
                         f"demo-{self.capture_count}", self.capture_count,
                         xy_verified=self.xy_enabled, capture_kind=kind)
        if self.mark_fault == 'scale' and self.capture_count == 2:
            frame = replace(frame, scale_x_m=.4e-6)
        return frame

    def _simulated_surface_z_m(self, x_m, y_m):
        if self.experiment in ("Demo Z1", "Demo Z2", "Demo Z3"):
            index = ("Demo Z1", "Demo Z2", "Demo Z3").index(self.experiment)
            return (100, 160, 230)[index] * 1e-6 + (0.0002, 0.00025, 0.0001)[index] * x_m - 0.0001 * y_m
        return sum(self.bounds) / 2

    def capture_stack(self,first,last,interval,timeout,stop,output_name):
        import numpy as np
        self._require_connection()
        count=round(abs(last-first)/interval)+1
        frames=[]
        scale_x_m, scale_y_m = 0.2e-6, 0.2e-6
        width, height = 128, 96
        y_idx, x_idx = np.indices((height, width), dtype=np.float64)
        stage_x, stage_y = self.xy if self.xy_enabled else (0.0, 0.0)
        px_x_m = stage_x + (x_idx - (width - 1) * 0.5) * scale_x_m
        px_y_m = stage_y + (y_idx - (height - 1) * 0.5) * scale_y_m
        true_z_m = np.broadcast_to(self._simulated_surface_z_m(px_x_m, px_y_m), (height, width))
        sigma_m = max(abs(interval) * 1.5, 0.8e-6)
        for i in range(count):
            if stop.is_set():raise InterruptedError('已停止模拟 Z-stack')
            self.z=first+(1 if last>first else -1)*interval*i
            self.capture_kinds.append('confocal')
            self.capture_count += 1
            dz = self.z - true_z_m
            envelope = np.exp(-0.5 * (dz / sigma_m) ** 2)
            image = np.clip(1000.0 + 50000.0 * envelope, 0, 65535).round().astype('<u2')
            frame = RawFrame(
                width,
                height,
                2,
                image.tobytes(),
                scale_x_m,
                scale_y_m,
                (*(self.xy if self.xy_enabled else (None, None)), self.z),
                f"demo-{self.capture_count}",
                self.capture_count,
                xy_verified=self.xy_enabled,
                capture_kind='confocal',
            )
            frames.append(frame)
        return frames

    def inspect_mark_experiments(self, names):
        return {"kind": "read_only_experiment_check", "device_actions_performed": False,
                "available_experiments": ["Demo upper", "Demo lower"],
                "requested_experiments": [{"name": name, "exists": name in ("Demo upper", "Demo lower")} for name in names if name],
                "z_m": self.read_z(), "optics_positions": self.read_optics(), "rpc_trace": [],
                "limitations": ["离线模拟报告不证明现场接口可用，不检查或锁定真实转盘"]}

    def connect_transport(self):
        self.connected = True
        self._experiment_id = None

    def close(self):
        self.connected = False
        self._experiment_id = None

    def call_hardware_operation(self, operation, p):
        self._require_connection()
        self.lab_calls.append(operation)
        if operation == 'read_z':return {'z_m':self.read_z()}
        if operation == 'move_z':self.move_z(p['z_um']*1e-6);return {'target_z_m':self.z,'motion_completion_verified':False}
        if operation == 'stop_z':return {'simulated':True}
        if operation == 'read_xy':return {'xy_m':self.read_xy()}
        if operation == 'read_stage_state':return {'enum_name':'SIMULATED_NORMAL','raw_state':3}
        if operation == 'read_xy_motion':return {'state':self.motion_state().value}
        if operation == 'move_xy':self.move_xy(p['x_um']*1e-6,p['y_um']*1e-6);return {'motion_completion_verified':False}
        if operation == 'read_optics':return {'positions':self.read_optics(),'turret_locked':False}
        if operation == 'list_experiments':return {'experiments':[{'name':'Demo upper'},{'name':'Demo lower'}]}
        if operation == 'list_services':return {'services':['demo.FocusService','demo.ExperimentService','simulated-only']}
        if operation == 'load_experiment':
            self.load_experiment(p['experiment_name']);self._experiment_id='demo-loaded'
            return {'experiment_id':self._experiment_id}
        if operation == 'clone_experiment':self._experiment_id='demo-clone';return {'experiment_id':self._experiment_id}
        if operation == 'export_experiment':return {'xml_characters':0,'note':'模拟 XML 摘要'}
        if operation == 'get_af':return {'lower_limit':self.bounds[0],'upper_limit':self.bounds[1],'units':'m'}
        if operation == 'set_af_range':self.bounds=(p['low_um']*1e-6,p['high_um']*1e-6);return {}
        if operation == 'af':return {'focus_position':self.autofocus(p['af_timeout_s']),'units':'m'}
        if operation == 'is_zstack':return {'is_zstack_experiment':True}
        if operation == 'get_zstack':return dict(self.lab_stack)
        if operation == 'set_zstack':
            self.lab_stack={'first_slice':p['first_um']*1e-6,'last_slice':p['last_um']*1e-6,'interval':p['interval_um']*1e-6}
            return {}
        if operation in ('snap','run_experiment'):
            self.capture_count+=1;return {'output_name':p['output_name'] or 'simulated-image','simulated':True}
        if operation == 'stop_experiment':return {}
        if operation == 'experiment_status':return {'is_experiment_running':False,'is_acquisition_running':False,'images_count':self.capture_count}
        if operation == 'image_output_path':return {'image_output_path':'SIMULATED-NOT-A-REAL-FOLDER'}
        if operation == 'list_cameras':return {'cameras':[{'id':'demo-camera','name':'模拟相机'}]}
        if operation == 'get_camera':return {'id':p['camera_id'],'exposure_time':self.lab_exposure,'min_exposure_time':1,'max_exposure_time':100,'exposure_unit':'API raw'}
        if operation == 'set_exposure':
            if not 1<=p['exposure_value']<=100:raise ValueError('模拟相机曝光范围为 1–100（原始单位）')
            self.lab_exposure=p['exposure_value'];return {}
        raise ValueError('未知模拟硬件操作')

    def _tile_sim(self):
        sim = getattr(self, '_tile_delegate', None)
        if sim is None:
            from .tiles_capture import SimulatedTileDevice
            sim = self._tile_delegate = SimulatedTileDevice(xy_enabled=self.xy_enabled)
        sim.xy_enabled = self.xy_enabled
        sim.connected = self.connected
        sim.xy = self.xy
        sim.z = self.z
        sim.optics = self.optics
        return sim

    def tile_reflection_services(self):
        return self._tile_sim().tile_reflection_services()

    def tile_reflection_methods(self, service_name):
        return self._tile_sim().tile_reflection_methods(service_name)

    def call_tiles_rpc(self, method_name, fields_dict, timeout=10.0):
        return self._tile_sim().call_tiles_rpc(method_name, fields_dict, timeout=timeout)

    def tile_load_experiment(self, name, timeout=10.0):
        return self._tile_sim().tile_load_experiment(name, timeout=timeout)

    def tile_clone_experiment(self, orig_id, timeout=10.0):
        return self._tile_sim().tile_clone_experiment(orig_id, timeout=timeout)

    def tile_export_experiment(self, eid, timeout=10.0):
        return self._tile_sim().tile_export_experiment(eid, timeout=timeout)

    def tile_get_image_output_path(self, timeout=5.0):
        return self._tile_sim().tile_get_image_output_path(timeout=timeout)

    def tile_monitor_experiment(self, eid, timeout=60.0):
        return self._tile_sim().tile_monitor_experiment(eid, timeout=timeout)

    def tile_stop_experiment(self, eid, timeout=5.0):
        return self._tile_sim().tile_stop_experiment(eid, timeout=timeout)

    def tile_get_status(self, eid, timeout=5.0):
        return self._tile_sim().tile_get_status(eid, timeout=timeout)

    def tile_run_experiment_future(self, eid, output_name, timeout=60.0):
        return self._tile_sim().tile_run_experiment_future(eid, output_name, timeout=timeout)


class SimulatedSequenceDevice(SimulatedMarkDevice):
    """Combined tilt-plane and paired-frame demo; never accesses a microscope."""
    def _simulated_surface_z_m(self, x_m, y_m):
        if self.experiment == 'Demo AF':
            return 100e-6 + .002*x_m - .001*y_m
        return super()._simulated_surface_z_m(x_m, y_m)

    def autofocus(self, timeout_seconds):
        if self.experiment == 'Demo AF':
            self._require_connection()
            self.af_attempts += 1
            self.z = 100e-6 + .002*self.xy[0] - .001*self.xy[1]
            return self.z
        return super().autofocus(timeout_seconds)

