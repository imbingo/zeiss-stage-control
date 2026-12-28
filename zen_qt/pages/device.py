"""设备与自检 page: connection, gateway preflight, service discovery."""

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QComboBox, QPushButton, QWidget

from zen_hardware import preflight
from .. import worker
from ..dialogs import GatewayDialog
from ..widgets import Card, CheckItem, Checklist, Pill, StepStrip, hbox, label, note, vbox


def _page(widget, title, subtitle):
    """Standard page chrome: title row + step strip area."""
    lay = vbox(widget, spacing=8, margins=(14, 10, 14, 10))
    head_row = QWidget()
    head = hbox(head_row, spacing=10, margins=0)
    col = QWidget()
    cl = vbox(col, spacing=1, margins=0)
    t = label(title, role="title")
    t.setStyleSheet("font-size:17px;font-weight:700")
    cl.addWidget(t)
    cl.addWidget(label(subtitle, role="muted"))
    head.addWidget(col)
    head.addSpacing(4)
    head.addStretch(1)
    lay.addWidget(head_row)
    return lay, head


class DevicePage(QWidget):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self._last_preflight_data = None
        self._auto_preflight_done = False
        lay, head = _page(self, "设备与手动操作",
                          "连接 Gateway → 自动预检 → 可选的服务发现与硬件单步调试")
        self.steps = StepStrip(["连接", "预检", "服务发现", "就绪"])
        head.addWidget(self.steps)

        body = QWidget()
        bl = hbox(body, spacing=11, margins=0)
        lay.addWidget(body, 1)

        # ---- left column ----
        left = QWidget()
        ll = vbox(left, spacing=11, margins=0)
        bl.addWidget(left, 3)

        conn_card = Card("连接")
        info_row = QWidget()
        il = hbox(info_row, spacing=24, margins=(0, 0, 0, 6))
        self.conn_labels = {}
        for key, name in (("state", "状态"), ("mode", "模式"), ("xy", "XY"), ("services", "服务")):
            cell = QWidget()
            cl2 = vbox(cell, spacing=1, margins=0)
            cl2.addWidget(label(name, role="muted"))
            value = label("—")
            value.setStyleSheet("font-weight:600")
            cl2.addWidget(value)
            self.conn_labels[key] = value
            il.addWidget(cell)
        il.addStretch(1)
        conn_card.add(info_row)
        self.xy_summary=label('',role='muted',wrap=True)
        conn_card.add(self.xy_summary)
        self.compat_30_check = QCheckBox("启用 3/0 位置稳态兼容模式（允许自动测量与常规手动）")
        self.compat_30_check.setChecked(bool(getattr(app, "xy_compat_30", False)))
        self.compat_30_check.setToolTip(
            "适用于 ZEN 载台正常 (StageState=3) 但未上报运动状态 (MotionState=0) 的机台。\n"
            "启用后改用连续坐标稳态核验到位；保留安全转场 Z、软限位、物镜核对、硬故障 (2/4) 拦截与恢复锁。"
        )
        self.compat_30_check.toggled.connect(app.set_xy_compat_30)
        conn_card.add(self.compat_30_check)
        quick_row = QWidget()
        ql = hbox(quick_row, spacing=8, margins=0)
        self.enable_compat_btn = QPushButton(
            "检测到 3/0 载台 → 一键启用位置稳态模式",
            clicked=lambda: app.set_xy_compat_30(True),
        )
        self.enable_compat_btn.setObjectName("primary")
        self.enable_compat_btn.hide()
        ql.addWidget(self.enable_compat_btn)
        self.go_measure_btn = QPushButton(
            "前往测量 →", clicked=lambda: app.navigate("sequence")
        )
        self.go_measure_btn.hide()
        ql.addWidget(self.go_measure_btn)
        ql.addStretch(1)
        conn_card.add(quick_row)
        self.mode_selector = QComboBox()
        self.mode_selector.addItem('有电动 XY · 测角与采图', 'motorized')
        self.mode_selector.addItem('无电动 XY · 仅单点采图', 'no_xy')
        self.mode_selector.setCurrentIndex(max(0, self.mode_selector.findData(app.xy_mode)))
        self.mode_selector.currentIndexChanged.connect(lambda *_: app.set_xy_mode(self.mode_selector.currentData()))
        conn_card.add(self.mode_selector)
        btn_row = QWidget()
        rl = hbox(btn_row, spacing=8, margins=0)
        self.connect_button = QPushButton("连接现场设备…", clicked=self._connect_real)
        self.connect_button.setObjectName("primary")
        rl.addWidget(self.connect_button)
        self.reconnect_button = QPushButton("按已存配置重连", clicked=self.app.connect_field)
        rl.addWidget(self.reconnect_button)
        rl.addWidget(QPushButton("离线演示（测角）", clicked=lambda: self.app.connect_demo("normal")))
        rl.addWidget(QPushButton("离线演示（采图）", clicked=lambda: self.app.connect_demo("marks")))
        self.disconnect_button = QPushButton("断开", clicked=self.app.disconnect)
        rl.addWidget(self.disconnect_button)
        rl.addStretch(1)
        conn_card.add(btn_row)
        ll.addWidget(conn_card)

        self.preflight_pill = Pill("未运行")
        preflight_card = Card("预检", trailing=self.preflight_pill)
        self.preflight_summary = label("连接现场设备后自动运行只读预检。", role="muted", wrap=True)
        preflight_card.add(self.preflight_summary)
        row = QWidget()
        rl = hbox(row, spacing=8, margins=0)
        self.preflight_button = QPushButton("重新预检", clicked=self._do_preflight)
        rl.addWidget(self.preflight_button)
        rl.addStretch(1)
        preflight_card.add(row)
        self.preflight_detail = label("", role="muted", wrap=True, mono=True)
        preflight_card.add(self.preflight_detail)
        ll.addWidget(preflight_card)

        self.scan_pill = Pill("—")
        services_card = Card("服务发现", trailing=self.scan_pill)
        services_card.add(label(
            "通过 gRPC reflection 枚举本机 Gateway 注册的服务；只读，不影响设备状态。",
            role="muted", wrap=True))
        row = QWidget()
        rl = hbox(row, spacing=8, margins=0)
        self.scan_button = QPushButton("扫描 ZEN 服务", clicked=lambda: self._scan_services(False))
        rl.addWidget(self.scan_button)
        self.scan_all = QPushButton("列出全部服务", clicked=lambda: self._scan_services(True))
        rl.addWidget(self.scan_all)
        rl.addStretch(1)
        services_card.add(row)
        self.services_list = label("—", role="muted", wrap=True, mono=True)
        self.services_list.setStyleSheet("font-size:11px")
        services_card.add(self.services_list)
        ll.addWidget(services_card)

        # ---- right column ----
        right = QWidget()
        rl2 = vbox(right, spacing=11, margins=0)
        right.setFixedWidth(320)
        bl.addWidget(right)
        check_card = Card("就绪检查", trailing=label("自动", role="muted"))
        self.checklist = Checklist()
        self.check_items = {
            "connected": CheckItem("设备已连接"),
            "xy": CheckItem("XY 模式已确认", "motorized / no-XY"),
            "recovery": CheckItem("无待恢复状态"),
            "recipe": CheckItem("测角配方已加载", "表面测角页 · 可选"),
        }
        self.checklist.set_items(list(self.check_items.values()))
        check_card.add(self.checklist)
        rl2.addWidget(check_card)

        device_card = Card("设备信息")
        self.device_info = label("—", wrap=True, mono=True)
        self.device_info.setStyleSheet("font-size:11.5px")
        device_card.add(self.device_info)
        rl2.addWidget(device_card)

        tips = Card("提示")
        tips.add(note("无电动 XY 时请在连接对话框选「无 XY」。此模式下表面测角不可用，"
                      "对位采图仅作单点拍摄。", kind="info"))
        rl2.addWidget(tips)
        rl2.addStretch(1)
        self.refresh_enabled()

    # ---- checks ----

    def _update_checks(self):
        workflow = self.app.workflow
        connected = bool(workflow and workflow.device is not None)
        self.check_items["connected"].set_state(
            "ok" if connected else "todo", "已连接" if connected else "未连接")
        self.check_items["xy"].set_state(
            "ok" if connected else "todo",
            "电动 XY" if workflow and workflow.xy_enabled
            else ("无 XY" if connected else "motorized / no-XY"))
        self.check_items["recovery"].set_state(
            "bad" if self.app.locked() else ("ok" if connected else "todo"))
        recipe = self.app.field_recipe
        self.check_items["recipe"].set_state(
            "ok" if recipe else "todo",
            f"{recipe.name} · {len(recipe.targets)} 点" if recipe else "未加载（可选）")
        if workflow is None or workflow.device is None:
            states = ["current", "todo", "todo", "todo"]
        elif self._last_preflight_data is None and not workflow.simulated:
            states = ["done", "current", "todo", "todo"]
        elif not workflow.simulated and not (self._last_preflight_data.get("ok") if isinstance(self._last_preflight_data, dict) else self._last_preflight_data):
            states = ["done", "bad", "todo", "todo"]
        else:
            states = ["done", "done", "done", "done" if self.app.device_ready() and not self.app.locked() else "bad"]
        self.steps.set_states(states)

    # ---- actions ----

    def _connect_real(self):
        # GatewayDialog applies overrides then calls app.connect_field() itself.
        GatewayDialog(self.app, self).exec()

    def _do_preflight(self):
        workflow = self.app.workflow
        if workflow is None or workflow.device is None:
            self.preflight_summary.setText('尚未连接设备，请点击上方“连接”或选择离线演示。');return
        from ..action_feedback import defer_read
        if defer_read(self.app,self,self._do_preflight,lambda:id(self.app.workflow),self.preflight_summary.setText):return
        device = workflow.device
        self.preflight_pill.set_kind('accent', '运行中…')
        self.preflight_summary.setText('正在执行只读预检…')
        env = {**os.environ, **self.app.gateway_overrides}
        xy_enabled = workflow.xy_enabled
        compat_30 = bool(getattr(self.app, "xy_compat_30", False))
        def query(_device):
            checks = {}
            def report(key, state, detail):
                checks[key] = {'state': state, 'ok': preflight.check_passed(key, state, xy_enabled),
                               'detail': detail}
            preflight.check_gateway(env, report, xy_enabled=xy_enabled, position_stability_compat=compat_30)
            return {'ok': all(c['ok'] for c in checks.values()), 'checks': checks}
        try:
            workflow.read_only('preflight', query)
            self._auto_preflight_done = True
        except RuntimeError as error:
            self.app.log('warn', str(error))

    def _scan_services(self, all_services=False):
        workflow = self.app.workflow
        if workflow is None or workflow.device is None:
            self.preflight_summary.setText('尚未连接，不能扫描设备服务。请先连接 Gateway。');return
        from ..action_feedback import defer_read
        if defer_read(self.app,self,lambda:self._scan_services(all_services),lambda:(id(self.app.workflow),all_services),self.preflight_summary.setText):return
        device = workflow.device
        if getattr(device, "_channel", None) is None:
            self.preflight_summary.setText('离线演示没有真实服务可扫描。请退出演示并连接 Gateway 后再试。')
            return
        self.scan_pill.set_kind("accent", "扫描中…")
        try:
            workflow.read_only('service_scan:' + ('all' if all_services else 'zen'),
                               lambda dev: self._do_scan(dev, all_services))
        except RuntimeError as error:
            self.app.log('warn', str(error))

    def _do_scan(self, device, all_services):
        from zen_hardware.reflection import list_services
        services = list_services(device._channel)
        if not all_services:
            filtered = [s for s in services if "zen" in s.lower()]
            return filtered or services
        return services

    # ---- app bridge callbacks ----

    def on_rpc_result(self, tag, value):
        if tag == "preflight":
            self._preflight_done(value, None)
        elif tag.startswith("service_scan"):
            self._scan_done(value, None)

    def on_rpc_error(self, tag, error):
        if tag == "preflight":
            self._preflight_done(None, error)
        elif tag.startswith("service_scan"):
            self._scan_done(None, error)

    def _preflight_done(self, result, error):
        if error is not None:
            self._last_preflight_data = None
            self.preflight_pill.set_kind("bad", "失败")
            self.preflight_summary.setText(str(error))
            self.app.log("error", f"预检失败：{error}")
        else:
            self._last_preflight_data = result
            ok = bool(result.get("ok")) if isinstance(result, dict) else bool(result)
            checks = result.get("checks", {}) if isinstance(result, dict) else {}
            failed = any("失败" in v.get("state", "") for v in checks.values() if isinstance(v, dict))
            summary = "通过" if ok else ("部分失败" if failed else "待确认")
            self.preflight_pill.set_kind("ok" if ok else "warn", summary)
            if isinstance(result, dict):
                checks = result.get("checks") or result
                lines = []
                for name, value in checks.items():
                    if name == "ok":
                        continue
                    if isinstance(value, dict):
                        state = value.get("state", "待确认")
                        lines.append(f"{state} {name}: {value.get('detail', '')}")
                    else:
                        lines.append(f"· {name}: {value}")
                self.preflight_summary.setText("通过" if ok else summary + "，见明细。")
                self.preflight_detail.setText("\n".join(lines[:20]))
            else:
                self.preflight_summary.setText(str(result))
            self.app.log("ok" if ok else "warn", f"预检完成：{summary}")
        self._update_checks()

    def _scan_done(self, result, error):
        if error is not None:
            self.scan_pill.set_kind("bad", "失败")
            self.services_list.setText(str(error))
            self.app.log("error", f"服务扫描失败：{error}")
            return
        self.scan_pill.set_kind("ok", f"{len(result)} 个服务")
        self.services_list.setText("\n".join(result) if result else "（无结果）")
        self.conn_labels["services"].setText(str(len(result)))
        self.app.log("info", f"服务发现完成：{len(result)} 个注册服务")

    # ---- workflow events ----

    def on_workflow_event(self, kind, data, workflow):
        if kind != "state":
            return
        state, _point, _detail = data
        self.conn_labels["state"].setText(state)
        device = workflow.device
        info = []
        if device is not None:
            info.append(f"设备类型 {type(device).__name__}")
            info.append("XY：" + ("电动" if workflow.xy_enabled else "无（单点）"))
            exp = getattr(device, "current_experiment", None) or getattr(device, "experiment", None)
            if exp:
                info.append(f"当前实验 {exp}")
        self.device_info.setText("\n".join(info) or "—")
        if workflow.simulated:
            self.preflight_pill.set_kind("mute", "离线演示")
            self.preflight_summary.setText("离线演示跳过现场预检。")
        # auto-preflight once after a real device becomes ready
        if (state in ("就绪", "通信就绪", "完成") and not workflow.simulated
                and not self._auto_preflight_done and self._last_preflight_data is None):
            self._do_preflight()
        self._update_checks()

    def on_device_changed(self, workflow):
        self._last_preflight_data = None
        self._auto_preflight_done = False
        self.preflight_detail.clear()
        self.preflight_pill.set_kind("mute","未运行")
        self.preflight_summary.setText("等待现场预检")
        self.services_list.setText('—')
        self.conn_labels['services'].setText('—')

    def refresh_enabled(self):
        workflow = self.app.workflow
        busy = bool(workflow and workflow.busy)
        connected = bool(workflow and workflow.device is not None)
        simulated = bool(workflow and workflow.simulated)
        if (connected and not simulated and not busy and not self._auto_preflight_done
                and workflow.state in ('就绪', '完成')):
            self._do_preflight()
            busy = workflow.busy
        self.mode_selector.blockSignals(True)
        self.mode_selector.setCurrentIndex(max(0, self.mode_selector.findData(self.app.xy_mode)))
        self.mode_selector.blockSignals(False)
        self.mode_selector.setEnabled(not self.app.action_busy())
        self.connect_button.setEnabled(True)
        self.reconnect_button.setEnabled(True)
        self.disconnect_button.setEnabled(True)
        self.disconnect_button.setText("退出离线演示" if simulated else "断开")
        self.preflight_button.setEnabled(True)
        self.scan_button.setEnabled(True)
        self.scan_all.setEnabled(True)
        self.compat_30_check.blockSignals(True)
        self.compat_30_check.setChecked(bool(getattr(self.app, "xy_compat_30", False)))
        self.compat_30_check.blockSignals(False)
        self.compat_30_check.setVisible(self.app.xy_mode != "no_xy")
        self.compat_30_check.setEnabled(not self.app.action_busy())
        self.conn_labels["mode"].setText("离线演示" if simulated else ("现场设备" if connected else "—"))
        self.conn_labels["xy"].setText(
            "电动" if workflow and workflow.xy_enabled else ("无" if connected else "—"))
        show_enable_compat = False
        if connected:
            self.conn_labels["state"].setText(workflow.state)
            device = workflow.device
            raw_pair = (
                getattr(device, "stage_feedback", {}).get("raw_state"),
                getattr(device, "last_xy_motion", {}).get("raw_state"),
            )
            compat_active = getattr(device, "xy_feedback_mode", "standard") == "position_stability_3_0"
            show_enable_compat = (
                workflow.xy_enabled
                and not simulated
                and raw_pair == (3, 0)
                and not getattr(self.app, "xy_compat_30", False)
            )
            if not workflow.xy_enabled:
                self.xy_summary.setText("固定点 · 无 XY")
            elif compat_active and self.app.device_ready():
                self.xy_summary.setText("3/0 位置稳态兼容模式已就绪 · 可执行自动测量、多面测高、测角与常规手动运动")
            elif show_enable_compat:
                self.xy_summary.setText("检测到 3/0（载台正常 / 运动反馈未提供）· 点击下方一键启用即可进入自动测量")
            else:
                trial=getattr(workflow,'xy_trial',None)
                self.xy_summary.setText(
                    '载台移动 · 已试动   定位核验 · 本次误差 %.3f µm'%trial['error_um']
                    if trial else (
                        '载台就绪 · 可执行测量' if self.app.device_ready() else '载台移动 · 待验证   定位核验 · 暂无本次试动记录'
                    )
                )
        else:
            self.xy_summary.clear()
            self.conn_labels["state"].setText("—")
            self.conn_labels["services"].setText("—")
            self._auto_preflight_done = False
        self.enable_compat_btn.setVisible(show_enable_compat)
        self.go_measure_btn.setVisible(bool(connected and self.app.device_ready()))
        self._update_checks()
