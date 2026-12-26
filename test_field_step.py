import unittest
from threading import Event
from time import sleep,monotonic
from unittest.mock import MagicMock
import grpc
from zen_api.hardware.v1 import simple_stage_service_pb2 as simple
from zen_api.hardware.v1 import stage_service_pb2 as stage
from zen_hardware.field_step import FieldStep,markers
from zen_hardware.rpc_diagnostics import GatewayCallError
from zen_hardware.xy_diagnostics import state_payload
from zen_workflow import Workflow
from zen_device_policy import use_live_checks
import test_xy_diagnostics as fixtures


class FieldTests(unittest.TestCase):
    def setUp(self):
        fixtures.StageTests.setUp(self)
        use_live_checks(self.session.root)
        self.w=Workflow(self.d,self.session.root,simulated=False,validate=None,fit=None)
        self.state=self.d._stage.GetStageState.return_value
        self.motion=self.d._stage.GetStageMotionState.return_value
        self.state.state=5
        self.position=self.d._xy.GetPosition.return_value
        self.position.x=.001
        self.position.y=.002
        self.idle={'is_acquisition_running':False,'is_experiment_running':False}
        original=self.d.call_hardware_operation
        self.d.call_hardware_operation=lambda k,p: self.idle if k=='experiment_status' else original(k,p)
        self.d._xy.MoveTo.side_effect=self.move

    def move(self,request,timeout):
        self.position.x=request.x.value
        self.position.y=request.y.value
        return simple.SimpleStageServiceMoveToResponse(position_changed=True)

    def args(self,x=1050):
        return ('move_xy',dict(x_um=x,y_um=2000),FieldStep((1000,2000,100),600,id(self.d),
                                                         monotonic(),(5,0),(x,2000)))

    def step(self,x=1050,timeout=3):
        key,p,plan=self.args(x)
        return self.session.execute(key,p,confirmed=True,relative=plan,timeout_s=timeout)

    def wait(self):
        end=monotonic()+5
        while self.w.busy and monotonic()<end:
            sleep(.02)
        self.assertFalse(self.w.busy)

    def test_wire(self):
        for raw in (b'',b'\x08\x00'):
            row=state_payload(raw,stage.StageServiceGetStageMotionStateResponse)
            self.assertEqual(row['raw_state'],0)
            self.assertEqual(row['raw_wire_len'],len(raw))
        self.assertEqual(state_payload(b'\x08\x03',stage.StageServiceGetStageMotionStateResponse)['raw_state'],3)

    def test_detail(self):
        for text,expected in [('Speed not supported','Speed not supported'),
                              ('password=myplaintext','[敏感详情已隐藏]')]:
            exc=GatewayCallError('speed',grpc.StatusCode.FAILED_PRECONDITION,text)
            self.assertEqual(exc.to_dict()['server_detail'],expected)

    def test_actual_trial(self):
        r=self.step()
        self.assertEqual(r['status'],'success',r)
        self.assertEqual(r['completion']['motion'],0)
        self.assertFalse(r['completion']['automatic_authorized'])
        self.assertAlmostEqual(r['completion']['xy_displacement_um'],50)
        self.d._xy.MoveTo.assert_called_once()
        self.d._stage.InitializeStage.assert_not_called()
        self.d._stage.MoveTo.assert_not_called()
        self.assertFalse(markers(self.session.root,False))

    def test_hard_blocks(self):
        for state,motion in [(5,4),(5,1),(2,3),(4,0),(1,0),(5,2),(0,0)]:
            self.state.state=state
            self.motion.state=motion
            self.assertEqual(self.step()['status'],'failed')
        self.state.state=5
        self.motion.state=0
        for x in [1000,1001,1600]:
            self.assertEqual(self.step(x)['status'],'failed')
        self.position.x=.0011
        self.assertEqual(self.step()['status'],'failed')
        self.position.x=.001
        self.idle['is_acquisition_running']=True
        self.assertEqual(self.step()['status'],'failed')
        self.d._xy.MoveTo.assert_not_called()

    def test_freeze(self):
        self.d._xy.MoveTo.side_effect=None
        self.d._xy.MoveTo.return_value=simple.SimpleStageServiceMoveToResponse(position_changed=True)
        r=self.step(timeout=.85)
        self.assertEqual(r['status'],'failed')
        self.assertTrue(r['recovery_required'])
        self.assertEqual(self.step()['status'],'failed')
        self.d._xy.MoveTo.assert_called_once()

    def test_late_drift(self):
        def move(req,timeout):
            response=self.move(req,timeout)
            post=simple.SimpleStageServiceGetPositionResponse(x=.00108,y=.002)
            self.d._xy.GetPosition.side_effect=[self.position]*3+[post]*12
            return response
        self.d._xy.MoveTo.side_effect=move
        self.assertTrue(self.step(timeout=1.2)['recovery_required'])

    def test_z(self):
        z=[100]
        self.d.move_z=lambda value:z.__setitem__(0,value*1e6)
        self.d.read_z=lambda:z[0]*1e-6
        step=FieldStep((1000,2000,100),50,id(self.d),monotonic(),(5,0),(105,))
        r=self.session.execute('move_z',{'z_um':105},confirmed=True,relative=step)
        self.assertEqual(r['status'],'success',r)
        self.d._xy.MoveTo.assert_not_called()

    def test_30_recovery(self):
        from zen_hardware.stage_init import init_marker
        flag=init_marker(self.session.root,False)
        flag.parent.mkdir(exist_ok=True)
        flag.write_text('{}')
        self.state.state=3
        self.w.verify_ready()
        self.wait()
        self.assertTrue(flag.exists())
        self.w.verify_ready(external_check=True)
        self.wait()
        self.assertFalse(flag.exists())
        self.assertNotEqual(self.w.state,'就绪')

    def test_stop_mid_rpc(self):
        entered,stopped=Event(),Event()
        def blocked(req,timeout):
            entered.set()
            if not stopped.wait(2):
                raise TimeoutError
            return self.move(req,timeout)
        self.d._xy.MoveTo.side_effect=blocked
        self.d._xy.Stop.side_effect=lambda req,timeout:stopped.set()
        key,p,plan=self.args()
        self.w.run_hardware_test(self.session,key,p,confirmed=True,relative=plan)
        self.assertTrue(entered.wait(3))
        self.w.request_xy_stop(self.session)
        self.assertTrue(stopped.wait(1))
        self.wait()
        self.d._xy.Stop.assert_called_once()
        self.assertTrue(markers(self.session.root,False))
        self.assertEqual(self.w.state,'设备状态待确认')
