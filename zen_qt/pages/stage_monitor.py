from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QInputDialog, QPushButton
from zen_hardware.library import Operation, STAGE_INIT
from zen_hardware.stage_init import monitor
from ..widgets import label


class StageMonitorMixin:
    monitor_op = Operation('stage_monitor','XY 监控与初始化','位置',xy_required=True)
    stage_timer = None
    stage_tag = None
    init_owner = None

    def setup_monitor(self):
        if self.stage_timer is None:
            self.stage_timer = QTimer(self)
            self.stage_timer.setInterval(500)
            self.stage_timer.timeout.connect(self.poll_stage)
        self.op = self.monitor_op
        self.op_title.setText(self.op.title)
        self.op_kind.set_kind('warn','全轴运动风险')
        self.help_label.setText('监控只读，可在 ZEN 正常操作时观察。载台 5 表示坐标可能不可靠，运动 0 表示未提供，不能据此判断停稳。')
        self.stage_line = label('先开始监控，确认状态。初始化只允许设备报告需要初始化时单独执行。',wrap=True)
        self.form.addRow(self.stage_line)
        self.init_button = QPushButton('单独初始化全部载台轴…',clicked=self.ask_init)
        self.form.addRow(self.init_button)
        self.approved.setVisible(True)
        self.approved.setText('已按设备规程核实停稳、无其他任务及全行程安全')
        self.run_button.setText('开始只读监控')

    def end_monitor(self):
        if self.init_owner is not None:
            owner, generation = self.init_owner
            if owner.busy and owner.action_generation == generation:
                owner.stop()
            self.init_owner = None
        self.stage_epoch = uuid4().hex
        self.stage_tag = self.stage_row = None
        if self.stage_timer is not None:
            self.stage_timer.stop()
        if self.op is self.monitor_op:
            self.approved.setChecked(False)
            self.run_button.setText('开始只读监控')
            self.stage_line.setText('监控已停止，历史读数见日志。')

    def toggle_monitor(self):
        if self.stage_timer.isActive():
            return self.end_monitor()
        w = self.app.workflow
        if not w or not w.xy_enabled or w.state == '未连接':
            self.stage_line.setText('请先连接带 XY 的设备或打开采图演示。')
            return
        if not self.session.library or self.session.library.device is not w.device:
            self.bind_current()
        if not self.session.library or self.session.library.device is not w.device:
            self.stage_line.setText('请在设备空闲时绑定当前设备。')
            return
        self.samples = 0
        self.stage_owner = (w,getattr(w,"action_generation",0),self.session)
        self.stage_row = None
        self.run_button.setText('停止只读监控')
        self.stage_timer.start()
        self.poll_stage()

    def owner_valid(self):
        w, generation, session = self.stage_owner
        return (self.isVisible() and self.op is self.monitor_op and w is self.app.workflow
                and getattr(w,"action_generation",0) == generation and self.session is session
                and session.library and session.library.device is w.device)

    def poll_stage(self):
        if not self.owner_valid():
            return self.end_monitor()
        w = self.app.workflow
        if not w.busy and self.stage_tag is None:
            self.stage_tag = 'monitor_' + uuid4().hex
            try:
                session = self.session
                def logged_sample(device):
                    row = monitor(device)
                    session.append(dict(event='stage_monitor',simulated=w.simulated,**row))
                    return row
                w.read_only(self.stage_tag,logged_sample)
            except RuntimeError as exc:
                self.show_sample(None,exc)

    def show_sample(self, row, error=None):
        self.stage_tag = self.stage_row = None
        if not self.owner_valid():
            return self.end_monitor()
        if error is not None:
            self.end_monitor()
            self.stage_line.setText('监控中断：'+str(error))
            return
        x,y = row['xy_um']
        demo = self.app.workflow.simulated
        text = ('模拟 ' if demo else '') + f"{row['at']}  X {x:.3f}  Y {y:.3f} µm   载台 {row['stage']} / 运动 {row['motion']}"
        self.stage_line.setText(text)
        self.log_view.appendPlainText(text)
        self.stage_row = row, monotonic()
        self.samples += 1
        if self.samples >= 600:
            self.end_monitor()
            self.stage_line.setText('已记录 600 次读数，可导出会话或重新开始监控。')

    def ask_init(self):
        if not self.stage_row or monotonic()-self.stage_row[1] > 2 or not self.owner_valid():
            self.result_info.setText('请开始只读监控并取得最新状态。')
            return
        row = self.stage_row[0]
        if row['stage'] != 5 or row['motion'] not in (0,3):
            self.result_info.setText('当前状态不允许初始化，请查看监控。')
            return
        if not self.approved.isChecked():
            self.result_info.setText('请按设备规程现场确认后勾选。坐标稳定不能证明停稳。')
            return
        w = self.app.workflow
        generation = self.stage_owner
        timeout = self.timeout.value()
        self.end_monitor()
        epoch = self.stage_epoch
        started = monotonic()
        model, ok = QInputDialog.getText(self, '模拟初始化' if w.simulated else '确认全轴初始化',
            f"载台 5 / 运动 {row['motion']}（0 表示未知）。初始化可能大范围移动，不自动抬 Z。\n"
            "仅在设备规程允许、已现场确认停稳、全程无干涉时继续。软件停止不是急停。\n"
            "请填写已核对的载台型号，确定后立即请求初始化一次（30 秒内有效）。")
        if not ok or not model.strip():
            return
        if (epoch != self.stage_epoch or not self.owner_valid() or generation != self.stage_owner or w.busy
                or monotonic()-started > 30 or self.timeout.value()!=timeout):
            self.result_info.setText('确认失效或设备忙，未排队，请重新监控。')
            return
        try:
            w.run_hardware_test(self.session,STAGE_INIT.key,dict(model=model.strip(),
                attestation='已按规程确认停稳及全行程安全'),confirmed=True,timeout_s=timeout)
            self.init_owner = w,w.action_generation
            self.stage_line.setText('正在核验并请求初始化，请观察设备。停止等待不等于硬件急停。')
        except (RuntimeError,ValueError) as exc:
            self.stage_line.setText(str(exc))
