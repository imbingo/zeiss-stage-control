import tempfile
import unittest
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import MagicMock

from zen_api.hardware.v1 import simple_stage_service_pb2 as simple
from zen_hardware import Motion, MoveFailed
from zen_hardware.interlock import MotionInterlock
from zen_hardware.positioning import wait_for_arrival
from zen_preferences import Preferences
from zen_workflow import Workflow
import test_xy_diagnostics as fixtures


class AutoCompat30Tests(unittest.TestCase):
    def setUp(self):
        fixtures.StageTests.setUp(self)
        self.state = self.d._stage.GetStageState.return_value
        self.motion = self.d._stage.GetStageMotionState.return_value
        self.position = self.d._xy.GetPosition.return_value
        self.state.state = 3
        self.motion.state = 0
        self.position.x = 0.001
        self.position.y = 0.002
        self.z_m = 0.0001
        self.d.read_z = lambda: self.z_m
        self.d.move_z = lambda val: setattr(self, "z_m", val)
        self.d.read_optics = lambda: (1, None)

        def move_xy(req, timeout):
            self.position.x = req.x.value
            self.position.y = req.y.value
            return simple.SimpleStageServiceMoveToResponse(position_changed=True)

        self.d._xy.MoveTo.side_effect = move_xy

    def test_default_mode_still_blocks_3_0(self):
        self.assertFalse(self.d.position_stability_compat)
        self.assertIs(self.d.motion_state(), Motion.UNKNOWN)
        self.assertEqual(self.d.xy_feedback_mode, "standard")
        self.assertEqual(self.d.last_xy_motion["raw_state"], 0)

    def test_compat_3_0_idle_preserves_raw_enum(self):
        self.d.position_stability_compat = True
        self.assertIs(self.d.motion_state(), Motion.IDLE)
        self.assertEqual(self.d.xy_feedback_mode, "position_stability_3_0")
        self.assertEqual(self.d.stage_feedback["raw_state"], 3)
        self.assertEqual(self.d.last_xy_motion["raw_state"], 0)
        self.assertEqual(self.d.last_xy_motion["enum_name"], "STAGE_MOTION_STATE_UNSPECIFIED")

    def test_compat_3_0_still_hard_blocks_faults_and_non_3_states(self):
        self.d.position_stability_compat = True
        for st, mot, expected in (
            (5, 0, Motion.UNKNOWN),
            (4, 0, Motion.UNKNOWN),
            (2, 0, Motion.ERROR),
            (1, 0, Motion.UNKNOWN),
            (0, 0, Motion.UNKNOWN),
            (3, 4, Motion.MOVING),
            (3, 2, Motion.ERROR),
            (3, 1, Motion.UNKNOWN),
        ):
            self.state.state = st
            self.motion.state = mot
            self.assertIs(self.d.motion_state(), expected, f"Failed for ({st}, {mot})")

    def test_compat_3_0_detects_active_xy_drift_as_moving(self):
        self.d.position_stability_compat = True
        p1 = simple.SimpleStageServiceGetPositionResponse(x=0.001, y=0.002)
        p2 = simple.SimpleStageServiceGetPositionResponse(x=0.001005, y=0.002)
        self.d._xy.GetPosition.side_effect = [p1, p2]
        self.assertIs(self.d.motion_state(), Motion.MOVING)
        self.assertIn("变化", self.d.xy_block_reason)

    def test_wait_for_arrival_requires_multi_sample_stability_and_catches_drift(self):
        self.d.position_stability_compat = True
        stop = Event()
        # Normal arrival: succeeds after 4 consecutive stable reads
        xy = wait_for_arrival(self.d, (0.001, 0.002), 1e-6, 3.0, stop)
        self.assertAlmostEqual(xy[0], 0.001)
        self.assertAlmostEqual(xy[1], 0.002)

        # Stuck away from target: times out cleanly
        with self.assertRaises(MoveFailed):
            wait_for_arrival(self.d, (0.00105, 0.002), 1e-6, 0.45, stop)

    def test_interlock_multi_point_safe_z_transfer_in_3_0_compat(self):
        self.d.position_stability_compat = True
        stop = Event()
        interlock = MotionInterlock(
            self.d,
            safe_z_m=0.0002,
            z_min_m=0.0,
            z_max_m=0.001,
            z_tolerance_m=0.5e-6,
            xy_tolerance_m=1e-6,
            arrival_timeout_s=3.0,
            settle_s=0.05,
            stop=stop,
        )
        interlock.move_xy(0.00105, 0.002)
        self.assertAlmostEqual(self.position.x, 0.00105)
        self.assertAlmostEqual(self.z_m, 0.0002)
        interlock.move_xy(0.00105, 0.00208)
        self.assertAlmostEqual(self.position.y, 0.00208)
        self.assertEqual(self.d._xy.MoveTo.call_count, 2)

    def test_workflow_connect_and_verify_ready_in_3_0_compat(self):
        self.d.connect = lambda: (self.position.x, self.position.y)
        self.d.position_stability_compat = True
        w = Workflow(self.d, self.session.root, simulated=False, validate=None, fit=None)
        w.connect()
        deadline = monotonic() + 5
        while w.busy and monotonic() < deadline:
            sleep(0.02)
        self.assertEqual(w.state, "就绪")

    def test_preferences_persists_xy_compat_30(self):
        with tempfile.TemporaryDirectory() as td:
            p = Preferences(Path(td) / "prefs.json")
            p.update(xy_compat_30=True)
            reloaded = Preferences(Path(td) / "prefs.json")
            self.assertTrue(reloaded.data.get("xy_compat_30"))


class AutoCompat30UITests(unittest.TestCase):
    def test_device_page_toggle_and_nav_return_to_overview(self):
        from PySide6.QtWidgets import QApplication
        from zen_qt.app import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            win = WorkbenchWindow(Path(td) / "data")
            try:
                dev = win.pages["device"]
                self.assertTrue(hasattr(dev, "compat_30_check"))
                self.assertFalse(win.xy_compat_30)
                dev.compat_30_check.setChecked(True)
                app.processEvents()
                self.assertTrue(win.xy_compat_30)
                self.assertIn("3/0 兼容", win.xy_chip.text())

                # Verify clicking left nav 'device' from a sub-tab returns to 设备概览 (index 0)
                win.navigate("hardware")
                self.assertEqual(win._equipment_tab_keys[win.equipment_tabs.currentIndex()], "hardware")
                win.navigate("device")
                self.assertEqual(win.equipment_tabs.currentIndex(), 0)
            finally:
                win.close()


if __name__ == "__main__":
    unittest.main()
