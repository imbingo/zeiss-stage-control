import tempfile
import unittest
from unittest.mock import MagicMock
from threading import Event
import grpc
from zen_api.hardware.v1 import stage_service_pb2 as stage
from zen_api.hardware.v1 import simple_stage_service_pb2 as simple
from zen_hardware.gateway import GatewayDevice
from zen_hardware.library import HardwareTestSession
from zen_hardware.preflight import check_passed
from zen_hardware.rpc_diagnostics import GatewayCallError


class StageTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.session = HardwareTestSession(root.name)
        d = self.d = GatewayDevice(lambda: None)
        d._channel = object()
        d._stage = MagicMock()
        d._xy = MagicMock()
        d.read_z = lambda: .0001
        for service, names, api in [
            (d._stage, ['GetStageMotionState','GetStageState','GetAvailableStageAxis','GetStagePosition'], stage),
            (d._xy, ['GetPosition','GetSpeed','GetAcceleration'], simple)
        ]:
            for name in names:
                prefix = 'StageService' if api is stage else 'SimpleStageService'
                getattr(service, name).return_value = getattr(api, prefix+name+'Response')()
        self.session.bind(d, simulated=False)

    def test_raw(self):
        for value, expected in [(0,'UNSPECIFIED'),(1,'UNKNOWN'),(3,'IDLE'),(42,'UNRECOGNIZED')]:
            self.d._stage.GetStageMotionState.return_value.state = value
            r = self.session.execute('read_xy_motion')
            self.assertEqual(r['result']['raw_state'], value)
            self.assertTrue(r['result']['enum_name'].endswith(expected))
            self.assertEqual(r['rpc_trace'][0]['raw_state'], value)

    def test_no_write_on_unknown(self):
        from zen_device_policy import use_live_checks
        use_live_checks(self.session.root)
        self.session.uncertain = True
        for key,p in [('move_xy',dict(x_um='0',y_um='0')),('load_experiment',dict(experiment_name='X'))]:
            r = self.session.execute(key,p,confirmed=True)
            self.assertEqual(r['dispatch'],'未发送本次指令')
            self.assertEqual(r['error']['message'],'XY 状态未知')
            self.assertEqual(r['rpc_trace'][-1]['raw_state'],0)
        self.d._xy.MoveTo.assert_not_called()

    def test_read_only(self):
        self.d._stage.GetStageState.return_value.state = 5
        r = self.session.execute('diagnose_xy')
        self.assertEqual(r['status'],'success', r)
        self.assertIn('INITIALIZATION_NEEDED', r['result']['checks']['StageService.GetStageState']['enum_name'])
        self.assertEqual(self.d._xy.GetPosition.call_count,3)
        self.d._stage.RegisterOnStageMotionStateChanged.return_value.cancel.assert_called_once()
        self.assertFalse(r['result']['motion_authorized'])
        for stub in [self.d._stage,self.d._xy]:
            for c in stub.method_calls:
                self.assertTrue(c[0].startswith(('Get','RegisterOn')))

    def test_partial(self):
        self.d._stage.GetStagePosition.side_effect = GatewayCallError('position',grpc.StatusCode.UNIMPLEMENTED)
        self.assertTrue(self.session.execute('diagnose_xy')['result']['partial'])

    def test_no_xy(self):
        self.d.xy_enabled = False
        self.assertEqual(self.session.execute('diagnose_xy')['status'],'failed')
        self.assertFalse(self.d._stage.method_calls)

    def test_stop(self):
        stop = Event()
        stop.set()
        self.assertEqual(self.session.execute('diagnose_xy',stop=stop)['status'],'failed')
        self.assertFalse(self.d._stage.method_calls)

    def test_preflight(self):
        for state in ('— 待确认','— 待检查','— 未完成','— 不适用','✕ 失败'):
            self.assertFalse(check_passed('stage',state,True))
        self.assertTrue(check_passed('stage','— 不适用',False))
        self.assertTrue(check_passed('stage','✓ 通过',True))
