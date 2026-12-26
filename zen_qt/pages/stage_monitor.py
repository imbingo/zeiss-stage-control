from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QInputDialog, QPushButton, QComboBox, QWidget, QDialog,
    QFormLayout, QLineEdit, QCheckBox, QDialogButtonBox)
from zen_hardware.field_step import FieldStep
from ..widgets import hbox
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
        tools = QWidget()
        layout = hbox(tools,spacing=6,margins=0)
        self.interval = QComboBox()
        self.interval.addItems(['200 ms','100 ms','500 ms'])
        self.interval.currentTextChanged.connect(lambda t:self.stage_timer.setInterval(int(t.split()[0])))
        self.stage_timer.setInterval(200)
        self.trial_button = QPushButton('受控单步 XY / Z…',clicked=self.ask_trial)
        self.init_button = QPushButton('高级维护 · 全轴初始化…',clicked=self.ask_init)
        self.init_button.setToolTip('可能大范围运动。ZEN 已校准时请先核实厂商规程，勿盲目初始化。')
        for widget in (self.interval,self.trial_button,self.init_button):
            layout.addWidget(widget)
        self.form.addRow(tools)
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
        self.prev_xy=None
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
        text+=f"  Z {row['z_um']:.3f}"
        if self.prev_xy is not None:
            text+=f"   ΔX {x-self.prev_xy[0]:+.2f}  ΔY {y-self.prev_xy[1]:+.2f} µm"
        self.prev_xy=(x,y)
        self.stage_line.setText(text)
        self.log_view.appendPlainText(text)
        self.stage_row = row, monotonic()
        self.samples += 1
        if self.samples >= 600:
            self.end_monitor()
            self.stage_line.setText('已记录 600 次读数，可导出会话或重新开始监控。')

    def ask_trial(self):
        if not self.stage_row or monotonic()-self.stage_row[1]>2 or not self.owner_valid():
            self.result_info.setText('请先开始只读监控，取得实时读数。')
            return
        row=self.stage_row[0]
        state=(row['stage'],row['motion'])
        if state not in ((3,3),(3,0),(5,0),(5,3)):
            self.result_info.setText('状态未知、故障或运动中，禁止试动。')
            return
        w=self.app.workflow
        self.end_monitor()
        epoch=self.stage_epoch
        dialog=QDialog(self)
        self.trial_dialog=dialog
        dialog.setWindowTitle(('模拟' if w.simulated else '现场')+' · 受控单步（不自动退让 Z）')
        dialog.setMinimumWidth(550)
        form=QFormLayout(dialog)
        form.addRow(label(f'载台 {state[0]} / 运动 {state[1]}。5 表示位置可能失准，0 不代表静止。'
                          '仅在厂商规程允许且已独立核实坐标与行程时试动。',wrap=True))
        axis=QComboBox()
        axis.addItems(['X','Y','Z'])
        form.addRow('单轴试动',axis)
        entries=[]
        names=('ZEN 当前 X','ZEN 当前 Y','ZEN 当前 Z','已核实的双向安全余量','带符号位移')
        for name in names:
            entry=QLineEdit()
            form.addRow(name+' (µm)',entry)
            entries.append(entry)
        preview=label('',wrap=True)
        form.addRow(preview)
        check=QCheckBox('已核实基准、行程、物镜间隙、独占控制、停稳及实验空闲')
        form.addRow(check)
        buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel)
        go=buttons.button(QDialogButtonBox.Ok)
        go.setText('确认移动一次')
        go.setAutoDefault(False)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        def plan(created):
            from math import isfinite
            numbers=[]
            for name,entry in zip(names,entries):
                try:
                    value=float(entry.text())
                    if not isfinite(value):
                        raise ValueError
                except ValueError:
                    raise ValueError('请填写有效的'+name+'（µm）') from None
                numbers.append(value)
            x,y,z,limit,delta=numbers
            i=axis.currentIndex()
            target=list((x,y,z))
            target[i]+=delta
            key='move_z' if i==2 else 'move_xy'
            values=(target[2],) if i==2 else tuple(target[:2])
            params=dict(zip(('z_um',) if i==2 else ('x_um','y_um'),values))
            step=FieldStep((x,y,z),limit,id(w.device),created,state,values)
            step.validate(w.device,key,params)
            return key,params,step
        def update():
            check.setChecked(False)
            try:
                key,params,step=plan(monotonic())
                check.setEnabled(True)
                preview.setText('绝对目标  '+'   '.join(f'{k[0].upper()} {v:.3f} µm' for k,v in params.items()))
            except ValueError as exc:
                check.setEnabled(False)
                preview.setText(str(exc))
        for entry in entries:
            entry.textChanged.connect(update)
        axis.currentIndexChanged.connect(update)
        go.setEnabled(False)
        expiry=QTimer(dialog)
        expiry.setSingleShot(True)
        expiry.timeout.connect(lambda:check.setChecked(False))
        confirmed_at=None
        def confirm(checked):
            nonlocal confirmed_at
            expiry.stop()
            confirmed_at=monotonic() if checked and check.isEnabled() else None
            go.setEnabled(confirmed_at is not None)
            if confirmed_at is not None:
                expiry.start(30000)
        check.toggled.connect(confirm)
        check.setToolTip('勾选后 30 秒有效，超时保留参数，请重新核对并勾选。')
        update()
        accepted=dialog.exec()
        expiry.stop()
        dialog.deleteLater()
        if not accepted or not check.isChecked() or confirmed_at is None:
            return
        try:
            if epoch!=self.stage_epoch or not self.owner_valid() or w.busy:
                raise ValueError('设备忙或会话已变化，未排队。请重新监控。')
            key,p,step=plan(confirmed_at)
            w.run_hardware_test(self.session,key,p,confirmed=True,timeout_s=self.timeout.value(),relative=step)
            self.init_owner=w,w.action_generation
            self.stage_line.setText('正在复核并试动一次，不自动返程。')
        except (ValueError, RuntimeError) as exc:
            self.result_info.setText('未发送：'+str(exc))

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
