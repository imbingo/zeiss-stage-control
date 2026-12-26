import unittest
from unittest.mock import patch
from threading import Event
from PySide6.QtCore import Qt
from zen_api.hardware.v1 import stage_service_pb2 as pb
from zen_hardware.library import OPERATIONS
from zen_hardware.stage_init import monitor
from test_zen_qt_smoke import _wait
import test_xy_diagnostics as gateway
import test_relative_xy as ui


class InitTests(unittest.TestCase):
    def setUp(self):
        gateway.StageTests.setUp(self)
        self.stage = self.d._stage
        self.stage.GetStageState.return_value.state = 5
        self.stage.GetAvailableStageAxis.return_value.available_axis.extend([1,2])
        self.stage.InitializeStage.side_effect = self.finish

    def finish(self, request, **kwargs):
        self.assertIsInstance(request,pb.StageServiceInitializeStageRequest)
        self.stage.GetStageState.return_value.state = 3
        self.stage.GetStageMotionState.return_value.state = 3
        return pb.StageServiceInitializeStageResponse(task_success=True)

    def init(self, confirmed=True,stop=None):
        return self.session.execute('initialize_stage',
            dict(model='TEST',attestation='已按规程确认停稳及全行程安全'),
            confirmed=confirmed,stop=stop,timeout_s=3)

    def test_field(self):
        self.assertNotIn('initialize_stage',OPERATIONS)
        self.assertEqual(monitor(self.d)['motion'],0)
        self.stage.InitializeStage.assert_not_called()
        r = self.init()
        self.assertEqual(r['status'],'success',r)
        self.assertEqual(r['comparison'],'载台 5 → 3，运动 0 → 3')
        self.assertTrue(r['completion']['verified'])
        self.assertEqual(self.init()['status'],'failed')
        self.stage.InitializeStage.assert_called_once()
        self.d._xy.MoveTo.assert_not_called()

    def test_reject(self):
        self.assertEqual(self.init(False)['status'],'failed')
        for stage,motion in [(3,3),(4,0),(2,0),(5,4),(5,2),(5,1),(5,99)]:
            self.stage.GetStageState.return_value.state = stage
            self.stage.GetStageMotionState.return_value.state = motion
            self.assertEqual(self.init()['status'],'failed')
        self.stage.GetStageState.return_value.state = 5
        self.stage.GetStageMotionState.return_value.state = 0
        self.stage.GetAvailableStageAxis.return_value.available_axis.append(3)
        self.assertEqual(self.init()['status'],'failed')
        self.d.xy_enabled = False
        self.assertEqual(self.init()['status'],'failed')
        self.stage.InitializeStage.assert_not_called()

    def test_timeout(self):
        self.stage.InitializeStage.side_effect = TimeoutError('timeout')
        r = self.init()
        self.assertTrue(r['recovery_required'])
        from zen_device_policy import use_live_checks
        from zen_hardware.library import HardwareTestSession
        use_live_checks(self.session.root)
        self.session = HardwareTestSession(self.session.root)
        self.d._actions_unverified = False
        self.session.bind(self.d,simulated=False)
        self.assertIn('禁止重发', self.init()['error']['message'])
        self.stage.InitializeStage.assert_called_once()

    def test_unknown_after(self):
        self.stage.InitializeStage.side_effect = None
        self.stage.InitializeStage.return_value = pb.StageServiceInitializeStageResponse(task_success=True)
        r = self.init()
        self.assertEqual(r['status'],'failed')
        self.assertTrue(r['recovery_required'])
        self.assertEqual(r['after']['motion'],0)

    def test_false(self):
        self.stage.InitializeStage.side_effect = None
        self.stage.InitializeStage.return_value = pb.StageServiceInitializeStageResponse()
        r = self.init()
        self.assertFalse(r['result']['task_success'])
        self.assertTrue(r['recovery_required'])

    def test_cancel(self):
        stop = Event()
        def cancel(*args,**kwargs):
            stop.set()
            return pb.StageServiceGetStageStateResponse(state=5)
        self.stage.GetStageState.side_effect = cancel
        self.assertEqual(self.init(stop=stop)['status'],'failed')
        self.stage.InitializeStage.assert_not_called()


class MonitorUI(unittest.TestCase):
    setUpClass = classmethod(lambda cls: ui.RelativeXY.setUpClass())
    def setUp(self):
        ui.RelativeXY.setUp(self)
        self.hw.tree.setCurrentItem(self.hw.tree.findItems('XY 监控与初始化',Qt.MatchExactly|Qt.MatchRecursive,0)[0])
        self.hw.run_button.click()
        self.assertTrue(_wait(lambda:self.hw.stage_row and not self.w.busy))

    def test_demo(self):
        self.hw.approved.setChecked(True)
        with patch('zen_qt.pages.stage_monitor.QInputDialog.getText',return_value=('DEMO', True)):
            self.hw.init_button.click()
        self.assertTrue(_wait(lambda:self.hw.latest is not None and not self.w.busy))
        self.assertEqual(self.hw.latest['status'],'success',self.hw.latest)
        self.assertIn('5 → 3',self.hw.stage_line.text())
        self.assertFalse(self.hw.stage_timer.isActive())

    def test_stop(self):
        self.app.stop()
        self.assertFalse(self.hw.stage_timer.isActive())
        self.assertIsNone(self.hw.stage_row)
        self.assertIsNone(self.hw.latest)
