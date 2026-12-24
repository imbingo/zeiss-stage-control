"""XY single-step editor. Read-only previews never queue a write."""
from math import isfinite
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QWidget
from zen_hardware.library import Operation
from zen_hardware.relative_xy import XYPlan
from ..widgets import hbox, label


class RelativeStepMixin:
    relative_op = Operation('relative_xy', 'XY 相对移动', '位置', writes=True,
                            may_move=True, xy_required=True)

    def clear_relative(self, *, keep_origin=False):
        self.relative_request = self.relative_plan = None
        if hasattr(self, "relative_expiry"):
            self.relative_expiry.stop()
        if not keep_origin:
            self.relative_origin = None
        if self.op is self.relative_op:
            self.approved.setChecked(False)
            self.show_relative_base()
            self.relative_summary.setText("修改后请先预览。预览只读取位置和载台状态。")

    def hideEvent(self, event):
        self.end_monitor()
        self.clear_relative()
        super().hideEvent(event)

    def show_relative_base(self):
        origin = self.relative_origin
        self.base_text.setText("当前位置" if origin is None else
                               "临时原点  X %.3f   Y %.3f µm" % origin)
        self.fix_button.setText("固定当前点为原点" if origin is None else "改用当前位置")

    def setup_relative(self):
        if not hasattr(self, "relative_expiry"):
            self.relative_expiry = QTimer(self)
            self.relative_expiry.setSingleShot(True)
            self.relative_expiry.timeout.connect(self.expire_relative)
        self.op = self.relative_op
        self.op_title.setText(self.op.title)
        self.op_kind.set_kind("warn", "单步")
        self.help_label.setText("设备轴方向，单位 µm。仅移动 XY，不退让 Z。固定原点仅在本页有效，不改变 ZEN 坐标。")
        self.approved.setVisible(True)
        self.approved.setText("已核对目标、路径及物镜间隙")
        self.run_button.setText("移动一次")
        line = QWidget()
        row = hbox(line, spacing=6, margins=0)
        self.base_text = label("")
        self.fix_button = QPushButton(clicked=self.toggle_origin)
        row.addWidget(self.base_text, 1)
        row.addWidget(self.fix_button)
        self.form.addRow("参考点", line)
        line = QWidget()
        row = hbox(line, spacing=6, margins=0)
        for axis in ("X", "Y"):
            row.addWidget(label("Δ" + axis))
            entry = self.values[axis] = QLineEdit("0")
            row.addWidget(entry)
            entry.textChanged.connect(lambda _: self.clear_relative(keep_origin=True))
        self.preview_button = QPushButton("预览目标", clicked=lambda: self.preview_relative(False))
        row.addWidget(self.preview_button)
        self.form.addRow("偏移 µm", line)
        self.relative_summary = label("", wrap=True)
        self.form.addRow(self.relative_summary)
        self.clear_relative()

    def toggle_origin(self):
        if self.relative_origin is None:
            self.preview_relative(True)
        else:
            self.clear_relative()

    def preview_relative(self, fix):
        self.clear_relative(keep_origin=True)
        w = self.app.workflow
        try:
            if not w or not w.xy_enabled:
                raise ValueError("请连接有电动 XY 的设备或采图演示。")
            if w.busy:
                raise ValueError("设备忙，请稍后重新预览。")
            if self.session.library is None or self.session.library.device is not w.device:
                self.bind_current()
            if self.session.library is None or self.session.library.device is not w.device:
                raise ValueError("请绑定当前设备。")
            try:
                dx, dy = (0., 0.) if fix else tuple(float(self.values[a].text()) for a in 'XY')
                if not all(map(isfinite, (dx,dy))):
                    raise ValueError
            except ValueError:
                raise ValueError("请输入有效的 ΔX 和 ΔY，单位 µm。") from None
            tag = 'xy_preview_' + uuid4().hex
            self.relative_request = (tag, w, getattr(w,'action_generation',0), fix)
            origin = self.relative_origin
            self.relative_summary.setText("正在读取 XY…")
            w.read_only(tag, lambda d: XYPlan.preview(d, dx, dy, origin))
        except (ValueError, RuntimeError) as error:
            self.relative_request = None
            self.relative_summary.setText(str(error))

    def on_rpc_error(self, tag, error):
        if self.stage_tag and tag == self.stage_tag:
            return self.show_sample(None,error)
        if self.relative_request and tag == self.relative_request[0]:
            self.relative_request = None
            self.relative_summary.setText("只读预览失败：" + str(error))

    def on_rpc_result(self, tag, plan):
        if self.stage_tag and tag == self.stage_tag:
            return self.show_sample(plan)
        if not self.relative_request or self.relative_request[0] != tag:
            return
        _, w, generation, fix = self.relative_request
        self.relative_request = None
        if (self.app.workflow is not w or generation != getattr(w,'action_generation',0)
                or not self.isVisible() or self.op is not self.relative_op):
            self.clear_relative()
            return
        self.approved.setChecked(False)
        if fix and not plan.blocked:
            self.relative_origin = plan.start_um
            self.show_relative_base()
            self.relative_summary.setText("已固定原点。输入偏移并预览，不会累加上次的位移。")
            return
        x,y = plan.start_um
        tx,ty = plan.target_um
        text = (f"当前 ({x:.3f}, {y:.3f}) → 目标 ({tx:.3f}, {ty:.3f}) µm\n"
                f"实际需移动 X {tx-x:+.3f}，Y {ty-y:+.3f}，距离 {plan.travel_um:.3f} µm")
        if plan.blocked:
            text += "\n仅供参考，禁止移动：" + plan.blocked
        elif plan.travel_um == 0:
            text += " · 位移为零，不发送"
        else:
            self.relative_plan = (plan,w,generation)
            self.relative_expiry.start(30000)
            text += " · 30 秒内有效"
        self.relative_summary.setText(text)

    def expire_relative(self):
        if self.relative_plan is not None:
            self.clear_relative(keep_origin=True)
            self.relative_summary.setText("预览已过期，请重新预览。")

    def execute_relative(self):
        w = self.app.workflow
        if self.relative_plan is None:
            self.result_info.setText("没有可执行的预览，请查看上方状态。未发送指令。")
            return
        plan, owner, generation = self.relative_plan
        if (w is not owner or generation != getattr(w, 'action_generation', 0)
                or monotonic()-plan.created > 30 or self.app.locked() or not self.isVisible()
                or QApplication.activeModalWidget() is not None):
            self.clear_relative()
            self.result_info.setText("预览过期、页面或设备状态已变化，未发送指令。")
            return
        if w.busy:
            self.result_info.setText("设备忙，未排队。请等待读取结束后再次点击。")
            return
        if not self.approved.isChecked():
            self.result_info.setText("请核对预览中的目标、总位移和运动空间，再勾选确认。")
            return
        self.clear_relative(keep_origin=True)
        self.result_info.setText("正在复核起点与载台状态…")
        try:
            w.run_hardware_test(self.session, 'move_xy',
                                dict(zip(('x_um','y_um'),plan.target_um)), confirmed=True,
                                timeout_s=float(self.timeout.value()), relative=plan)
        except (ValueError, RuntimeError) as error:
            self.result_info.setText("未提交：" + str(error))
