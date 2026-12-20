"""Preview never authorizes motion. Runtime plots belong to the current run."""

from copy import deepcopy
from pathlib import Path
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap, QImage
from PySide6.QtWidgets import (
    QWidget,
    QComboBox,
    QLineEdit,
    QPushButton,
    QCheckBox,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QLabel,
    QFileDialog,
    QHeaderView,
    QScrollArea,
)
from matplotlib.figure import Figure
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from zen_steps import (
    migrate_program,
    validate_program,
    preview_program,
    capability_issues,
    flatten,
    CATALOG,
)
from zen_records import canonical_sha256
from ..widgets import Card, hbox, vbox, label
from .. import theme
from .device import _page


class MeasurementView(QWidget):
    def __init__(self):
        super().__init__()
        layout = vbox(self, margins=0)
        self.selector = QComboBox()
        layout.addWidget(self.selector)
        import matplotlib

        matplotlib.rcParams["font.sans-serif"] = [
            "Microsoft YaHei",
            "Noto Sans CJK SC",
            "Noto Sans CJK JP",
            "DejaVu Sans",
        ]
        self.metrics = label("Rx — µrad     Ry — µrad     RMS — µm", wrap=True)
        layout.addWidget(self.metrics)
        self.figure = Figure(figsize=(5, 6))
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(480)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidget(self.canvas)
        layout.addWidget(scroll, 1)
        self.planned = {}
        self.samples = {}
        self.results = {}
        self.selector.currentIndexChanged.connect(self.redraw)
        self.redraw()

    def configure(self, body, reset=False):
        old = self.selector.currentData()
        self.planned = {
            n["step_id"]: n
            for _, n in flatten(body.get("program_steps", []))
            if n["kind"] == "measure_angle"
        }
        if reset:
            self.samples = {}
            self.results = {}
            self.metrics.setText("Rx — µrad     Ry — µrad     RMS — µm")
        self.selector.blockSignals(True)
        self.selector.clear()
        for sid, n in self.planned.items():
            self.selector.addItem(n["label"] + " · " + sid, sid)
        self.selector.setCurrentIndex(max(0, self.selector.findData(old)))
        self.selector.blockSignals(False)
        self.redraw()

    def begin(self, data):
        self.samples[data["step_id"]] = []
        self.results.pop(data["step_id"], None)
        self.metrics.setText("正在采集本次测角点，拟合结果待完成")
        i = self.selector.findData(data["step_id"])
        if i >= 0:
            self.selector.setCurrentIndex(i)
        self.redraw()

    def append(self, data):
        self.samples.setdefault(data["step_id"], []).append(data)
        self.redraw()

    def set_results(self, angle_results, fallback=None):
        self.results = {}
        for path, res in (angle_results or {}).items():
            sid = path.split("/")[-1]
            self.results[sid] = res
        if fallback and not self.results and self.selector.currentData():
            self.results[self.selector.currentData()] = fallback
        self._refresh_metrics()

    def _refresh_metrics(self):
        sid = self.selector.currentData()
        res = self.results.get(sid)
        if res:
            extra = (
                f"    ROI {res['roi_sample_count']}"
                if res.get("scan_mode") == "zstack" and res.get("roi_sample_count")
                else ""
            )
            if res.get("fit_source") == "stage_points":
                extra += " · 设备点位拟合"
            elif res.get("fit_source") == "registered_roi":
                extra += " · 已配准 ROI 拟合"
            self.metrics.setText(
                f"Rx {res['rx_urad']:+.3f} µrad    Ry {res['ry_urad']:+.3f} µrad    RMS {res['rms_m']*1e6:.3f} µm{extra}"
            )
        elif self.samples.get(sid):
            self.metrics.setText("正在采集本次测角点，拟合结果待完成")
        else:
            self.metrics.setText("Rx — µrad     Ry — µrad     RMS — µm")

    def redraw(self, *_):
        self._refresh_metrics()
        self.figure.clear()
        # Fixed boxes: the 3D axes ignore tight layout and used to print their
        # title over the XY plot's axis label on short windows.
        path = self.figure.add_axes((0.14, 0.60, 0.80, 0.33))
        scatter = self.figure.add_axes((0.10, 0.03, 0.80, 0.42), projection="3d")
        path.set_title("扫描路径 · XY", fontsize=11)
        path.set_xlabel("X · µm")
        path.set_ylabel("Y · µm")
        path.grid(alpha=0.2)
        sid = self.selector.currentData()
        points = []
        for row in self.planned.get(sid, {}).get("params", {}).get("points_um", []):
            try:
                points.append((float(row[0]), float(row[1])))
            except (ValueError, TypeError, IndexError):
                pass
        if points:
            xs, ys = zip(*points)
            params = self.planned.get(sid, {}).get("params", {})
            pre = sorted(i for i in params.get("prescan_indices", []) if 0 <= i < len(points)) if params.get("predict_plane") else []
            order = pre + [i for i in range(len(points)) if i not in pre]
            path.plot([points[i][0] for i in order], [points[i][1] for i in order], "o--", color="#94a3b8", markersize=4)
            for i, (x, y) in enumerate(points, 1):
                path.annotate(
                    str(i),
                    (x, y),
                    xytext=(4, 4),
                    textcoords="offset points",
                    fontsize=8,
                )
            path.set_aspect("equal", adjustable="datalim")
        params = self.planned.get(sid, {}).get("params", {})
        if params.get("predict_plane"):
            selected = [points[i] for i in params.get("prescan_indices", []) if 0 <= i < len(points)]
            if selected:
                path.scatter(*zip(*selected), marker="s", facecolors="none", edgecolors="#d97706", s=90, label="预扫描")
                path.legend(fontsize=8)
        samples = self.samples.get(sid, [])
        if samples:
            path.plot([p["x_um"] for p in samples], [p["y_um"] for p in samples], color="#2563eb", alpha=.5)
            path.scatter(
                [p["x_um"] for p in samples],
                [p["y_um"] for p in samples],
                c="#2563eb",
                s=30,
                zorder=3,
            )
            scatter.scatter(
                [p["x_um"] for p in samples],
                [p["y_um"] for p in samples],
                [p["z_um"] for p in samples],
                c=[p["z_um"] for p in samples],
                cmap="viridis",
                s=26,
            )
        else:
            scatter.text2D(
                0.12,
                0.5,
                "尚无本次实测 Z 数据",
                transform=scatter.transAxes,
                color="#64748b",
            )
        scatter.set_title(f"实测 Z 散点 · {len(samples)} 点", fontsize=11)
        scatter.set_xlabel("X · µm")
        scatter.set_ylabel("Y · µm")
        scatter.set_zlabel("Z · µm")
        scatter.tick_params(labelsize=8)
        self.canvas.draw_idle()


class MarkView(QWidget):
    def __init__(self):
        super().__init__()
        layout = vbox(self, margins=0)
        self.selector = QComboBox()
        layout.addWidget(self.selector)
        self.frames = {}
        self.pictures = {}
        self.labels = {}
        body = QWidget()
        bl = hbox(body, margins=0)
        for layer, title in [("upper", "上 mark"), ("lower", "下 mark")]:
            panel = Card(title)
            pic = QLabel("本次尚未采集")
            pic.setAlignment(Qt.AlignCenter)
            pic.setMinimumSize(110, 180)
            panel.add(pic)
            status = label("等待采集", wrap=True)
            panel.add(status)
            bl.addWidget(panel)
            self.pictures[layer] = pic
            self.labels[layer] = status
        layout.addWidget(body, 1)
        self.selector.currentIndexChanged.connect(self.show_pair)
        self.follow = QCheckBox("跟随最新图像对")
        self.follow.setChecked(True)
        self.follow.toggled.connect(self.follow_pair)
        self.selector.activated.connect(lambda _: self.follow.setChecked(False))
        layout.addWidget(self.follow)

    def follow_pair(self, enabled):
        if enabled and self.frames:
            self.selector.setCurrentIndex(self.selector.findData(self.latest_pair))

    def clear(self):
        self.frames = {}
        self.follow.setChecked(True)
        self.selector.clear()
        self.show_pair()

    def accept(self, data):
        key = data.get("context", "") + data["pair_id"]
        self.frames.setdefault(key, {})[data["layer"]] = data
        if self.selector.findData(key) < 0:
            self.selector.addItem(key, key)
        self.latest_pair = key
        self.follow_pair(self.follow.isChecked())
        self.show_pair()

    def show_pair(self, *_):
        pair = self.frames.get(self.selector.currentData(), {})
        for layer in ("upper", "lower"):
            item = pair.get(layer)
            if not item:
                self.pictures[layer].clear()
                self.pictures[layer].setText("本次尚未采集")
                self.labels[layer].setText("等待采集")
                continue
            try:
                import tifffile, numpy as np

                data = tifffile.imread(item["path"])
                low, high = np.percentile(data, [1, 99])
                array = np.ascontiguousarray(
                    np.clip(
                        (data.astype(float) - low) / max(high - low, 1) * 255, 0, 255
                    ).astype("uint8")
                )
                if array.ndim != 2:
                    raise ValueError("预览仅支持单通道")
                q = QImage(
                    array.data,
                    array.shape[1],
                    array.shape[0],
                    array.strides[0],
                    QImage.Format_Grayscale8,
                ).copy()
                self.pictures[layer].setPixmap(
                    QPixmap.fromImage(q).scaled(
                        max(100, self.pictures[layer].width()),
                        max(100, self.pictures[layer].height()),
                        Qt.KeepAspectRatio,
                        Qt.SmoothTransformation,
                    )
                )
                self.labels[layer].setText(
                    f"已保存 · Z {item['z_um']:.3f} µm\n{item['experiment']}\n{Path(item['path']).name}"
                )
                self.pictures[layer].setToolTip(item["path"])
            except (OSError, ValueError) as e:
                self.pictures[layer].setText("预览不可用")
                self.labels[layer].setText(str(e))


class RunCenter(QWidget):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self._selection = None
        self._checked = None
        self._scope = None
        self._from_here = False
        self._height_preview = False
        self._body = None
        self._display_hash = None
        self._recorded = False
        self._running_id = None
        self._tree_items = {}
        self._verdict_kind = "idle"
        from PySide6.QtWidgets import QFrame, QFormLayout, QToolButton, QSizePolicy

        layout_prefs = app.preferences.data.get("run_layout", {})
        if not isinstance(layout_prefs, dict):
            layout_prefs = {}
        self._task_width = int(layout_prefs.get("task_width", 248))
        self._task_width = max(220, min(420, self._task_width))
        self._task_collapsed = bool(layout_prefs.get("task_collapsed", False))

        lay = vbox(self, spacing=5, margins=(8, 6, 8, 5))
        head_row = QWidget()
        head_row.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        head = hbox(head_row, spacing=6, margins=0)
        for title, fn in [
            ("查看配方", self.edit_selected),
            ("离线演示", self.demo),
        ]:
            head.addWidget(QPushButton(title, clicked=fn))
        self.test_mode_badge = label("", wrap=False)
        self.test_mode_badge.setStyleSheet(
            f"background:{theme.WARN_SOFT}; color:{theme.WARN}; "
            f"border:1px solid {theme.WARN_LINE}; border-radius:4px; "
            f"padding:2px 8px; font-size:11.5px; font-weight:600;"
        )
        self.test_mode_badge.hide()
        head.addWidget(self.test_mode_badge)
        self.clear_scope_button = QPushButton("恢复完整配方", clicked=self.clear_scope)
        self.clear_scope_button.hide()
        head.addWidget(self.clear_scope_button)
        head.addStretch(1)
        # Share the always-visible topbar stop button to avoid duplicate stop controls.
        self.stop_button = app.stop_button
        self.plan_toggle = QPushButton("任务详情")
        self.plan_toggle.setCheckable(True)
        self.plan_toggle.setChecked(False)
        head.addWidget(self.plan_toggle)
        lay.addWidget(head_row)

        # Always-visible error/interlock alert banner (stays visible even when task panel is collapsed or wide).
        self.alert_banner = QFrame()
        self.alert_banner.setObjectName("alertBanner")
        self.alert_banner.setStyleSheet(
            f"QFrame#alertBanner {{ background:{theme.BAD_SOFT}; border:1px solid {theme.BAD_LINE}; "
            f"border-radius:6px; }}"
        )
        ab_row = hbox(self.alert_banner, spacing=8, margins=(8, 5, 8, 5))
        self.alert_text = label("", wrap=True)
        self.alert_text.setStyleSheet(f"color:{theme.BAD}; font-size:12px; font-weight:600; border:none;")
        ab_row.addWidget(self.alert_text, 1)
        self.alert_action = QPushButton()
        self.alert_action.clicked.connect(
            lambda: self._next_action_cb() if self._next_action_cb else None
        )
        self.alert_action.hide()
        ab_row.addWidget(self.alert_action)
        self.alert_retry = QPushButton("重新检查", clicked=self.preflight)
        ab_row.addWidget(self.alert_retry)
        self.alert_banner.hide()
        lay.addWidget(self.alert_banner)

        body_row = QWidget()
        body_lay = hbox(body_row, spacing=5, margins=0)
        lay.addWidget(body_row, 1)

        # Collapsed 28px restore rail for the left task panel.
        self.task_rail = QFrame()
        self.task_rail.setObjectName("taskRail")
        self.task_rail.setFixedWidth(28)
        rail_lay = vbox(self.task_rail, spacing=6, margins=(2, 6, 2, 6))
        self.expand_task_button = QToolButton()
        self.expand_task_button.setObjectName("collapseBtn")
        self.expand_task_button.setText("▶")
        self.expand_task_button.setToolTip("展开左侧任务配置栏")
        self.expand_task_button.setFixedSize(22, 24)
        self.expand_task_button.clicked.connect(lambda: self.set_task_collapsed(False))
        rail_lay.addWidget(self.expand_task_button, 0, Qt.AlignHCenter)
        rail_text = label("任\n务", role="muted")
        rail_text.setAlignment(Qt.AlignCenter)
        rail_text.setStyleSheet("font-size:11px;")
        rail_lay.addWidget(rail_text)
        rail_lay.addStretch(1)
        body_lay.addWidget(self.task_rail)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        self.split = split
        body_lay.addWidget(split, 1)

        # Left task panel (compact, vertically scrollable, no horizontal scrollbar).
        left = QFrame()
        left.setObjectName("panel")
        ll = vbox(left, spacing=5, margins=(8, 7, 8, 7))
        task_head = QWidget()
        th_lay = hbox(task_head, spacing=4, margins=0)
        th_lay.addWidget(label("本次测量", role="h3"))
        th_lay.addStretch(1)
        self.collapse_task_button = QToolButton()
        self.collapse_task_button.setObjectName("collapseBtn")
        self.collapse_task_button.setText("◀")
        self.collapse_task_button.setToolTip("收起左侧任务配置栏")
        self.collapse_task_button.setFixedSize(22, 22)
        self.collapse_task_button.clicked.connect(lambda: self.set_task_collapsed(True))
        th_lay.addWidget(self.collapse_task_button)
        ll.addWidget(task_head)

        self.recipe_search = QLineEdit()
        self.recipe_search.setPlaceholderText("搜索测量配方…")
        self.recipe_search.setClearButtonEnabled(True)
        self.recipe_search.textChanged.connect(self._filter_recipes)
        ll.addWidget(self.recipe_search)

        self.recipes = QComboBox()
        self.recipes.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.recipes.setMinimumContentsLength(10)
        self.recipes.currentIndexChanged.connect(self.selection_changed)
        ll.addWidget(self.recipes)

        self.mode = QComboBox()
        self.mode.addItem("日常测量", "production")
        self.mode.addItem("测试配方", "engineering")
        self.mode.addItem("离线演示", "simulation")
        self.mode.currentIndexChanged.connect(self._on_mode_changed)
        self.mode.hide()
        ll.addWidget(self.mode)

        self.version_label = label("请选择配方", role="muted", wrap=True)
        self.version_label.setStyleSheet("font-size:11.5px;")
        ll.addWidget(self.version_label)
        self.summary = label("", role="muted", wrap=True)
        self.summary.setStyleSheet(
            f"font-size:11.5px; background:{theme.INSET}; border:1px solid {theme.LINE}; "
            f"border-radius:4px; padding:4px 6px;"
        )
        ll.addWidget(self.summary)

        identity = QWidget()
        form = QFormLayout(identity)
        form.setContentsMargins(0, 2, 0, 2)
        form.setHorizontalSpacing(6)
        form.setVerticalSpacing(4)
        form.addRow("产品编号", app.sample_edit)
        form.addRow("操作员", app.operator_edit)
        ll.addWidget(identity)

        self.output = QLineEdit(
            str(
                app.preferences.data.get(
                    "image_output", app.data_root.parent / "measurement-images"
                )
            )
        )
        self.output.setToolTip("图像与测量数据输出目录：\n" + self.output.text())
        self.output.textChanged.connect(self._output_text_changed)
        output_row = QWidget()
        orow = hbox(output_row, spacing=4, margins=0)
        orow.addWidget(label("输出目录", role="muted"))
        orow.addWidget(self.output, 1)
        browse_btn = QPushButton("…", clicked=self.choose_output, toolTip="选择图像输出目录")
        browse_btn.setFixedWidth(28)
        orow.addWidget(browse_btn)
        ll.addWidget(output_row)

        self.include_mip = QCheckBox("本次同时输出 MIP 与融合图")
        self.include_mip.setChecked(True)
        self.include_mip.setToolTip("关闭后仍保存逐层图像；测高步骤继续计算高度图。独立堆栈仅保存原始层。")
        self.include_mip.toggled.connect(self.invalidate)
        self.include_mip.hide()
        ll.addWidget(self.include_mip)

        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet(f"border:none; border-top:1px solid {theme.LINE}; max-height:1px;")
        ll.addWidget(sep)

        self.path_confirm = QCheckBox("已核对装夹、路径及允许 Z 范围")
        self.load_confirm = QCheckBox("已验证实验不换物镜、不恢复未知位置")
        for c in (self.path_confirm, self.load_confirm):
            c.setStyleSheet("font-size:11.5px;")
            c.toggled.connect(self.refresh_enabled)
            ll.addWidget(c)
        self.status = label("就绪：点击“开始测量”自动检查并启动。", role="muted", wrap=True)
        self.status.setStyleSheet("font-size:11.5px;")
        ll.addWidget(self.status)
        self._next_action_cb = None
        self.next_action = QPushButton()
        self.next_action.clicked.connect(
            lambda: self._next_action_cb() if self._next_action_cb else None
        )
        self.next_action.hide()
        ll.addWidget(self.next_action)

        action_btns = QWidget()
        ab_lay = hbox(action_btns, spacing=6, margins=0)
        self.check_button = QPushButton("执行前检查", clicked=self.preflight)
        self.check_button.hide()
        self.start_button = QPushButton("▶ 开始测量", clicked=lambda: self.start(interactive=True))
        self.start_button.setObjectName("primary")
        self.start_button.setMinimumHeight(34)
        ab_lay.addWidget(self.check_button)
        ab_lay.addWidget(self.start_button, 1)
        ll.addWidget(action_btns)
        ll.addStretch(1)

        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QScrollArea.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        left_scroll.setWidget(left)
        left_scroll.setMinimumWidth(220)
        self.task_scroll = left_scroll
        split.addWidget(left_scroll)

        # Center measurement viewport (flat panel, maximized width & height).
        center = QFrame()
        center.setObjectName("panel")
        center_lay = vbox(center, spacing=4, margins=(6, 5, 6, 5))
        self.center_panel = center
        self.verdict = QLabel()
        self.verdict.setWordWrap(True)
        self.verdict.setTextFormat(Qt.RichText)
        center_lay.addWidget(self.verdict)
        from .height_view import FailedStackButton, HeightView
        self.failed_stack = FailedStackButton()
        center_lay.addWidget(self.failed_stack)

        self.tabs = QTabWidget()
        self.measure = MeasurementView()
        self.marks = MarkView()
        self.tabs.addTab(self.measure, "测角路径")
        self.tabs.addTab(self.marks, "Mark 图像")
        from .run_images import ExportBar, RunImages
        self.mip_preview = RunImages()
        # Wide view shares the exact same browser, with topbar stop control still accessible.
        self.image_page = QWidget()
        normal = vbox(self.image_page, margins=0)
        normal.addWidget(self.mip_preview)
        wide = QWidget()
        expanded = vbox(wide, margins=0)
        lay.addWidget(wide, 1)
        wide.hide()

        def switch_view(on):
            (expanded if on else normal).addWidget(self.mip_preview)
            body_row.setHidden(on)
            wide.setVisible(on)
            self.plan_toggle.setDisabled(on)
            self.mip_preview.show()
            if on:
                self._manual_tab = True

        self.mip_preview.wide.toggled.connect(switch_view)
        self.tabs.currentChanged.connect(
            lambda _: self.mip_preview.wide.setChecked(False)
        )
        self.mip_preview.follow.toggled.connect(self._follow_changed)
        self.heights = HeightView()
        self.tabs.addTab(self.heights, "多面高度")
        self.image_tab = self.tabs.addTab(self.image_page, "图像预览")
        self.tabs.tabBarClicked.connect(self._hold_tab)
        center_lay.addWidget(self.tabs, 1)

        footer = QWidget()
        footer_lay = hbox(footer, spacing=8, margins=(2, 0, 2, 0))
        self.current_action = label("当前动作：等待开始", role="muted", wrap=True)
        self.current_action.setStyleSheet("font-size:12px;")
        footer_lay.addWidget(self.current_action, 1)
        self.exports = ExportBar()
        footer_lay.addWidget(self.exports)
        center_lay.addWidget(footer)
        split.addWidget(center)

        # Right overview panel (collapsed by default).
        right = QFrame()
        right.setObjectName("panel")
        right_lay = vbox(right, spacing=4, margins=(6, 6, 6, 6))
        self.steps = QTreeWidget()
        self.steps.setHeaderLabels(["步骤 / 动作", "状态"])
        self.steps.setMinimumWidth(220)
        self.steps.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.steps.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        from .results_panel import ResultsPanel
        self.overview = ResultsPanel()
        self.side_tabs = QTabWidget()
        self.side_tabs.addTab(self.overview, "测量结果")
        self.side_tabs.addTab(self.steps, "执行计划")
        right_lay.addWidget(self.side_tabs, 1)
        self.result_label = label(self.IDLE_RESULT, wrap=True)
        self.result_label.setStyleSheet("font-size:11.5px;")
        right_lay.addWidget(self.result_label)
        split.addWidget(right)
        split.setSizes([self._task_width, 960, 280])
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setStretchFactor(2, 0)
        split.splitterMoved.connect(self._on_splitter_moved)
        right.hide()
        self.plan_card = right
        self.plan_toggle.toggled.connect(right.setVisible)

        self.set_task_collapsed(self._task_collapsed, persist=False)

        app.sample_edit.textChanged.connect(
            lambda _: self.invalidate(clear_confirmations="path")
        )
        app.operator_edit.textChanged.connect(self.invalidate)
        self.reset_result()

    def _output_text_changed(self, text):
        self.output.setToolTip("图像与测量数据输出目录：\n" + text)
        self.invalidate()

    def _save_layout_prefs(self):
        self.app.preferences.update(
            run_layout={
                "task_width": int(self._task_width),
                "task_collapsed": bool(self._task_collapsed),
            }
        )

    def _on_splitter_moved(self, *_):
        if self._task_collapsed:
            return
        sizes = self.split.sizes()
        if sizes and sizes[0] >= 220:
            self._task_width = min(420, int(sizes[0]))
            self._save_layout_prefs()

    def set_task_collapsed(self, collapsed, *, persist=True):
        self._task_collapsed = bool(collapsed)
        self.task_scroll.setVisible(not self._task_collapsed)
        self.task_rail.setVisible(self._task_collapsed)
        if not self._task_collapsed:
            sizes = self.split.sizes()
            total = sum(sizes) or 1200
            right_w = sizes[2] if len(sizes) > 2 and self.plan_card.isVisible() else 0
            center_w = max(400, total - self._task_width - right_w)
            self.split.setSizes([self._task_width, center_w, right_w or 280])
        if persist:
            self._save_layout_prefs()

    IDLE_RESULT = "任务：未开始\n对位分析：待 SOMA"
    VERDICT_COLORS = {
        "idle": (theme.INSET, theme.MUTED, theme.LINE),
        "run": (theme.ACCENT_SOFT, theme.ACCENT_INK, "#c5d9f5"),
        "ok": (theme.OK_SOFT, theme.OK, "#bfe3d0"),
        "warn": (theme.WARN_SOFT, theme.WARN, theme.WARN_LINE),
        "bad": (theme.BAD_SOFT, theme.BAD, theme.BAD_LINE),
    }

    def set_verdict(self, kind, title, detail="", simulated=False):
        """The one place an operator reads the outcome of the current run."""
        from html import escape

        self._verdict_kind = kind
        bg, ink, line = self.VERDICT_COLORS[kind]
        compact = kind in ("idle", "run")
        size = 12 if compact else 14
        prefix = (
            f'<span style="font-weight:700;color:{theme.WARN}">[离线演示] </span>'
            if simulated
            else ""
        )
        if simulated and not compact:
            prefix = (
                f'<span style="font-size:11.5px;font-weight:700;color:{theme.WARN}">离线演示结果 · 非现场数据</span>'
                f' <span style="color:{theme.MUTED}">|</span> '
            )
        text = f'{prefix}<span style="font-size:{size}px;font-weight:700;color:{ink}">{escape(title)}</span>'
        if detail:
            if compact:
                flat = " · ".join(line.strip() for line in detail.splitlines() if line.strip())
                text += f' <span style="font-size:11.5px;color:{theme.MUTED}">{escape(flat)}</span>'
            else:
                text += f'<div style="font-size:12px;color:{theme.INK};margin-top:2px;">{escape(detail).replace(chr(10), "<br>")}</div>'
        self.verdict.setText(text)
        pad = "4px 8px" if compact else "5px 10px"
        self.verdict.setStyleSheet(
            f"background:{bg}; border:1px solid {line}; border-radius:6px; padding:{pad};"
        )

    def next_step(self):
        """First unmet start condition, as (text, done_flags)."""
        app = self.app
        done = [
            bool(app.workflow),
            bool(self._selection),
            bool(app.sample_edit.text().strip() and app.operator_edit.text().strip()),
            self.path_confirm.isChecked() and self.load_confirm.isChecked(),
        ]
        names = ["连接设备", "选择配方", "填写样品 / 操作员", "勾选两项核对"]
        hints = [
            "先到“设备与手动操作”连接设备，或点右上角“离线演示”。",
            "在左侧“本次任务”选择配方；还没有配方时到“配方管理”新建。",
            "在左侧“本次任务”填写样品 / 批次和操作员。",
            "在“执行前检查”勾选两项现场核对。",
        ]
        strip = " → ".join(
            ("✓ " if ok else f"{i} ") + name
            for i, (ok, name) in enumerate(zip(done, names), 1)
        ) + " → 启动任务"
        pending = [hint for ok, hint in zip(done, hints) if not ok]
        return strip, (pending[0] if pending else "条件已齐备，可以点击“启动任务”。")

    def _hold_tab(self, index):
        if index >= 0:
            self._manual_tab = True

    def _follow_changed(self, enabled):
        self._manual_tab = not enabled

    def reset_result(self, note=""):
        """Forget the previous run on screen; archived records are untouched."""
        self.overview.update_report(self._body, {})
        self.failed_stack.update_report({})
        self._manual_tab = False
        self.mip_preview.wide.setChecked(False)
        self.tabs.setTabVisible(self.image_tab, False)
        self.mip_preview.clear()
        self.exports.reset()
        self.result_label.setText(self.IDLE_RESULT)
        self.current_action.setText("当前动作：等待开始")
        self.current_action.setToolTip("")
        self._verdict_kind = "idle"
        self._idle_note = note
        self.refresh_guide()

    def refresh_guide(self):
        if self._verdict_kind != "idle" or not hasattr(self, "path_confirm"):
            return
        strip, hint = self.next_step()
        note = getattr(self, "_idle_note", "")
        self.set_verdict("idle", "下一步：" + hint, strip + ("\n" + note if note else ""))

    def refresh_identity(self):
        for edit in (self.app.sample_edit, self.app.operator_edit):
            edit.setStyleSheet(
                "" if edit.text().strip() else f"border:1px solid {theme.BAD};"
            )

    def library(self):
        return self.app.pages["recipes"].library

    def _on_mode_changed(self, *_):
        self._update_mode_badge()
        self.invalidate(clear_confirmations=True)

    def _filter_recipes(self, *_):
        self.on_show()

    def _update_mode_badge(self):
        mode = self.mode.currentData()
        v = self.library().get(*self._selection) if self._selection else None
        if mode == "simulation":
            self.test_mode_badge.setText("离线演示 · 模拟数据")
            self.test_mode_badge.show()
        elif self._height_preview:
            self.test_mode_badge.setText("配方测试 · 单点试扫")
            self.test_mode_badge.show()
        elif self._scope:
            self.test_mode_badge.setText(
                "配方测试 · 从选中步骤开始" if self._from_here else "配方测试 · 单步测试"
            )
            self.test_mode_badge.show()
        elif mode == "engineering" or (v and v["status"] == "draft"):
            self.test_mode_badge.setText("配方测试 · 草稿/试运行")
            self.test_mode_badge.show()
        else:
            self.test_mode_badge.hide()
        self.clear_scope_button.setVisible(bool(self._scope or self._height_preview))

    def _update_tab_visibility(self):
        nodes = [n for _, n in flatten(self._body["program_steps"])] if self._body else []
        has_angle = any(n["kind"] == "measure_angle" for n in nodes)
        has_marks = any(n["kind"] in ("capture_upper", "capture_lower") for n in nodes) or bool(self.marks.frames)
        has_heights = any(n["kind"] == "measure_heights" for n in nodes) or self.heights.table.rowCount() > 0
        if not (has_angle or has_marks or has_heights):
            has_angle = True
        self.tabs.setTabVisible(0, has_angle)
        self.tabs.setTabVisible(1, has_marks)
        self.tabs.setTabVisible(2, has_heights)
        # Ensure current tab is visible
        cur = self.tabs.currentIndex()
        if cur < 0 or not self.tabs.isTabVisible(cur):
            for idx in (2, 0, 1, self.image_tab):
                if self.tabs.isTabVisible(idx):
                    self.tabs.setCurrentIndex(idx)
                    break

    def on_show(self):
        old = self.recipes.currentData()
        if old is None:
            saved = self.app.preferences.data.get("last_recipe")
            if isinstance(saved, dict) and saved.get("recipe_id") and saved.get("revision"):
                old = (saved["recipe_id"], saved["revision"])
        query = self.recipe_search.text().strip().lower() if hasattr(self, "recipe_search") else ""
        entries = []
        for recipe in self.library().recipes():
            if query and query not in recipe["name"].lower():
                continue
            for v in reversed(recipe["revisions"]):
                if v["status"] == "archived":
                    continue
                is_released = v["status"] == "released"
                label_text = (
                    f"{recipe['name']} · Rev.{v['revision']:03d} · "
                    + ("已发布" if is_released else "草稿")
                    + (" · 演示" if v["body"].get("example") else "")
                )
                entries.append((0 if is_released else 1, label_text, (recipe["recipe_id"], v["revision"])))
        entries.sort(key=lambda item: item[0])
        self.recipes.blockSignals(True)
        self.recipes.clear()
        for _, label_text, data in entries:
            self.recipes.addItem(label_text, data)
        i = next(
            (i for i in range(self.recipes.count()) if self.recipes.itemData(i) == old),
            0 if self.recipes.count() else -1,
        )
        self.recipes.setCurrentIndex(i)
        self.recipes.blockSignals(False)
        value = self.recipes.currentData()
        version = self.library().get(*value) if value else None
        if value != self._selection or (
            version and version["content_sha256"] != self._display_hash
        ):
            self.selection_changed()

    def select_recipe(
        self, rid, rev, *, mode="engineering", step=None, from_here=False, height_preview=False
    ):
        if hasattr(self, "recipe_search") and self.recipe_search.text():
            self.recipe_search.blockSignals(True)
            self.recipe_search.clear()
            self.recipe_search.blockSignals(False)
        self.on_show()
        index = next(
            (
                i
                for i in range(self.recipes.count())
                if self.recipes.itemData(i) == (rid, rev)
            ),
            -1,
        )
        self.recipes.setCurrentIndex(index)
        self.mode.setCurrentIndex(self.mode.findData(mode))
        self._scope = step
        self._from_here = from_here
        self._height_preview = height_preview
        self._checked = None
        self._update_mode_badge()
        self._update_tab_visibility()
        self.preview()
        self.invalidate(clear_confirmations=True)

    def selection_changed(self, *_):
        self._selection = self.recipes.currentData()
        self._scope = None
        self._from_here = False
        self._height_preview = False
        self._checked = None
        self._body = None
        if self._selection:
            v = self.library().get(*self._selection)
            self._body = migrate_program(v["body"])
            self._display_hash = v["content_sha256"]
            if v["status"] == "draft" and self.mode.currentData() == "production":
                self.mode.blockSignals(True)
                self.mode.setCurrentIndex(self.mode.findData("engineering"))
                self.mode.blockSignals(False)
            elif v["status"] == "released" and self.mode.currentData() == "engineering":
                self.mode.blockSignals(True)
                self.mode.setCurrentIndex(self.mode.findData("production"))
                self.mode.blockSignals(False)
            self.version_label.setText(
                f"Rev.{v['revision']:03d} · "
                + ("已发布" if v["status"] == "released" else "草稿（配方测试）")
            )
            self.measure.configure(self._body, reset=True)
            self.marks.clear()
            self.heights.clear()
            self.app.preferences.update(
                last_recipe={"recipe_id": self._selection[0], "revision": self._selection[1]}
            )
        else:
            self.measure.configure({"program_steps": []}, reset=True)
            self.marks.clear()
            self.heights.clear()
            self.version_label.setText("请选择配方")
        self.overview.update_report(self._body, {})
        nodes = [n for _, n in flatten(self._body["program_steps"])] if self._body else []
        self.include_mip.setVisible(any(n["kind"] == "zstack" or
            n.get("params", {}).get("scan_mode") == "zstack" for n in nodes))
        self.include_mip.setChecked(True)
        has_heights = any(n["kind"] == "measure_heights" for n in nodes)
        self._update_tab_visibility()
        if has_heights:
            self.tabs.setCurrentWidget(self.heights)
        elif self.tabs.currentWidget() is self.heights and self.tabs.isTabVisible(0):
            self.tabs.setCurrentWidget(self.measure)
        self._update_mode_badge()
        self.preview()
        self.invalidate(clear_confirmations=True)

    def _describe_measurement_summary(self, display):
        nodes = [n for _, n in flatten(display.get("program_steps", []))]
        heights = [n for n in nodes if n["kind"] == "measure_heights"]
        angles = [n for n in nodes if n["kind"] == "measure_angle"]
        marks = [n for n in nodes if n["kind"] in ("capture_upper", "capture_lower")]
        lines = []
        if self._height_preview and heights:
            p = heights[0].get("params", {})
            faces = int(p.get("surface_count", 3) or 3)
            mode_txt = "Z-stack" if p.get("scan_mode") == "zstack" else "AF"
            lines.append(f"当前位置单点试扫 · {faces} 面 · {mode_txt}")
            lines.append("不移动 XY · 不计入发布依据")
        elif heights:
            p = heights[0].get("params", {})
            faces = int(p.get("surface_count", 3) or 3)
            mode_txt = "Z-stack" if p.get("scan_mode") == "zstack" else "AF"
            xy_mode = p.get("xy_mode", "motorized")
            face_name = "三面" if faces == 3 else "两面"
            if xy_mode == "current":
                lines.append(f"{face_name}高度扫描 · {mode_txt} · 固定当前位置")
                lines.append(f"1 个位置 · {faces} 个测量面")
            else:
                pts = len(p.get("points_um", []) or [])
                lines.append(f"{face_name}高度扫描 · {mode_txt} · 四点预测")
                lines.append(f"{pts} 个视野 · {faces} 个测量面")
        elif angles:
            p = angles[0].get("params", {})
            mode_txt = "Z-stack" if p.get("scan_mode") == "zstack" else "AF"
            pts = len(p.get("points_um", []) or [])
            extra = " + Mark 采图" if marks else ""
            lines.append(f"平面测角{extra} · {mode_txt}")
            lines.append(f"{pts} 个测角点 · {len(nodes)} 个步骤")
        elif marks:
            lines.append(f"Mark 采图 · {len(marks)} 次采图 · {len(nodes)} 个步骤")
        else:
            scope_txt = "仅测试选中步骤/起点" if self._scope else "完整流程"
            lines.append(f"{len(nodes)} 个动作 · {scope_txt}")
        if any(
            n["kind"] in ("autofocus", "measure_angle", "measure_heights")
            and n["params"].get("scan_mode", "af") == "af"
            and n["params"].get("af_photo")
            for n in nodes
        ):
            lines.append("含 AF 后共聚焦单帧采集")
        return "\n".join(lines)

    def preview(self):
        self.steps.clear()
        self._tree_items = {}
        if not self._body:
            self.summary.setText("")
            return

        def add(nodes, parent=None):
            for i, n in enumerate(nodes, 1):
                item = QTreeWidgetItem([f"{i:02d} " + n["label"], "待检查"])
                item.setData(0, Qt.UserRole, n["step_id"])
                item.setToolTip(0, n["step_id"])
                (parent.addChild(item) if parent else self.steps.addTopLevelItem(item))
                self._tree_items[n["step_id"]] = item
                add(n.get("children", []), item)
                item.setExpanded(True)

        try:
            display, _ = self._snapshot_body()
        except ValueError:
            display = self._body
        add(display["program_steps"])
        self.summary.setText(self._describe_measurement_summary(display))
        self.measure.configure(display)

    def clear_scope(self):
        self._scope = None
        self._from_here = False
        self._height_preview = False
        self.preview()
        self.invalidate(clear_confirmations=True)

    def _snapshot_body(self):
        if not self._selection:
            raise ValueError("请先选择配方")
        v = self.library().get(*self._selection)
        if v["content_sha256"] != self._display_hash:
            self.selection_changed()
            v = self.library().get(*self._selection)
        if canonical_sha256(v["body"]) != v["content_sha256"]:
            raise ValueError("配方内容哈希不一致")
        b = deepcopy(self._body)
        if self._scope:
            nodes = b["program_steps"]
            flat = list(flatten(nodes))
            selected = next((n for _, n in flat if n["step_id"] == self._scope), None)
            if selected is None:
                raise ValueError("请选择可执行动作，不是公共参数")
            if self._height_preview:
                if selected["kind"] != "measure_heights" or self._from_here:
                    raise ValueError("单点试扫仅支持选中的多面高度步骤")
                selected["label"] = "单点试扫 · " + selected["label"]
                selected["params"].update(xy_mode="current", points_um=[], prescan_indices=[])
                b["program_steps"] = [selected]
                return b, v
            # Bootstrap only a preceding experiment-loading step; synthesize a
            # pure load_experiment if the earlier loader was measure_angle or measure_heights.
            previous = []
            for _, n in flat:
                if n["step_id"] == self._scope:
                    break
                if n["kind"] == "load_experiment":
                    previous = [deepcopy(n)]
                elif n["kind"] == "measure_angle":
                    exp = str(n.get("params", {}).get("experiment", "")).strip()
                    if exp:
                        previous = [
                            {
                                "step_id": "L_" + n["step_id"],
                                "kind": "load_experiment",
                                "label": "前置加载实验 · " + exp,
                                "params": {"experiment": exp},
                            }
                        ]
                elif n["kind"] == "measure_heights":
                    faces = n.get("params", {}).get("surfaces", [])[
                        : n.get("params", {}).get("surface_count", 3)
                    ]
                    exps = [
                        str(f.get("experiment", "")).strip()
                        for f in faces
                        if isinstance(f, dict) and str(f.get("experiment", "")).strip()
                    ]
                    if exps:
                        previous = [
                            {
                                "step_id": "L_" + n["step_id"],
                                "kind": "load_experiment",
                                "label": "前置加载实验 · " + exps[-1],
                                "params": {"experiment": exps[-1]},
                            }
                        ]
            if self._from_here:
                index = next(
                    (i for i, n in enumerate(nodes) if n["step_id"] == self._scope),
                    None,
                )
                if index is None:
                    raise ValueError("循环内动作不可作为中途起点，请选择整个循环")
                segment = nodes[index:]
            else:
                segment = [selected]
            needs_load = False
            for _, action in flatten(segment):
                if action["kind"] in ("load_experiment", "measure_angle", "measure_heights"):
                    break
                if action["kind"] in (
                    "autofocus",
                    "capture_upper",
                    "capture_lower",
                    "zstack",
                ):
                    needs_load = True
                    break
            b["program_steps"] = (previous if needs_load else []) + segment
        return b, v

    def build_plan(self):
        b, v = self._snapshot_body()
        mode = self.mode.currentData()
        w = self.app.workflow
        if mode == "production" and (v["status"] != "released" or self._scope):
            raise ValueError("正式运行须选择已放行的完整配方")
        if mode == "production" and (
            v.get("validation", {}).get("state") != "qualified"
            or (v.get("checks") or {}).get("content_sha256") != v["content_sha256"]
        ):
            raise ValueError("正式版本的检查和放行证据不完整")
        if mode == "production" and "program_steps" not in v["body"]:
            raise ValueError("旧模板版本请复制为草稿并在新引擎重新验证")
        if w and not w.simulated and "program_steps" not in v["body"]:
            raise ValueError("旧模板须先在配方管理保存为新步骤版本，再工程试运行")
        if w and not w.simulated and b.get("example"):
            raise ValueError("演示配方不能用于现场")
        identity = {
            "recipe_id": self._selection[0],
            "revision": self._selection[1],
            "content_sha256": v["content_sha256"],
            "execution_mode": mode,
            "execution_scope": self._scope,
            "experiment_fingerprints": v.get("validation", {})
            .get("trial", {})
            .get("experiment_fingerprints", {}),
        }
        return validate_program(b, identity, scope=self._scope)

    def fingerprint(self):
        return canonical_sha256(
            {
                "body_hash": self.library().get(*self._selection)["content_sha256"],
                "mode": self.mode.currentData(),
                "scope": self._scope,
                "from_here": self._from_here,
                "height_preview": self._height_preview,
                "include_mip": self.include_mip.isChecked(),
                "sample": self.app.sample_edit.text(),
                "operator": self.app.operator_edit.text(),
                "output": self.output.text(),
            }
        )

    def notice(self, text, action=None, caption=None, *, alert=False):
        self.status.setText(text)
        self._next_action_cb = action
        self.next_action.setVisible(action is not None)
        if caption:
            self.next_action.setText(caption)
        if hasattr(self, "alert_banner"):
            if alert:
                self.alert_text.setText(text)
                self.alert_action.setVisible(action is not None)
                if caption:
                    self.alert_action.setText(caption)
                self.alert_banner.show()
            else:
                self.alert_banner.hide()

    def cancel_auto_start(self):
        self._auto_start_token = None
        self._auto_start_interactive = False
        self._auto_start_gen = None
        self.refresh_enabled()

    def edit_selected(self):
        page = self.app.pages["recipes"]
        if self._selection:
            if not page._resolve_dirty():
                return
            page.current_id, page.current_rev = self._selection
            page._body = None
            page._dirty = False
            page._selected_step_id = None
            page.refresh()
        self.app.navigate("recipes")

    def explain(self, error):
        text = str(error)
        if "样品" in text or "产品" in text or "操作员" in text:
            control = (
                self.app.sample_edit
                if not self.app.sample_edit.text().strip()
                else self.app.operator_edit
            )
            self.notice(text, control.setFocus, "填写产品编号 / 操作员", alert=True)
        elif "目录" in text:
            self.notice(text, self.choose_output, "选择输出目录", alert=True)
        elif "已放行" in text or "正式版本" in text or "正式运行" in text:
            self.notice(
                text,
                lambda: self.mode.setCurrentIndex(self.mode.findData("engineering")),
                "切换测试配方模式",
                alert=True,
            )
        elif any(
            word in text for word in ("连接", "服务", "模拟设备", "接口", "不支持", "恢复", "核验")
        ):
            self.notice(text, lambda: self.app.navigate("device"), "前往设备页面", alert=True)
        else:
            self.notice(text, self.edit_selected, "前往配方修改", alert=True)

    def invalidate(self, *_, clear_confirmations=False):
        # A terminal verdict belongs to the completed run, not the next task.
        # Running reports keep their frozen identity until the worker finishes.
        if getattr(self, "_verdict_kind", "idle") in ("ok", "bad", "warn") and not self.app.action_busy():
            self.measure.configure(self._body or {"program_steps": []}, reset=True)
            self.marks.clear()
            self.heights.clear()
            self.reset_result("任务条件已变化；上一轮结果请在“记录”查看。")
        from ..action_feedback import cancel_pending

        cancel_pending(self)
        self._auto_start_token = None
        self._auto_start_interactive = False
        self._auto_start_gen = None
        self._checked = None
        if hasattr(self, "path_confirm"):
            if clear_confirmations:
                self.path_confirm.setChecked(False)
            if clear_confirmations is True:
                self.load_confirm.setChecked(False)
        if hasattr(self, "status"):
            self.notice("就绪：点击“开始测量”自动检查并启动。")
        self.refresh_enabled()

    def _ready_then(self, callback):
        w = self.app.workflow
        if self.app.device_ready():
            return True
        self.notice("正在检查设备就绪状态（只读，不移动设备）…")
        w.verify_ready()
        from ..action_feedback import defer_read

        def after():
            if self.app.device_ready():
                callback()
            else:
                self.cancel_auto_start()
                self.notice(
                    "设备状态尚未通过检查。请查看日志；无 XY 设备请在设备页选择仅 Z 模式。",
                    lambda: self.app.navigate("device"),
                    "检查设备连接",
                    alert=True,
                )

        if not defer_read(self.app, self, after, self.fingerprint, self.notice):
            after()
        return False

    @staticmethod
    def _check_output_dir(target: Path):
        import os

        probe = target
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        if not probe.exists() or not probe.is_dir() or not os.access(probe, os.W_OK):
            raise ValueError(f"输出目录不可写：{target}")

    def preflight(self):
        try:
            w = self.app.workflow
            if not self._selection:
                self.cancel_auto_start()
                self.notice(
                    "尚未选择配方。请先新建或选择配方。",
                    self.edit_selected,
                    "打开配方管理",
                    alert=True,
                )
                return
            if not w:
                self.cancel_auto_start()
                self.notice(
                    "尚未连接设备。请先连接现场设备，或点击“离线演示”。",
                    lambda: self.app.navigate("device"),
                    "连接设备",
                    alert=True,
                )
                return
            if self.app.locked():
                self.cancel_auto_start()
                raise ValueError("设备处于待核验恢复锁状态，请先到“设备”页核实并解除恢复锁。")
            from ..action_feedback import defer_read

            if defer_read(
                self.app, self, self.preflight, self.fingerprint, self.notice
            ):
                return
            p = self.build_plan()
            issues = capability_issues(p, w.device)
            if issues:
                for text in issues:
                    sid = text.split("：")[0].split("/")[-1]
                    if sid in self._tree_items:
                        self._tree_items[sid].setText(1, "不支持")
                raise ValueError("\n".join(issues))
            if (self.mode.currentData() == "simulation") != w.simulated:
                raise ValueError("离线演示须使用模拟设备；现场运行须连接现场设备")
            target = Path(self.output.text()).expanduser()
            if (
                not self.output.text().strip()
                or not target.is_absolute()
                or target.resolve().is_relative_to(self.app.data_root.resolve())
            ):
                raise ValueError("图像目录须为运行记录目录之外的绝对路径")
            self._check_output_dir(target)
            if not self._ready_then(self.preflight):
                return
            token = self.fingerprint()
            self.notice("正在检查…")
            self.current_action.setText("当前动作：正在检查…")

            def read(d):
                from math import isfinite

                z = d.read_z()
                xy = d.read_xy() if w.xy_enabled else None
                if not isfinite(z) or (
                    xy is not None and not all(isfinite(v) for v in xy)
                ):
                    raise ValueError("位置无效")
                if xy is not None:
                    from zen_hardware import Motion

                    if d.motion_state() is not Motion.IDLE:
                        raise ValueError("XY 未空闲")
                if (
                    p.common.get("z_min_um") is not None
                    and not p.common["z_min_um"] <= z * 1e6 <= p.common["z_max_um"]
                ):
                    raise ValueError("当前 Z 超出配方范围")
                return {
                    "token": token,
                    "device": id(d),
                    "generation": getattr(w, "action_generation", 0),
                    "xy": xy,
                    "z_m": z,
                    "optics": d.read_optics(),
                }

            w.read_only("program_preflight", read)
        except (ValueError, RuntimeError, TypeError) as e:
            self.cancel_auto_start()
            self.explain(e)

    @staticmethod
    def _parse_static_num(value):
        from math import isfinite

        if value in ("", None) or isinstance(value, bool):
            return None
        if isinstance(value, str) and value.strip().startswith("@"):
            return None
        try:
            num = float(value)
            return num if isfinite(num) else None
        except (TypeError, ValueError):
            return None

    @classmethod
    def format_start_confirmation(cls, plan, *, recipe_name, revision, mode, sample) -> str:
        """Build safety confirmation text strictly from the compiled execution plan."""
        mode_names = {
            "production": "日常测量",
            "engineering": "配方测试（现场设备）",
            "simulation": "离线演示（模拟设备）",
        }
        mode_txt = mode_names.get(mode, str(mode))
        nodes = [n for _, n in flatten(plan.steps)]

        measure_xy = []
        motion_xy = []
        motion_z = []
        safe_z_overrides = []
        dynamic_notes = []
        surface_counts = []
        has_current_only_height = False
        standalone_xy_count = 0
        loop_xy_count = 0

        for n in nodes:
            kind = n.get("kind")
            sid = n.get("step_id", "")
            lbl = n.get("label", kind or "")
            p = n.get("params") or {}
            step_tag = f"{sid}（{lbl}）" if sid else lbl

            if kind == "measure_angle":
                for row in p.get("points_um") or []:
                    x = cls._parse_static_num(row[0] if len(row) > 0 else None)
                    y = cls._parse_static_num(row[1] if len(row) > 1 else None)
                    if x is not None and y is not None:
                        measure_xy.append((x, y))
                        motion_xy.append((x, y))
                zc = cls._parse_static_num(p.get("z_um"))
                half = cls._parse_static_num(
                    p.get("prescan_half_um") if p.get("predict_plane") else p.get("half_um")
                )
                if zc is not None:
                    motion_z.append(zc - (half or 0.0))
                    motion_z.append(zc + (half or 0.0))
                elif p.get("z_um") not in ("", None):
                    dynamic_notes.append(f"{step_tag}：测角初始 Z 为动态引用（{p.get('z_um')}）")

            elif kind == "measure_heights":
                sc = int(p.get("surface_count", 3) or 3)
                surface_counts.append(sc)
                xy_mode = p.get("xy_mode", "motorized")
                if xy_mode == "current":
                    # Fixed current position: NEVER include stale/unexecuted points_um.
                    has_current_only_height = True
                else:
                    for row in p.get("points_um") or []:
                        x = cls._parse_static_num(row[0] if len(row) > 0 else None)
                        y = cls._parse_static_num(row[1] if len(row) > 1 else None)
                        if x is not None and y is not None:
                            measure_xy.append((x, y))
                            motion_xy.append((x, y))
                from zen_heights import face_parameters

                for idx, face in enumerate((p.get("surfaces") or [])[:sc], 1):
                    if not isinstance(face, dict):
                        continue
                    zc = cls._parse_static_num(face.get("z_um"))
                    fp = face_parameters(p, face)
                    half_key = "prescan_half_um" if xy_mode == "motorized" else "half_um"
                    half = cls._parse_static_num(fp.get(half_key))
                    if zc is not None:
                        motion_z.append(zc - (half or 0.0))
                        motion_z.append(zc + (half or 0.0))
                    elif face.get("z_um") not in ("", None):
                        dynamic_notes.append(
                            f"{step_tag}：Z{idx} 初始 Z 为动态引用（{face.get('z_um')}）"
                        )

            elif kind == "point_loop":
                for row in p.get("points_um") or []:
                    x = cls._parse_static_num(row[0] if len(row) > 0 else None)
                    y = cls._parse_static_num(row[1] if len(row) > 1 else None)
                    z = cls._parse_static_num(row[2] if len(row) > 2 else None)
                    if x is not None and y is not None:
                        motion_xy.append((x, y))
                        loop_xy_count += 1
                    if z is not None:
                        motion_z.append(z)

            elif kind == "move_xy":
                standalone_xy_count += 1
                raw_x, raw_y = p.get("x_um"), p.get("y_um")
                x = cls._parse_static_num(raw_x)
                y = cls._parse_static_num(raw_y)
                if x is not None and y is not None:
                    motion_xy.append((x, y))
                else:
                    dynamic_notes.append(
                        f"{step_tag}：XY 目标含动态引用（X={raw_x}, Y={raw_y}）"
                    )
                raw_sz = p.get("safe_z_um")
                if raw_sz not in ("", None):
                    sz = cls._parse_static_num(raw_sz)
                    if sz is not None:
                        safe_z_overrides.append(f"{step_tag} = {sz:g} µm")
                        motion_z.append(sz)
                    else:
                        safe_z_overrides.append(f"{step_tag} = 动态引用（{raw_sz}）")
                        dynamic_notes.append(f"{step_tag}：步骤转场 Z 为动态引用（{raw_sz}）")

            elif kind == "move_z":
                raw_z = p.get("z_um")
                z = cls._parse_static_num(raw_z)
                if p.get("relative"):
                    dynamic_notes.append(f"{step_tag}：相对当前 Z 移动（{raw_z} µm）")
                elif z is not None:
                    motion_z.append(z)
                elif raw_z not in ("", None):
                    dynamic_notes.append(f"{step_tag}：目标 Z 为动态引用（{raw_z}）")

            elif kind == "autofocus":
                raw_c = p.get("center_um")
                zc = cls._parse_static_num(raw_c)
                half = cls._parse_static_num(p.get("half_um"))
                if raw_c in ("", None):
                    dynamic_notes.append(
                        f"{step_tag}：以运行时当前 Z 为中心 AF（±{half:g} µm）"
                        if half is not None
                        else f"{step_tag}：以运行时当前 Z 为中心 AF"
                    )
                elif zc is not None:
                    motion_z.append(zc - (half or 0.0))
                    motion_z.append(zc + (half or 0.0))
                else:
                    dynamic_notes.append(f"{step_tag}：AF 搜索中心为动态引用（{raw_c}）")

            elif kind == "zstack":
                for field_name, label_txt in (("first_um", "起始 Z"), ("last_um", "结束 Z")):
                    raw_v = p.get(field_name)
                    v = cls._parse_static_num(raw_v)
                    if v is not None:
                        motion_z.append(v)
                    elif raw_v not in ("", None):
                        dynamic_notes.append(f"{step_tag}：{label_txt} 为动态引用（{raw_v}）")

        lines = [
            f"配方：{recipe_name} (Rev.{revision:03d})",
            f"模式：{mode_txt}",
            f"产品编号：{sample}",
            f"执行步骤数：{len(nodes)}",
        ]
        if measure_xy:
            mxs = [x for x, _ in measure_xy]
            mys = [y for _, y in measure_xy]
            lines.append(f"测量点数：{len(measure_xy)}")
            lines.append(
                f"测量点 XY 范围：X {min(mxs):g}~{max(mxs):g} µm，Y {min(mys):g}~{max(mys):g} µm"
            )
        if motion_xy:
            txs = [x for x, _ in motion_xy]
            tys = [y for _, y in motion_xy]
            extra_parts = []
            if standalone_xy_count:
                extra_parts.append(f"含 {standalone_xy_count} 个独立 XY 移动")
            if loop_xy_count:
                extra_parts.append(f"含 {loop_xy_count} 个循环点位")
            suffix = f"（{'，'.join(extra_parts)}）" if extra_parts else ""
            lines.append(
                f"实际运动目标 XY 范围：X {min(txs):g}~{max(txs):g} µm，Y {min(tys):g}~{max(tys):g} µm{suffix}"
            )
        elif has_current_only_height and not dynamic_notes:
            lines.append("XY 运动：固定当前位置（不执行 XY 转场）")
        if surface_counts:
            lines.append(f"测量面数：{' / '.join(str(c) for c in surface_counts)}")
        z_min = plan.common.get("z_min_um")
        z_max = plan.common.get("z_max_um")
        safe_z = plan.common.get("safe_z_um")
        if motion_z:
            lines.append(f"静态计划 Z 范围：{min(motion_z):g} ~ {max(motion_z):g} µm")
        if z_min is not None and z_max is not None:
            lines.append(f"允许 Z 范围：{z_min:g} ~ {z_max:g} µm")
        if safe_z is not None:
            lines.append(f"公共安全转场 Z：{safe_z:g} µm")
        if safe_z_overrides:
            lines.append("步骤覆盖转场 Z：" + "；".join(safe_z_overrides))
        if dynamic_notes:
            lines.append("动态/相对目标（运行前无法完全静态确定）：")
            for note in dynamic_notes:
                lines.append("  • " + note)
        lines.append("")
        lines.append(
            "请确认装夹、物镜、实际运动目标范围及允许 Z 范围安全，且所选 ZEN 实验不会自动换物镜或恢复未知位置。"
        )
        return "\n".join(lines)

    def _confirm_start_dialog(self, plan) -> bool:
        from PySide6.QtWidgets import QMessageBox

        rec = self.library().find(self._selection[0]) if self._selection else None
        name = rec["name"] if rec else "未命名配方"
        rev = self._selection[1] if self._selection else 0
        text = self.format_start_confirmation(
            plan,
            recipe_name=name,
            revision=rev,
            mode=self.mode.currentData(),
            sample=self.app.sample_edit.text().strip(),
        )
        self.current_action.setText("当前动作：等待安全确认")
        box = QMessageBox(
            QMessageBox.Question,
            "确认开始测量",
            text,
            QMessageBox.Ok | QMessageBox.Cancel,
            self,
        )
        box.button(QMessageBox.Ok).setText("确认开始")
        box.button(QMessageBox.Cancel).setText("取消")
        box.setDefaultButton(QMessageBox.Cancel)
        box.setEscapeButton(QMessageBox.Cancel)
        self._last_confirm_dialog_text = text
        return box.exec() == QMessageBox.Ok

    def on_rpc_result(self, tag, value):
        if (
            tag == "program_preflight"
            and self._selection is not None
            and self.app.workflow is not None
            and value["token"] == self.fingerprint()
            and value["device"] == id(self.app.workflow.device)
            and value.get("generation") == getattr(self.app.workflow, "action_generation", 0)
        ):
            self._checked = value
            self.notice("只读检查通过。")
            self.refresh_enabled()
            if getattr(self, "_auto_start_token", None) == value["token"]:
                from PySide6.QtWidgets import QApplication

                interactive = bool(getattr(self, "_auto_start_interactive", False))
                expected_gen = getattr(self, "_auto_start_gen", None)
                self._auto_start_token = None
                self._auto_start_interactive = False
                self._auto_start_gen = None
                if expected_gen is not None and expected_gen != getattr(
                    self.app.workflow, "action_generation", 0
                ):
                    self.notice("设备状态已变化，已取消自动启动。")
                    return
                if QApplication.activeModalWidget() is not None:
                    self.notice(
                        "正在编辑对话框参数，已取消自动启动；编辑完成后请重新点击。"
                    )
                    return
                if getattr(self, "_auto_start_visible", False) and not self.isVisible():
                    self.notice("已离开测量页面，未启动任务。")
                    return
                self.start(interactive=interactive)

    def on_rpc_error(self, tag, error):
        if tag == "program_preflight":
            self._checked = None
            self.cancel_auto_start()
            self.explain(error)

    def start(self, *, interactive=False):
        try:
            w = self.app.workflow
            if not self._selection:
                self.notice("请先选择或新建配方。", self.edit_selected, "打开配方管理", alert=True)
                return
            if self.app.locked():
                raise ValueError("设备处于待核验恢复锁状态，请先到“设备”页核实并解除恢复锁。")
            p = self.build_plan()
            missing = []
            if not w:
                missing.append("设备尚未连接")
            if not self.app.sample_edit.text().strip():
                missing.append("填写样品 / 批次编号")
            if not self.app.operator_edit.text().strip():
                missing.append("填写操作员")
            if not interactive:
                if not self.path_confirm.isChecked():
                    missing.append("人工核对装夹、运动路径及允许 Z 范围")
                if not self.load_confirm.isChecked():
                    missing.append("人工核对实验不会换物镜或恢复未知位置")
            if missing:
                if not w:
                    action = lambda: self.app.navigate("device")
                    caption = "连接设备 / 离线演示"
                elif not self.app.sample_edit.text().strip():
                    action = self.app.sample_edit.setFocus
                    caption = "填写产品编号"
                elif not self.app.operator_edit.text().strip():
                    action = self.app.operator_edit.setFocus
                    caption = "填写操作员"
                else:
                    target = (
                        self.path_confirm
                        if not self.path_confirm.isChecked()
                        else self.load_confirm
                    )
                    action = target.setFocus
                    caption = "定位待确认项"
                self.notice(
                    "启动条件尚未齐备："
                    + chr(10)
                    + "• "
                    + (chr(10) + "• ").join(missing),
                    action,
                    caption,
                    alert=True,
                )
                return
            token = self.fingerprint()
            if getattr(self, "_auto_start_token", None) == token:
                return
            from ..action_feedback import defer_read

            if defer_read(
                self.app,
                self,
                lambda: self.start(interactive=interactive),
                self.fingerprint,
                self.notice,
            ):
                return
            c = self._checked
            if (
                not c
                or c["token"] != token
                or c["device"] != id(w.device)
                or c.get("generation") != getattr(w, "action_generation", 0)
                or not self.app.device_ready()
            ):
                self._auto_start_token = token
                self._auto_start_interactive = bool(interactive)
                self._auto_start_gen = getattr(w, "action_generation", 0)
                self._auto_start_visible = self.isVisible()
                self.preflight()
                return
            if interactive and not (
                self.path_confirm.isChecked() and self.load_confirm.isChecked()
            ):
                if not self._confirm_start_dialog(p):
                    self.notice("已取消本次测量。")
                    self.current_action.setText("当前动作：等待开始")
                    return
                # Re-verify snapshot & device state after modal confirmation.
                if (
                    self.app.workflow is not w
                    or w.busy
                    or self.app.locked()
                    or self.fingerprint() != token
                    or c.get("generation") != getattr(w, "action_generation", 0)
                ):
                    self.notice("确认期间参数或设备状态已变化，请重新点击开始测量。", alert=True)
                    return
                self.path_confirm.blockSignals(True)
                self.load_confirm.blockSignals(True)
                self.path_confirm.setChecked(True)
                self.load_confirm.setChecked(True)
                self.path_confirm.blockSignals(False)
                self.load_confirm.blockSignals(False)
            self.measure.configure(self._body, reset=True)
            self.marks.clear()
            self.heights.clear()
            self.preview()
            self.reset_result("正在提交任务，尚未开始。")
            w.start_program(
                p,
                str(Path(self.output.text()).expanduser()),
                session={
                    "include_mip": self.include_mip.isChecked(),
                    "sample": self.app.sample_edit.text(),
                    "operator": self.app.operator_edit.text(),
                },
                preflight=c,
                confirmed=True,
            )
            self.result_label.setText("任务：执行中\n角度：测量中\n对位分析：待 SOMA")
            self.current_action.setText("当前动作：正在启动")
            self.set_verdict(
                "run",
                "任务执行中",
                "本轮结论尚未产生；上一轮结果已归档到“结果与追溯”。",
                simulated=bool(w.simulated),
            )
            self._recorded = False
            self._running_id = p.recipe_identity
            self._checked = None
            self.notice("任务已启动；参数与本次检查已冻结，正在按执行计划运行。")
            self.persist()
        except (ValueError, RuntimeError) as e:
            self._auto_start_token = None
            self.explain(e)

    def on_workflow_event(self, kind, data, w):
        if kind == "measurement_begin":
            self.measure.begin(data[0])
            if not self._manual_tab:
                self.tabs.setCurrentIndex(0)
        elif kind == "measurement_point":
            self.measure.append(data[0])
        elif kind == "mark_image":
            self.marks.accept(data[0])
            if not self._manual_tab:
                self.tabs.setCurrentIndex(1)
        elif kind in ("zstack_mip", "af_photo"):
            self.tabs.setTabVisible(self.image_tab, True)
            self.mip_preview.show()
            if not self._manual_tab:
                self.tabs.setCurrentWidget(self.image_page)
            self.mip_preview.update_mip(data[0])
        elif kind == "state" and data[0] == "自动任务":
            self.current_action.setText("当前动作：" + data[2])
        elif kind == "program_progress":
            report = data[0]
            self.overview.update_report(self._body, report)
            self.heights.update_report(report)
            self.failed_stack.update_report(report)
            if not self._manual_tab and not self.mip_preview.frames and report.get("height_scans") and report.get("steps") and report["steps"][-1]["kind"] == "measure_heights":
                self.tabs.setCurrentWidget(self.heights)
            result = report.get("result")
            self.measure.set_results(report.get("angle_results"), fallback=result)
            names = {
                "running": "执行中",
                "complete": "完成",
                "failed": "失败",
                "stopped": "已停止",
            }
            for step in report["steps"]:
                item = self._tree_items.get(step["step_id"])
                if item:
                    item.setText(1, names.get(step["state"], step["state"]))
                    item.setToolTip(1, step.get("error", ""))
                    self.steps.setCurrentItem(item)
            if report["state"] != "running":
                if report["state"] != "complete":
                    self.mip_preview.wide.setChecked(False)
                rejected = report["disposition"] == "MEASUREMENT_REJECTED"
                height_rejected = any(
                    scan.get("spec_verdict") == "out_of_spec"
                    for scan in report.get("height_scans", {}).values()
                )
                self.result_label.setText(
                    "任务："
                    + names.get(report["state"], report["state"])
                    + "\n角度："
                    + (
                        "不合格"
                        if rejected
                        else "已测量" if result else "未启用 / 未完成"
                    )
                    + "\n对位分析：待 SOMA"
                )
                numbers = (
                    f"Rx {result['rx_urad']:+.3f} µrad    Ry {result['ry_urad']:+.3f} µrad    RMS {result['rms_m']*1e6:.3f} µm"
                    if result
                    else ""
                )
                message = report.get("error", {}).get("message", "")
                if rejected:
                    kind, title = "bad", "角度不合格"
                elif report["state"] == "complete" and height_rejected:
                    kind, title = "bad", "测量完成 · 高差超规格"
                elif report["state"] == "complete":
                    kind, title = "ok", "任务完成" + (" · 角度已测量" if result else "")
                elif report["state"] == "stopped":
                    kind, title = "warn", "任务已停止 · 结果不完整"
                else:
                    kind, title = "bad", "任务失败"
                detail = "\n".join(
                    part
                    for part in (
                        numbers,
                        message,
                        ("多面高度与差值已归档，未扣物料厚度。" if report.get("height_scans") and not report.get("images") else "对位分析待 SOMA。") if kind == "ok" else "",
                    )
                    if part
                )
                self.set_verdict(kind, title, detail, simulated=bool(report["simulated"]))
                if report.get("height_scans"):
                    scans=list(report["height_scans"].values())
                    complete=sum(s.get("data_complete") is True and s.get("return_complete") is True for s in scans)
                    self.result_label.setText(self.result_label.text()+f"\n多面高度：完成 {complete}/{len(scans)} 个扫描" if report.get("images") else self.result_label.text().replace("对位分析：待 SOMA",f"多面高度：完成 {complete}/{len(scans)} 个扫描"))
                    if any(s.get("data_complete") and not s.get("return_complete") for s in scans):
                        self.set_verdict("bad","数据已采齐，结束定位未完成",message,simulated=bool(report["simulated"]))
                self.status.setText(
                    report.get("error", {}).get("message", "步骤流程完成，结果已归档。")
                )
                self.current_action.setText("记录已归档，可在“结果与追溯”查看。")
                self.current_action.setToolTip(str(w.sequence_run_path))
                self.exports.bind(report, w.sequence_run_path)
                identity = report["recipe_identity"]
                if (
                    report["state"] == "complete"
                    and not report["simulated"]
                    and identity["execution_mode"] == "engineering"
                    and not identity.get("execution_scope")
                    and not self._recorded
                ):
                    try:
                        self.library().record_trial(
                            identity["recipe_id"],
                            identity["revision"],
                            w.sequence_run_path,
                            by=self.app.operator_edit.text(),
                        )
                        self._recorded = True
                    except (ValueError, OSError) as e:
                        self.status.setText("验证证据未关联：" + str(e))

    def on_device_changed(self, w):
        # Results drawn from another device (or the demo) must not sit next to
        # the new connection state; the archive keeps them.
        shown = self._verdict_kind != "idle"
        self.measure.configure(self._body or {"program_steps": []}, reset=True)
        self.marks.clear()
        self.heights.clear()
        self.preview()
        self.reset_result(
            "设备连接已变化，上一轮结果已从本页清除；可在“结果与追溯”查看。"
            if shown
            else ""
        )
        self.invalidate(clear_confirmations=True)

    def choose_output(self):
        path = QFileDialog.getExistingDirectory(self, "图像目录")
        if path:
            self.output.setText(path)

    def persist(self):
        self.app.preferences.update(image_output=self.output.text())

    def load_demo_defaults(self):
        pass

    def demo(self):
        if self.app.action_busy():
            self.notice("当前任务执行中，请先等待结束或停止。")
            return
        p = self.app.pages["recipes"]
        old = p.current_id
        p.seed_demo()
        if old == p.current_id:
            return
        self.app.connect_demo("sequence")
        self.select_recipe(p.current_id, p.current_rev, mode="simulation")
        self.app.navigate("sequence")

    def refresh_enabled(self):
        if not hasattr(self, "start_button"):
            return
        busy = self.app.action_busy()
        for control in (self.recipes, self.mode, self.output, self.app.sample_edit, self.app.operator_edit):
            control.setEnabled(not busy)
            control.setToolTip(
                "设备任务执行中，当前运行已冻结；结束后可切换。" if busy else ""
            )
        self.include_mip.setEnabled(not busy)
        self.check_button.setEnabled(True)
        self.path_confirm.setEnabled(True)
        self.load_confirm.setEnabled(True)
        self.start_button.setEnabled(True)
        name = "" if busy else "primary"
        if self.start_button.objectName() != name:
            self.start_button.setText("测量执行中…" if busy else "▶ 开始测量")
            self.start_button.setObjectName(name)
            self.start_button.style().unpolish(self.start_button)
            self.start_button.style().polish(self.start_button)
        self.start_button.setToolTip(
            "测量正在执行；需要中止请点顶部“停止后续步骤”。"
            if busy
            else "点击后自动执行只读检查与安全确认，通过后开始测量。"
        )
        self.refresh_identity()
        self.refresh_guide()
        w = self.app.workflow
        active = (
            bool(w and w.busy)
            or getattr(self, "_pending_click", None) is not None
            or getattr(self, "_auto_start_token", None) is not None
        )
        self.stop_button.setEnabled(True)
        idle = not active
        if self.stop_button.property("idle") != idle:
            self.stop_button.setProperty("idle", idle)
            self.stop_button.style().unpolish(self.stop_button)
            self.stop_button.style().polish(self.stop_button)
