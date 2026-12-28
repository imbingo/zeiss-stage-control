"""Three-stage ZEN native Tile Scan verification dialog.

Entry point: 设备 → 硬件单步调试 → 「Tile Scan 验证」.
Never adds a top-level nav button, never pollutes RunCenter, and never joins
the one-click hardware batch test.

Stage 1: Read-only capability detection (works on no-XY systems; zero writes).
Stage 2: Experiment preparation (Load -> IsTiles -> Clone -> Clear(clone) -> AddRectangleTileRegion(clone)).
Stage 3: Small-region (~2x2 FOV) Tile Scan trial with MonitorExperiment stream reception & archival.
"""

import json
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from zen_hardware.tiles_capture import run_tile_scan_trial
from zen_hardware.tiles_gateway import (
    DEFAULT_EXAMPLE_SPEC,
    prepare_tile_experiment,
    probe_tile_scan_capabilities,
)
from zen_records import write_json
from .. import theme
from ..widgets import Card, Pill, hbox, label, vbox


class TileVerifyDialog(QDialog):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.setWindowTitle("ZEN 原生 Tile Scan 能力验证（三阶段独立触发）")
        self.resize(1060, 720)

        self._probe_report = None
        self._prepared = None
        self._trial_report = None
        self._busy = False
        self._active_token = None
        self._pending_results = []

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(50)
        self._poll_timer.timeout.connect(self._drain_results)
        self._poll_timer.start()

        root = vbox(self, spacing=8, margins=(10, 8, 10, 8))

        # Top bar: device status, mode warning, stop button
        top = QFrame()
        top.setStyleSheet(
            f"QFrame {{ background:{theme.INSET}; border:1px solid {theme.LINE}; border-radius:6px; }}"
        )
        tl = hbox(top, spacing=8, margins=(10, 6, 10, 6))
        self.device_pill = Pill("未连接")
        tl.addWidget(self.device_pill)
        self.status_banner = label("就绪：三个阶段独立触发；阶段①为纯只读接口检测。", wrap=True)
        self.status_banner.setStyleSheet("border:none; font-size:12px;")
        tl.addWidget(self.status_banner, 1)
        self.stop_button = QPushButton("停止后续步骤", clicked=self.request_stop)
        self.stop_button.setStyleSheet(f"color:{theme.BAD}; border-color:{theme.BAD_LINE}; font-weight:600;")
        self.stop_button.setToolTip("软件停止请求，不等同于设备硬件急停；停止后须单独核验设备物理停止状态。")
        tl.addWidget(self.stop_button)
        root.addWidget(top)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        self._build_stage1_tab()
        self._build_stage2_tab()
        self._build_stage3_tab()

        self._refresh_header()

    # ------------------------------------------------------------------ Stage 1
    def _build_stage1_tab(self):
        tab = QWidget()
        lay = vbox(tab, spacing=8, margins=(8, 8, 8, 8))

        info = label(
            "只读接口检测：仅查询 Gateway 连接、gRPC 反射、TilesService (v1beta/v1) 注册与方法定义、XY/Z 能力及当前位置。"
            "绝不调用 Load / Clone / Clear / Save / RunExperiment / MoveTo / AF。无电动 XY 设备可完整运行此阶段。",
            role="muted",
            wrap=True,
        )
        lay.addWidget(info)

        btn_row = QWidget()
        bl = hbox(btn_row, spacing=8, margins=0)
        self.probe_button = QPushButton("检测 Tile Scan 能力", clicked=self.run_probe)
        self.probe_button.setObjectName("primary")
        self.copy_probe_button = QPushButton("复制检测结果", clicked=self.copy_probe)
        self.export_probe_button = QPushButton("导出 JSON 报告…", clicked=self.export_probe)
        self.copy_probe_button.setEnabled(False)
        self.export_probe_button.setEnabled(False)
        bl.addWidget(self.probe_button)
        bl.addWidget(self.copy_probe_button)
        bl.addWidget(self.export_probe_button)
        bl.addStretch(1)
        lay.addWidget(btn_row)

        self.matrix_table = QTableWidget(0, 3)
        self.matrix_table.setHorizontalHeaderLabels(["项目", "检测结果", "说明"])
        self.matrix_table.verticalHeader().setVisible(False)
        self.matrix_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.matrix_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.matrix_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.matrix_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        lay.addWidget(self.matrix_table, 1)

        self.probe_summary = label("尚未执行接口检测。", role="muted", wrap=True)
        lay.addWidget(self.probe_summary)

        self.tabs.addTab(tab, "① 接口检测（只读）")

    # ------------------------------------------------------------------ Stage 2
    def _build_stage2_tab(self):
        tab = QWidget()
        lay = vbox(tab, spacing=8, margins=(8, 8, 8, 8))

        hint = label(
            "实验准备流程：Load → IsTilesExperiment → Clone → Clear(仅克隆) → AddRectangleTileRegion(仅克隆，单位 m)。\n"
            "要求 ZEN 模板已开启 Tiles 维度（TileMode，且已含初始 Tile Region）、关闭 Z-stack/AF/时间序列并禁止恢复未知载台位置。\n"
            "默认值 4855.6×3776.6 µm 为 5X/Zoom0.5 约 2×2 视野参考示例，非实机硬编码参数。完成后停留在准备完成状态，不自动启动扫描。",
            role="muted",
            wrap=True,
        )
        lay.addWidget(hint)

        form_card = Card("矩形扫描区域配置（界面统一单位：µm，调用 API 自动转换为 m）")
        form = QFormLayout()
        form.setSpacing(6)

        self.exp_name_edit = QLineEdit("Navigator_Confocal")
        self.center_x_edit = QLineEdit("10000")
        self.center_y_edit = QLineEdit("10000")
        self.z_edit = QLineEdit("1250")
        self.width_edit = QLineEdit(str(DEFAULT_EXAMPLE_SPEC["small_trial_2x2_width_um"]))
        self.height_edit = QLineEdit(str(DEFAULT_EXAMPLE_SPEC["small_trial_2x2_height_um"]))

        for ed in (
            self.exp_name_edit,
            self.center_x_edit,
            self.center_y_edit,
            self.z_edit,
            self.width_edit,
            self.height_edit,
        ):
            ed.textChanged.connect(self._invalidate_prepared)

        form.addRow("ZEN 实验名称", self.exp_name_edit)

        xy_row = QWidget()
        xyl = hbox(xy_row, spacing=6, margins=0)
        xyl.addWidget(label("X:", role="muted"))
        xyl.addWidget(self.center_x_edit, 1)
        xyl.addWidget(label("Y:", role="muted"))
        xyl.addWidget(self.center_y_edit, 1)
        self.read_xy_button = QPushButton("读取当前 XY", clicked=self.read_current_xy)
        self.read_xy_button.setToolTip("只读查询当前电动 XY 坐标，不移动设备")
        xyl.addWidget(self.read_xy_button)
        form.addRow("扫描中心 (µm)", xy_row)

        z_row = QWidget()
        zl = hbox(z_row, spacing=6, margins=0)
        zl.addWidget(self.z_edit, 1)
        self.read_z_button = QPushButton("读取当前 Z", clicked=self.read_current_z)
        self.read_z_button.setToolTip("只读查询当前 Z 坐标，不移动设备")
        zl.addWidget(self.read_z_button)
        form.addRow("导航焦面 Z (µm)", z_row)

        size_row = QWidget()
        sl = hbox(size_row, spacing=6, margins=0)
        sl.addWidget(label("宽:", role="muted"))
        sl.addWidget(self.width_edit, 1)
        sl.addWidget(label("高:", role="muted"))
        sl.addWidget(self.height_edit, 1)
        form.addRow("扫描区域尺寸 (µm)", size_row)

        form_card.add_layout(form)

        self.load_confirm_box = QCheckBox(
            "我已知晓 Load 可能应用硬件状态、切换物镜或恢复位置，同意加载并克隆实验（仅修改克隆实验，绝不 Clear 原实验）"
        )
        form_card.add(self.load_confirm_box)

        pbtn_row = QWidget()
        pbl = hbox(pbtn_row, spacing=8, margins=0)
        self.prepare_button = QPushButton("准备克隆实验并配置矩形区域", clicked=self.run_prepare)
        self.prepare_button.setObjectName("primary")
        pbl.addWidget(self.prepare_button)
        pbl.addStretch(1)
        form_card.add(pbtn_row)
        lay.addWidget(form_card)

        self.prepare_log = QPlainTextEdit()
        self.prepare_log.setReadOnly(True)
        self.prepare_log.setPlaceholderText("尚未执行实验准备；配置成功后将显示原始实验 ID、克隆实验 ID、Load 前后硬件状态对比及耗时。")
        lay.addWidget(self.prepare_log, 1)

        self.tabs.addTab(tab, "② 实验准备")

    # ------------------------------------------------------------------ Stage 3
    def _build_stage3_tab(self):
        tab = QWidget()
        lay = vbox(tab, spacing=6, margins=(8, 8, 8, 8))

        warn = label(
            "安全提示：ZEN 原生 Tile Scan（RunExperiment）内部会直接调度载台运动，工作站原有逐点安全 Z 保护不能自动覆盖该内部运动。"
            "首次验证仅限小区域（约 2×2 视野，≤10000×10000 µm），无电动 XY 设备禁止启动；失败后不自动降级为 RunSnap 或逐点扫描。",
            wrap=True,
        )
        warn.setStyleSheet(
            f"background:{theme.WARN_SOFT}; color:{theme.WARN}; border:1px solid {theme.WARN_LINE}; "
            f"border-radius:5px; padding:5px 8px; font-size:11.5px;"
        )
        lay.addWidget(warn)

        ctrl = QWidget()
        cl = hbox(ctrl, spacing=8, margins=0)
        cl.addWidget(label("输出目录", role="muted"))
        default_out = str(
            self.app.preferences.data.get(
                "image_output", self.app.data_root.parent / "measurement-images"
            )
        )
        self.output_dir_edit = QLineEdit(default_out)
        cl.addWidget(self.output_dir_edit, 2)
        browse = QPushButton("浏览…", clicked=self._choose_output_dir)
        cl.addWidget(browse)
        cl.addWidget(label("超时(s)", role="muted"))
        self.timeout_spin = QDoubleSpinBox()
        self.timeout_spin.setRange(5, 3600)
        self.timeout_spin.setValue(120)
        cl.addWidget(self.timeout_spin)
        lay.addWidget(ctrl)

        confirm_row = QWidget()
        crl = hbox(confirm_row, spacing=8, margins=0)
        self.scan_confirm_box = QCheckBox(
            "已确认具备电动 XY、物镜与夹具间隙安全、矩形覆盖边缘扩展后的 XY/Z 运动包络安全"
        )
        crl.addWidget(self.scan_confirm_box, 1)
        self.start_trial_button = QPushButton("开始小区域试扫", clicked=self.run_trial)
        self.start_trial_button.setObjectName("primary")
        crl.addWidget(self.start_trial_button)
        self.open_dir_button = QPushButton("打开输出目录", clicked=self._open_output_dir)
        self.open_dir_button.setEnabled(False)
        crl.addWidget(self.open_dir_button)
        self.open_navmap_button = QPushButton("在导航地图中打开", clicked=self._open_in_navmap)
        self.open_navmap_button.setEnabled(False)
        crl.addWidget(self.open_navmap_button)
        lay.addWidget(confirm_row)

        split = QSplitter(Qt.Horizontal)
        lay.addWidget(split, 1)

        # Left: tile table + timing summary
        left = QWidget()
        ll = vbox(left, spacing=6, margins=0)
        self.tile_table = QTableWidget(0, 6)
        self.tile_table.setHorizontalHeaderLabels(
            ["图块", "X/µm", "Y/µm", "Z/µm", "尺寸", "状态"]
        )
        self.tile_table.verticalHeader().setVisible(False)
        self.tile_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tile_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.tile_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tile_table.itemSelectionChanged.connect(self._on_tile_selected)
        ll.addWidget(self.tile_table, 2)

        self.timing_view = QPlainTextEdit()
        self.timing_view.setReadOnly(True)
        self.timing_view.setMaximumHeight(165)
        self.timing_view.setPlaceholderText("扫描耗时统计、完整性核验结论及 30×30 mm 导航地图估算耗时将显示在此处。")
        ll.addWidget(self.timing_view, 1)
        split.addWidget(left)

        # Right: selected tile lossless grayscale preview + metadata
        right = Card("图块原始灰度预览（保持原始宽高比，磁盘保存原始位深）")
        self.preview_label = QLabel("运行小区域试扫后，选中左侧图块查看原始灰度图")
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setMinimumSize(280, 220)
        self.preview_label.setStyleSheet(
            f"background:#111827; color:#94a3b8; border-radius:4px;"
        )
        right.add(self.preview_label)
        self.tile_meta_label = label("", role="muted", wrap=True)
        self.tile_meta_label.setStyleSheet("font-size:11.5px;")
        right.add(self.tile_meta_label)
        split.addWidget(right)
        split.setSizes([580, 420])

        self.tabs.addTab(tab, "③ 小区域试扫与数据")

    # ------------------------------------------------------------------ Helpers
    def _workflow(self):
        return self.app.workflow

    def _device(self):
        w = self._workflow()
        return w.device if w is not None else None

    def _refresh_header(self):
        w = self._workflow()
        locked = self.app.locked()
        if w is None:
            self.device_pill.set_kind("mute", "未连接")
        elif locked:
            self.device_pill.set_kind("bad", "Recovery Lock")
        elif w.simulated:
            xy_txt = "有 XY" if w.xy_enabled else "无 XY"
            self.device_pill.set_kind("warn", f"模拟设备 · {xy_txt}")
        else:
            xy_txt = "有 XY" if w.xy_enabled else "无 XY"
            self.device_pill.set_kind("ok", f"现场设备 · {xy_txt}")

        busy = self._busy or bool(w and w.busy)
        self.probe_button.setEnabled(not busy)
        self.read_xy_button.setEnabled(not busy and bool(w and w.xy_enabled))
        self.read_z_button.setEnabled(not busy and w is not None)
        self.prepare_button.setEnabled(not busy and w is not None and not locked)
        self.start_trial_button.setEnabled(
            not busy
            and w is not None
            and not locked
            and bool(w.xy_enabled)
            and self._prepared is not None
        )

    def _invalidate_prepared(self, *_):
        if self._prepared is not None:
            self._prepared = None
            self.status_banner.setText("参数已修改，之前的克隆实验准备已失效，请重新执行阶段②。")
            self._refresh_header()

    def _choose_output_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择 Tile Scan 输出目录")
        if path:
            self.output_dir_edit.setText(path)

    def _open_output_dir(self):
        if not self._trial_report or not self._trial_report.get("output_dir"):
            return
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(self._trial_report["output_dir"]))

    def request_stop(self):
        self._active_token = None
        w = self._workflow()
        if w and w.busy:
            w.stop()
            self.status_banner.setText(
                "已发送停止请求（软件停止不等于硬件急停），请等待当前调用返回并在设备端核实物理停止状态。"
            )
        else:
            self.status_banner.setText("当前无进行中的 Tile Scan 任务；已取消待执行请求。")
        self._refresh_header()

    def _launch_task(self, tag, fn, *, read_only: bool):
        w = self._workflow()
        if w is None:
            self.status_banner.setText("尚未连接设备，请先在「设备」页面连接现场设备或载入离线演示。")
            return False
        if self._busy or w.busy:
            self.status_banner.setText("已有设备任务正在执行，不能叠加启动。")
            return False
        token = uuid4().hex
        self._active_token = token
        self._busy = True
        self._refresh_header()

        def worker():
            try:
                res = fn(w)
                self._pending_results.append((tag, token, True, res))
            except Exception as exc:
                self._pending_results.append((tag, token, False, exc))

        try:
            w._launch(worker, kind="read_only" if read_only else "action")
        except Exception as exc:
            self._busy = False
            self._active_token = None
            self.status_banner.setText(f"无法启动操作：{exc}")
            self._refresh_header()
            return False
        return True

    def _drain_results(self):
        if not self._pending_results:
            return
        items = list(self._pending_results)
        self._pending_results.clear()
        for tag, token, ok, payload in items:
            self._busy = False
            if token != self._active_token or not self.isVisible():
                self._refresh_header()
                continue
            self._active_token = None
            if not ok:
                self.status_banner.setText(f"操作失败：{payload}")
                if tag == "prepare":
                    self.prepare_log.setPlainText(f"实验准备失败：\n{payload}")
                elif tag == "trial":
                    self.timing_view.setPlainText(f"试扫失败：\n{payload}")
                self._refresh_header()
                continue
            if tag == "probe":
                self._on_probe_done(payload)
            elif tag == "read_xy":
                self.center_x_edit.setText(f"{payload[0] * 1e6:.2f}")
                self.center_y_edit.setText(f"{payload[1] * 1e6:.2f}")
                self.status_banner.setText("已只读读取当前 XY 坐标（未移动设备）。")
            elif tag == "read_z":
                self.z_edit.setText(f"{payload * 1e6:.2f}")
                self.status_banner.setText("已只读读取当前 Z 坐标（未移动设备）。")
            elif tag == "prepare":
                self._on_prepare_done(payload)
            elif tag == "trial":
                self._on_trial_done(payload)
            self._refresh_header()

    # ------------------------------------------------------------------ Actions
    def run_probe(self):
        locked = self.app.locked()
        w = self._workflow()
        if w is None:
            # Allow offline report of disconnected state cleanly
            report = probe_tile_scan_capabilities(None, recovery_locked=locked)
            self._on_probe_done(report)
            return
        self.status_banner.setText("正在执行只读接口检测（不加载实验、不运动）…")
        self._launch_task(
            "probe",
            lambda wf: probe_tile_scan_capabilities(wf.device, recovery_locked=locked),
            read_only=True,
        )

    def _on_probe_done(self, report):
        self._probe_report = report
        matrix = report.get("matrix", [])
        self.matrix_table.setRowCount(len(matrix))
        for r, row in enumerate(matrix):
            self.matrix_table.setItem(r, 0, QTableWidgetItem(str(row["item"])))
            self.matrix_table.setItem(r, 1, QTableWidgetItem(str(row["result"])))
            self.matrix_table.setItem(r, 2, QTableWidgetItem(str(row["note"])))
        self.copy_probe_button.setEnabled(True)
        self.export_probe_button.setEnabled(True)
        sim_tag = "【模拟设备·非现场】" if report.get("simulated") else "【现场设备】"
        svc = report.get("active_tiles_service") or "未发现已注册 TilesService"
        self.probe_summary.setText(
            f"{sim_tag} 只读检测完成（耗时 {report.get('elapsed_s', 0):.3f} s）· "
            f"活动 TilesService：{svc} · 写操作调用次数：0"
        )
        self.status_banner.setText("阶段①只读接口检测完成；未执行任何 Load/Clone/Clear/运动/采集。")

    def copy_probe(self):
        if not self._probe_report:
            return
        lines = [
            f"{r['item']}\t{r['result']}\t{r['note']}"
            for r in self._probe_report.get("matrix", [])
        ]
        QApplication.clipboard().setText("\n".join(lines))
        self.status_banner.setText("已复制能力矩阵到剪贴板。")

    def export_probe(self):
        if not self._probe_report:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 Tile Scan 能力检测报告", "tile_scan_capability_report.json", "JSON (*.json)"
        )
        if not path:
            return
        try:
            write_json(Path(path), self._probe_report)
            self.status_banner.setText(f"已导出能力检测报告：{path}")
        except OSError as exc:
            self.status_banner.setText(f"导出失败：{exc}")

    def read_current_xy(self):
        self._launch_task("read_xy", lambda wf: wf.device.read_xy(), read_only=True)

    def read_current_z(self):
        self._launch_task("read_z", lambda wf: wf.device.read_z(), read_only=True)

    def run_prepare(self):
        if self.app.locked():
            self.status_banner.setText("设备处于 Recovery Lock 状态，禁止执行实验准备。")
            return
        if not self.load_confirm_box.isChecked():
            self.status_banner.setText("请先勾选 Load 风险人工确认后再执行阶段②。")
            return
        try:
            cx = float(self.center_x_edit.text().strip())
            cy = float(self.center_y_edit.text().strip())
            cz = float(self.z_edit.text().strip())
            w_um = float(self.width_edit.text().strip())
            h_um = float(self.height_edit.text().strip())
        except ValueError:
            self.status_banner.setText("请填写有效的 µm 数值坐标与扫描区域尺寸。")
            return
        name = self.exp_name_edit.text().strip()
        self.status_banner.setText("正在执行阶段②：Load → IsTiles → Clone → Clear(克隆) → AddRectangleTileRegion…")
        self._launch_task(
            "prepare",
            lambda wf: prepare_tile_experiment(
                wf.device,
                experiment_name=name,
                center_x_um=cx,
                center_y_um=cy,
                z_um=cz,
                width_um=w_um,
                height_um=h_um,
                load_confirmed=True,
                recovery_locked=self.app.locked(),
            ),
            read_only=False,
        )

    def _on_prepare_done(self, prepared):
        self._prepared = prepared
        lines = [
            "阶段②完成：克隆实验已准备就绪（尚未启动扫描，参数配置成功不等于实际扫描成功）",
            f"数据来源：{'模拟设备（非现场）' if prepared.get('simulated') else '现场 ZEN Gateway'}",
            f"使用服务：{prepared.get('tiles_service_used')}",
            f"原始实验：{prepared.get('original_experiment_name')} (ID: {prepared.get('original_experiment_id')})",
            f"克隆实验 ID：{prepared.get('cloned_experiment_id')}（仅对此克隆执行 Clear 与矩形配置）",
            f"矩形区域 (µm)：中心 ({prepared['region_um']['center_x_um']:g}, {prepared['region_um']['center_y_um']:g})，"
            f"尺寸 {prepared['region_um']['width_um']:g} × {prepared['region_um']['height_um']:g}，Z = {prepared['region_um']['z_um']:g}",
            f"API 长度参数 (m)：center=({prepared['region_m']['center_x']:.6f}, {prepared['region_m']['center_y']:.6f})，"
            f"size=({prepared['region_m']['width']:.6f}, {prepared['region_m']['height']:.6f})，z={prepared['region_m']['z']:.6f}",
            f"耗时 (s)：Load={prepared['timings_s'].get('load_s')}，Clone={prepared['timings_s'].get('clone_s')}，"
            f"Clear={prepared['timings_s'].get('clear_s')}，矩形配置={prepared['timings_s'].get('tile_region_config_s')}",
        ]
        if prepared.get("warnings"):
            lines.append("")
            lines.extend(prepared["warnings"])
        self.prepare_log.setPlainText("\n".join(lines))
        self.status_banner.setText("阶段②实验准备完成（停留在准备完成状态，请切换至阶段③并人工点击「开始小区域试扫」）。")

    def run_trial(self):
        if self.app.locked():
            self.status_banner.setText("设备处于 Recovery Lock 状态，禁止启动 Tile Scan。")
            return
        w = self._workflow()
        if w is None or not w.xy_enabled:
            self.status_banner.setText("无电动 XY 设备禁止启动实际 Tile Scan。")
            return
        if self._prepared is None:
            self.status_banner.setText("请先完成阶段②「实验准备」。")
            return
        if not self.scan_confirm_box.isChecked():
            self.status_banner.setText("请先勾选阶段③原生 Tile Scan 运动包络安全确认。")
            return
        out_dir = self.output_dir_edit.text().strip()
        timeout_s = float(self.timeout_spin.value())
        prepared = dict(self._prepared)
        self.status_banner.setText("正在执行阶段③小区域 Tile Scan 试扫（MonitorExperiment + RunExperiment）…")
        self._launch_task(
            "trial",
            lambda wf: run_tile_scan_trial(
                wf.device,
                prepared,
                output_dir=out_dir,
                timeout_s=timeout_s,
                stop_event=wf._stop,
                recovery_locked=self.app.locked(),
                safety_confirmed=True,
            ),
            read_only=False,
        )

    def _on_trial_done(self, report):
        self._trial_report = report
        if report.get("requires_recovery_verification"):
            w = self._workflow()
            if w is not None:
                w.state = "设备状态待确认"
            self.app.refresh_ui()

        tiles = report.get("tiles", [])
        self.tile_table.setRowCount(len(tiles))
        for r, t in enumerate(tiles):
            self.tile_table.setItem(r, 0, QTableWidgetItem(str(t["tile_id"])))
            self.tile_table.setItem(
                r, 1, QTableWidgetItem("" if t["x_um"] is None else f"{t['x_um']:.1f}")
            )
            self.tile_table.setItem(
                r, 2, QTableWidgetItem("" if t["y_um"] is None else f"{t['y_um']:.1f}")
            )
            self.tile_table.setItem(
                r, 3, QTableWidgetItem("" if t["z_um"] is None else f"{t['z_um']:.1f}")
            )
            self.tile_table.setItem(
                r, 4, QTableWidgetItem(f"{t['width']}×{t['height']}")
            )
            self.tile_table.setItem(r, 5, QTableWidgetItem(str(t["status"])))

        tm = report.get("timings_s", {})
        verdict_map = {
            "complete": "完整通过（所有图块、坐标、标定与落盘均已核验）",
            "partial": "部分成功（存在缺块/重复/异常或保存问题，见下方明细）",
            "unverified": "未验证（未获得完整有效图块）",
            "stopped": "已停止（请单独核验设备物理停止状态）",
            "failed": "失败（设备状态待核验）",
        }
        lines = [
            f"结论：{verdict_map.get(report.get('verdict'), report.get('verdict'))}",
            f"数据来源：{report.get('data_source')} · 图块收到 {report.get('received_tiles_count')} 个（预期：{report.get('expected_tiles')}）",
            f"输出目录：{report.get('output_dir')}（文件保存：{report.get('file_save_status')}）",
            f"耗时 (s)：订阅={tm.get('stream_subscribe_s')}，RunRPC返回={tm.get('run_experiment_rpc_s')}，"
            f"首图={tm.get('first_frame_s')}，平均图块间隔={tm.get('mean_tile_interval_s')}，"
            f"实际实验总耗时={tm.get('actual_experiment_s')}，落盘={tm.get('disk_save_s')}，总计={tm.get('total_test_s')}",
        ]
        if report.get("estimate_30x30mm"):
            est = report["estimate_30x30mm"]
            lines.append(
                f"30×30 mm 导航估算（{est['assumed_tiles']} 图块）：约 {est['estimated_total_s']} s — {est['note']}"
            )
        if report.get("zen_image_output_path"):
            lines.append(f"ZEN 输出路径：{report['zen_image_output_path']}")
        if report.get("issues"):
            lines.append("异常/诊断说明：")
            for issue in report["issues"]:
                lines.append("  • " + str(issue))
        self.timing_view.setPlainText("\n".join(lines))
        self.open_dir_button.setEnabled(bool(report.get("output_dir")))
        self.open_navmap_button.setEnabled(bool(report.get("output_dir")) and bool(tiles))
        self.status_banner.setText(
            f"阶段③结束：{report.get('verdict')} · 收到 {len(tiles)} 个图块。"
        )
        if tiles:
            self.tile_table.selectRow(0)

    def _open_in_navmap(self):
        if not self._trial_report:
            return
        out_dir = self._trial_report.get("output_dir")
        if out_dir and hasattr(self.app, "open_in_navmap"):
            self.app.open_in_navmap(out_dir)
            self.accept()

    def _on_tile_selected(self):
        if not self._trial_report:
            return
        row = self.tile_table.currentRow()
        tiles = self._trial_report.get("tiles", [])
        if not (0 <= row < len(tiles)):
            return
        t = tiles[row]
        path = t.get("path")
        self.tile_meta_label.setText(
            f"{t['tile_id']} (m={t['m_index']}) · {t['width']}×{t['height']} · {t['bit_depth']} · "
            f"X={t['x_um']} µm, Y={t['y_um']} µm, Z={t['z_um']} µm · 到达 {t['arrival_s']} s"
        )
        if not path or not Path(path).exists():
            self.preview_label.clear()
            self.preview_label.setText("该图块未生成 TIFF 文件")
            return
        try:
            import numpy as np
            import tifffile

            data = tifffile.imread(path)
            if data.ndim == 2:
                # Display-only contrast stretch; raw file on disk keeps original bit depth untouched.
                lo, hi = np.percentile(data, [1, 99])
                span = max(float(hi - lo), 1.0)
                disp = np.ascontiguousarray(
                    np.clip((data.astype(np.float64) - lo) / span * 255.0, 0, 255).astype(np.uint8)
                )
                qimg = QImage(
                    disp.data, disp.shape[1], disp.shape[0], disp.strides[0], QImage.Format_Grayscale8
                ).copy()
            else:
                disp = np.ascontiguousarray(data.astype(np.uint8))
                qimg = QImage(
                    disp.data, disp.shape[1], disp.shape[0], disp.strides[0], QImage.Format_RGB888
                ).copy()
            self.preview_label.setPixmap(
                QPixmap.fromImage(qimg).scaled(
                    max(240, self.preview_label.width() - 8),
                    max(180, self.preview_label.height() - 8),
                    Qt.KeepAspectRatio,
                    Qt.SmoothTransformation,
                )
            )
        except Exception as exc:
            self.preview_label.clear()
            self.preview_label.setText(f"预览加载失败：{exc}")

    def closeEvent(self, event):
        self._active_token = None
        self._poll_timer.stop()
        super().closeEvent(event)
