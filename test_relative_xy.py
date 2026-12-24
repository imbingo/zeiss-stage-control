import unittest
import tempfile
from dataclasses import replace
from pathlib import Path
from PySide6.QtCore import Qt
from test_zen_qt_smoke import _app, _wait
from zen_qt.app import WorkbenchWindow
from zen_hardware import Motion
from zen_hardware.relative_xy import XYPlan


class RelativeXY(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _app()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = WorkbenchWindow(Path(folder.name)/'data')
        self.app.resize(1366,768)
        self.app.show()
        self.app.z_timer.stop()
        self.app.connect_demo('marks')
        self.w = self.app.workflow
        self.addCleanup(self.app.close)
        self.assertTrue(_wait(lambda:not self.w.busy))
        self.app.navigate('hardware')
        self.hw = self.app.pages['hardware']
        self.hw.tree.setCurrentItem(self.hw.tree.findItems('XY 相对移动', Qt.MatchExactly|Qt.MatchRecursive,0)[0])
        self.d = self.w.device
        self.d.xy = (.001,.002)

    def preview(self):
        self.hw.values['X'].setText('10')
        self.hw.values['Y'].setText('-5')
        self.hw.preview_button.click()
        self.assertTrue(_wait(lambda:self.hw.relative_request is None and not self.w.busy))

    def test_relative(self):
        self.hw.fix_button.click()
        self.assertTrue(_wait(lambda:not self.w.busy and self.hw.relative_origin is not None))
        self.preview()
        self.assertEqual(self.hw.relative_plan[0].target_um,(1010.,1995.))
        self.hw.approved.setChecked(True)
        self.hw.run_button.click()
        self.hw.run_button.click()
        self.assertTrue(_wait(lambda:self.hw.latest is not None and not self.w.busy))
        self.assertTrue(self.hw.latest['completion']['verified'],self.hw.latest)
        self.assertEqual(len(self.d.moves),1)
        self.assertTrue(self.hw.latest['relative_xy']['fixed'])
        self.hw.values['X'].setText('20')
        self.hw.preview_button.click()
        self.assertTrue(_wait(lambda:self.hw.relative_plan is not None))
        self.assertEqual(self.hw.relative_plan[0].target_um,(1020.,1995.))
        self.app.stop()
        self.assertIsNone(self.hw.relative_plan)
        self.assertIsNone(self.hw.relative_origin)

    def test_drift(self):
        self.preview()
        self.d.xy=(.002,.002)
        self.hw.approved.setChecked(True)
        self.hw.run_button.click()
        self.assertTrue(_wait(lambda:self.hw.latest is not None and not self.w.busy))
        self.assertIn('起点已变化',self.hw.latest['error']['message'])
        self.assertFalse(self.d.moves)

    def test_cancel(self):
        self.preview()
        self.assertIsNotNone(self.hw.relative_plan)
        self.hw.values['X'].setText('0')
        self.assertIsNone(self.hw.relative_plan)
        self.d.motion=Motion.UNKNOWN
        self.preview()
        self.assertIsNone(self.hw.relative_plan)
        self.assertFalse(self.d.moves)

    def test_expired(self):
        plan=XYPlan.preview(self.d,5,0)
        with self.assertRaisesRegex(ValueError,'超过 30'):
            replace(plan,created=plan.created-33).check(self.d,dict(x_um=1005,y_um=2000))
        self.assertFalse(self.d.moves)

    def test_current_and_page_change(self):
        self.preview()
        self.assertFalse(self.hw.relative_plan[0].fixed)
        self.hw.approved.setChecked(True)
        self.hw.run_button.click()
        self.assertTrue(_wait(lambda:not self.w.busy and self.hw.latest is not None))
        self.preview()
        self.assertAlmostEqual(self.hw.relative_plan[0].target_um[0],1020)
        self.app.navigate('manual')
        self.assertIsNone(self.hw.relative_plan)
        self.assertEqual(len(self.d.moves),1)

    def test_stop_during_preview(self):
        self.hw.values['X'].setText('20')
        self.hw.preview_button.click()
        self.app.stop()
        self.assertTrue(_wait(lambda:not self.w.busy))
        self.assertIsNone(self.hw.relative_plan)
        self.assertFalse(self.d.moves)
