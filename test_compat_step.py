import unittest
from time import monotonic
from unittest.mock import patch

import grpc
import test_field_step as field
from zen_hardware.compat_step import Corridor
from zen_hardware.rpc_diagnostics import GatewayCallError


class Compatibility(unittest.TestCase):
    move = field.FieldTests.move

    def setUp(self):
        field.FieldTests.setUp(self)
        self.state.state = 3
        self.d.read_optics = lambda: (1, 1)
        self.c = Corridor(0, (1000,2000,100), 100, (1,1))

    def step(self):
        key,p,plan = self.c.plan(self.d,self.c.origin,50,False,monotonic())
        return self.session.execute(key,p,confirmed=True,relative=plan,timeout_s=3)

    def test_verified(self):
        report = self.step()
        self.assertEqual(report['status'],'success', report)
        self.assertFalse(report['completion']['automatic_authorized'])
        self.d._xy.MoveTo.assert_called_once()
        self.assertAlmostEqual(self.position.x,.00105)

    def test_anchor(self):
        for distance in (2,51,500,501,float('nan')):
            with self.assertRaises(ValueError):
                self.c.plan(self.d,(1050,2000,100),distance,False,monotonic())
        for i in range(3):
            c = Corridor(i,self.c.origin,100,(1,1))
            target = c.origin[i]-25
            key,p,_ = c.plan(self.d,c.origin,target,True,monotonic())
            self.assertEqual(p['xyz'[i]+'_um'],target)
            self.assertEqual(p,c.plan(self.d,c.origin,-25,False,monotonic())[1])

    def test_blocked(self):
        for state,motion,x,optics in ((5,0,.001,(1,1)),(3,4,.001,(1,1)),
                (3,0,.001005,(1,1)),(3,0,.001,(2,1)),(3,0,.001,(1,None))):
            self.state.state,self.motion.state,self.position.x = state,motion,x
            self.d.read_optics = lambda: optics
            self.assertEqual(self.step()['status'],'failed')
        self.d._xy.MoveTo.assert_not_called()

    def test_after_journal_optics_change(self):
        reads = iter([(1,1),(2,1)])
        self.d.read_optics = lambda: next(reads)
        self.assertEqual(self.step()['status'],'failed')
        self.d._xy.MoveTo.assert_not_called()

    def test_sideways_drift(self):
        def drift(request,timeout):
            reply = self.move(request,timeout)
            self.position.y += 5e-6
            return reply
        self.d._xy.MoveTo.side_effect = drift
        report = self.step()
        self.assertTrue(report['recovery_required'])
        self.assertEqual(report['status'],'failed')
        self.assertEqual(self.step()['status'],'failed')
        self.d._xy.MoveTo.assert_called_once()

    def test_speed(self):
        self.d._xy.GetSpeed.side_effect = GatewayCallError('GetSpeed',grpc.StatusCode.FAILED_PRECONDITION,
            'This parameter is not supported by the device.')
        result = self.session.execute('diagnose_xy')['result']
        self.assertTrue(result['speed_unsupported'])
        self.assertFalse(result['partial'])
        self.d._xy.GetSpeed.side_effect = GatewayCallError('GetSpeed',grpc.StatusCode.PERMISSION_DENIED)
        self.assertTrue(self.session.execute('diagnose_xy')['result']['partial'])


class CompatibilityUI(unittest.TestCase):
    def test_manual(self):
        from test_relative_xy import RelativeXY
        from test_zen_qt_smoke import _app,_wait
        from PySide6.QtWidgets import QLineEdit,QDialogButtonBox,QCheckBox,QComboBox
        from PySide6.QtCore import QTimer
        from zen_hardware.stage_init import sample
        _app()
        RelativeXY.setUp(self)
        self.hw.open_compat()
        self.assertIs(self.hw.op,self.hw.compat_op)
        def feedback(d):
            return dict(sample(d),stage=3,motion=0)
        def move():
            dialog = self.hw.trial_dialog
            entries = dialog.findChildren(QLineEdit)
            entries[3].setText('100')
            dialog.findChildren(QComboBox)[1].setCurrentIndex(1)
            entries[4].setText('1050')
            dialog.findChild(QCheckBox).click()
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok).click()
            if dialog.isVisible():
                dialog.reject()
        with patch('zen_hardware.stage_init.sample',feedback),patch('zen_hardware.field_step.sample',feedback):
            self.hw.run_button.click()
            self.assertTrue(_wait(lambda:self.hw.stage_row and not self.w.busy))
            QTimer.singleShot(30,move)
            self.hw.trial_button.click()
            self.assertTrue(_wait(lambda:self.hw.latest is not None and not self.w.busy),self.hw.result_info.text())
            self.assertEqual(self.hw.latest['status'],'success',self.hw.latest)
            self.assertEqual(self.w.state,'通信就绪（硬件单步）')
            self.assertIsNotNone(self.w.compat_reference)
            self.assertAlmostEqual(self.d.xy[0],.00105)
            self.d.xy = (.00106,.002)
            self.hw.run_button.click()
            self.assertTrue(_wait(lambda:self.hw.stage_row and self.w.compat_reference is None))
            self.hw.end_monitor()
