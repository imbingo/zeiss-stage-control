"""Modular Multi-Surface Height Scan parameter editor and path dialog.

Keeps underlying recipe schema (`zen_heights.py`) untouched: presets write concrete
numbers into existing fields, collapsed sections preserve all values, and Z-teach
stays strictly read-only without requiring motorized XY.
"""

from math import isclose, isfinite, sqrt
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from zen_heights import AF_DEFAULTS, PEAK_QUALITY_FIELDS, face_parameters
from zen_scan_path import parse_points, validate_prescan
from .. import theme
from ..widgets import hbox, label, vbox


HEIGHT_PRESETS = {
    "fast": {
        "label": "快速",
        "prescan_half_um": 30.0,
        "half_um": 10.0,
        "interval_um": 2.0,
        "roi_area_px": 100,
    },
    "standard": {
        "label": "标准",
        "prescan_half_um": 30.0,
        "half_um": 10.0,
        "interval_um": 1.0,
        "roi_area_px": 100,
    },
    "fine": {
        "label": "精细",
        "prescan_half_um": 30.0,
        "half_um": 10.0,
        "interval_um": 0.5,
        "roi_area_px": 1,
    },
}

ROI_SIZE_OPTIONS = [
    ("1×1 pixel", 1),
    ("5×5 pixel", 25),
    ("10×10 pixel", 100),
    ("20×20 pixel", 400),
]


def format_roi_size(area_px) -> str:
    try:
        area = int(round(float(area_px)))
    except (TypeError, ValueError):
        return f"{area_px} pixel²"
    if area <= 0:
        return f"{area_px} pixel²"
    side = int(round(sqrt(area)))
    if side * side == area:
        return f"{side}×{side} pixel"
    return f"{area} pixel²"


def _to_float(value, default=None):
    if value in ("", None):
        return default
    try:
        v = float(value)
        return v if isfinite(v) else default
    except (TypeError, ValueError):
        return default


def detect_height_preset(params: dict) -> str:
    """Detect whether concrete params match fast/standard/fine, else 'custom'."""
    mode = params.get("scan_mode", "af")
    pre = _to_float(params.get("prescan_half_um", AF_DEFAULTS["prescan_half_um"]))
    fine = _to_float(params.get("half_um", AF_DEFAULTS["half_um"]))
    step = _to_float(params.get("interval_um", AF_DEFAULTS["interval_um"]))
    roi = _to_float(params.get("roi_area_px", AF_DEFAULTS["roi_area_px"]))
    if pre is None or fine is None:
        return "custom"
    if mode == "af":
        if isclose(pre, 30.0, abs_tol=1e-6) and isclose(fine, 10.0, abs_tol=1e-6):
            return "standard"
        return "custom"
    if step is None or roi is None:
        return "custom"
    for key, spec in HEIGHT_PRESETS.items():
        if (
            isclose(pre, spec["prescan_half_um"], abs_tol=1e-6)
            and isclose(fine, spec["half_um"], abs_tol=1e-6)
            and isclose(step, spec["interval_um"], abs_tol=1e-6)
            and isclose(roi, float(spec["roi_area_px"]), abs_tol=1e-6)
        ):
            return key
    return "custom"


def apply_height_preset(params: dict, preset_key: str) -> list[str]:
    """Write concrete preset numbers into params without overwriting per-face overrides.

    Returns a list of face labels (e.g. ['Z1']) that kept their own override.
    """
    spec = HEIGHT_PRESETS.get(preset_key)
    if not spec:
        return []
    params["prescan_half_um"] = spec["prescan_half_um"]
    params["half_um"] = spec["half_um"]
    if params.get("scan_mode", "af") == "zstack":
        params["interval_um"] = spec["interval_um"]
        params["roi_area_px"] = spec["roi_area_px"]
    preserved = []
    count = int(params.get("surface_count", 3) or 3)
    for idx, face in enumerate(params.get("surfaces", [])[:count], 1):
        if isinstance(face, dict) and face.get("override"):
            preserved.append(f"Z{idx}")
    return preserved


def auto_select_grid_corners(points_um) -> list[int] | None:
    """Return sorted 4 corner indices if points form a valid rectangular grid."""
    try:
        coords = [(float(r[0]), float(r[1])) for r in points_um]
    except (ValueError, TypeError, IndexError):
        return None
    if len(coords) < 4:
        return None
    xs = sorted(set(round(x, 6) for x, _ in coords))
    ys = sorted(set(round(y, 6) for _, y in coords))
    if len(xs) < 2 or len(ys) < 2 or len(xs) * len(ys) != len(coords):
        return None
    targets = [(x, y) for y in (ys[0], ys[-1]) for x in (xs[0], xs[-1])]
    indices = []
    for tx, ty in targets:
        match = next(
            (i for i, (x, y) in enumerate(coords) if round(x, 6) == tx and round(y, 6) == ty),
            None,
        )
        if match is None:
            return None
        indices.append(match)
    try:
        validate_prescan(points_um, indices)
    except ValueError:
        return None
    return sorted(indices)


def summarize_path(points_um, prescan_indices) -> str:
    """Return concise multi-line summary of XY measurement path."""
    if not points_um:
        return "尚未配置测量点位\n点击“编辑路径”生成网格或导入坐标"
    coords = []
    for row in points_um:
        try:
            coords.append((float(row[0]), float(row[1])))
        except (ValueError, TypeError, IndexError):
            pass
    total = len(points_um)
    pre_count = len([i for i in (prescan_indices or []) if 0 <= i < total])
    if not coords:
        return f"{total} 个点位（坐标待补全）· {pre_count} 个预扫描点"
    xs = sorted(set(round(x, 6) for x, _ in coords))
    ys = sorted(set(round(y, 6) for _, y in coords))
    if len(xs) >= 2 and len(ys) >= 2 and len(xs) * len(ys) == len(coords):
        shape = f"{len(ys)} × {len(xs)} 矩形网格"
    else:
        shape = "自定义路径"
    min_x, max_x = min(x for x, _ in coords), max(x for x, _ in coords)
    min_y, max_y = min(y for _, y in coords), max(y for _, y in coords)
    return (
        f"{shape} · {total} 个视野 · {pre_count} 个预扫描点\n"
        f"X 范围：{min_x:g} ~ {max_x:g} µm · Y 范围：{min_y:g} ~ {max_y:g} µm"
    )


def _layer_count(half_um, interval_um):
    half = _to_float(half_um)
    step = _to_float(interval_um)
    if half is None or step is None or half <= 0 or step <= 0:
        return None
    return int(round((2.0 * half) / step)) + 1


def compute_height_workload(params: dict) -> str:
    """Compute exact workload summary from active effective parameters."""
    mode = params.get("scan_mode", "af")
    surface_count = int(params.get("surface_count", 3) or 3)
    surfaces = list(params.get("surfaces", []))[:surface_count]
    xy_mode = params.get("xy_mode", "motorized")
    if xy_mode == "current":
        total_points = 1
        prescan_points = 0
        fine_points = 1
        head = f"固定当前位置 × {surface_count} 面"
    else:
        points = params.get("points_um", []) or []
        total_points = len(points)
        pre_indices = [
            i for i in (params.get("prescan_indices") or []) if 0 <= i < total_points
        ]
        prescan_points = len(pre_indices)
        fine_points = max(0, total_points - prescan_points)
        head = f"{total_points} 个视野 × {surface_count} 面"

    if mode == "af":
        total_af = total_points * surface_count
        parts = [head, f"预计 {total_af} 次自动聚焦"]
        if params.get("af_photo"):
            parts.append(f"{total_af} 张共聚焦图像")
        return " · ".join(parts)

    # Z-stack mode
    total_stacks = total_points * surface_count
    total_layers = 0
    layers_valid = True
    for face in surfaces:
        af = face_parameters(params, face if isinstance(face, dict) else {})
        pre_layers = _layer_count(af.get("prescan_half_um"), af.get("interval_um"))
        fine_layers = _layer_count(af.get("half_um"), af.get("interval_um"))
        if xy_mode == "current":
            if fine_layers is None:
                layers_valid = False
            else:
                total_layers += fine_layers
        else:
            if (prescan_points and pre_layers is None) or (
                fine_points and fine_layers is None
            ):
                layers_valid = False
            else:
                total_layers += prescan_points * (pre_layers or 0) + fine_points * (
                    fine_layers or 0
                )
    if not layers_valid:
        return f"{head} · {total_stacks} 组 Z-stack（层数待补全扫描参数）"
    return f"{head} · {total_stacks} 组 Z-stack · 预计 {total_layers} 层原始图像"


class CollapsibleSection(QWidget):
    """Lightweight collapsible parameter section. Never resets hidden inputs."""

    def __init__(self, title: str, expanded: bool = False, parent=None):
        super().__init__(parent)
        self._title = title
        self._expanded = bool(expanded)
        outer = vbox(self, spacing=3, margins=(0, 2, 0, 2))
        self.toggle_button = QToolButton()
        self.toggle_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.toggle_button.setCheckable(True)
        self.toggle_button.setChecked(self._expanded)
        self.toggle_button.setStyleSheet(
            f"QToolButton {{ border: 1px solid {theme.LINE}; border-radius: 5px; "
            f"background: {theme.INSET}; color: {theme.INK}; font-weight: 600; "
            f"padding: 4px 8px; text-align: left; }}"
            f"QToolButton:hover {{ border-color: {theme.ACCENT}; }}"
        )
        self.toggle_button.setMinimumHeight(26)
        self.toggle_button.toggled.connect(self.set_expanded)
        outer.addWidget(self.toggle_button)

        self.body = QFrame()
        self.body.setStyleSheet(
            f"QFrame {{ background: {theme.CARD}; border: 1px solid {theme.LINE}; "
            f"border-radius: 5px; }}"
        )
        self.body_layout = QFormLayout(self.body)
        self.body_layout.setContentsMargins(8, 6, 8, 6)
        self.body_layout.setHorizontalSpacing(8)
        self.body_layout.setVerticalSpacing(5)
        self.body_layout.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.body.setVisible(self._expanded)
        outer.addWidget(self.body)
        self._refresh_header()

    def _refresh_header(self):
        arrow = "▼" if self._expanded else "▶"
        self.toggle_button.setText(f"{arrow} {self._title}")

    def set_expanded(self, expanded: bool):
        self._expanded = bool(expanded)
        self.body.setVisible(self._expanded)
        if self.toggle_button.isChecked() != self._expanded:
            self.toggle_button.blockSignals(True)
            self.toggle_button.setChecked(self._expanded)
            self.toggle_button.blockSignals(False)
        self._refresh_header()

    def is_expanded(self) -> bool:
        return self._expanded


class HeightPathDialog(QDialog):
    """Dedicated spacious dialog for editing Multi-Surface Height XY paths."""

    def __init__(self, page, node, key="points_um"):
        super().__init__(page)
        self.page = page
        self.node = node
        self.key = key
        self.read_only = page._read_only()
        self.setWindowTitle("编辑测量路径 · 设备绝对坐标 µm")
        self.resize(820, 560)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        self.summary_label = label("", role="muted", wrap=True)
        layout.addWidget(self.summary_label)

        body = QHBoxLayout()
        body.setSpacing(8)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["X · µm", "Y · µm", "Z · µm", "预扫描点"]
        )
        self.table.setColumnHidden(2, True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setEnabled(not self.read_only)
        body.addWidget(self.table, 3)

        from .path_preview import PathPreview

        self.preview = PathPreview(self.table)
        self.preview.setMinimumWidth(240)
        body.addWidget(self.preview, 2)
        layout.addLayout(body, 1)

        tools = QWidget()
        tl = QGridLayout(tools)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(6)
        self.add_btn = QPushButton("＋添加点位", clicked=self._add_row)
        self.del_btn = QPushButton("删除所选", clicked=self._delete_row)
        self.up_btn = QPushButton("↑上移", clicked=lambda: self._move_row(-1))
        self.down_btn = QPushButton("↓下移", clicked=lambda: self._move_row(1))
        self.read_btn = QPushButton("读取当前 XY", clicked=self._read_current)
        self.grid_btn = QPushButton("批量生成网格…", clicked=self._generate_grid)
        self.corners_btn = QPushButton("自动选四角", clicked=self._select_corners)
        self.paste_btn = QPushButton("从 Excel 粘贴…", clicked=self._paste_excel)
        self.csv_btn = QPushButton("CSV 导入/导出")
        csv_menu = QMenu(self.csv_btn)
        csv_menu.addAction("导入 CSV（µm）…", self._import_csv)
        csv_menu.addAction("导出 CSV（µm）…", self._export_csv)
        self.csv_btn.setMenu(csv_menu)

        for idx, btn in enumerate(
            [self.add_btn, self.del_btn, self.up_btn, self.down_btn, self.read_btn]
        ):
            tl.addWidget(btn, 0, idx)
        for idx, btn in enumerate(
            [self.grid_btn, self.corners_btn, self.paste_btn, self.csv_btn]
        ):
            tl.addWidget(btn, 1, idx)
        tools.setEnabled(not self.read_only)
        layout.addWidget(tools)

        self.notice = label(
            "四点预测模式下只需提供 XY 坐标；规则矩形网格生成后会自动勾选四个角点。",
            role="muted",
            wrap=True,
        )
        layout.addWidget(self.notice)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("完成")
        buttons.rejected.connect(self.accept)
        layout.addWidget(buttons)

        self._loading = False
        self._load_table()
        self.table.itemChanged.connect(self._sync_from_table)

    def _load_table(self):
        self._loading = True
        p = self.node["params"]
        rows = p.get(self.key, [])
        prescan = set(p.get("prescan_indices", []))
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c in range(3):
                val = str(row[c]) if c < len(row) else ""
                item = QTableWidgetItem(val)
                if c == 2:
                    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.table.setItem(r, c, item)
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            check.setCheckState(Qt.Checked if r in prescan else Qt.Unchecked)
            self.table.setItem(r, 3, check)
        self._loading = False
        self.preview.update()
        self._refresh_summary()

    def _refresh_summary(self):
        p = self.node["params"]
        self.summary_label.setText(
            summarize_path(p.get(self.key, []), p.get("prescan_indices", []))
        )

    def _sync_from_table(self, *_):
        if self._loading or self.read_only:
            return
        p = self.node["params"]
        p[self.key] = [
            [
                self.table.item(r, c).text() if self.table.item(r, c) else ""
                for c in range(3)
            ]
            for r in range(self.table.rowCount())
        ]
        p["prescan_indices"] = [
            r
            for r in range(self.table.rowCount())
            if self.table.item(r, 3) and self.table.item(r, 3).checkState() == Qt.Checked
        ]
        self.page.mark_dirty()
        self._refresh_summary()

    def _add_row(self):
        if self.read_only:
            return
        self._loading = True
        r = self.table.rowCount()
        self.table.insertRow(r)
        for c in range(3):
            item = QTableWidgetItem("")
            if c == 2:
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            self.table.setItem(r, c, item)
        check = QTableWidgetItem()
        check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
        check.setCheckState(Qt.Unchecked)
        self.table.setItem(r, 3, check)
        self._loading = False
        self.table.setCurrentCell(r, 0)
        self._sync_from_table()

    def _delete_row(self):
        if self.read_only:
            return
        r = self.table.currentRow()
        if r >= 0:
            self.table.removeRow(r)
            self._sync_from_table()

    def _move_row(self, delta):
        if self.read_only:
            return
        r = self.table.currentRow()
        target = r + delta
        p = self.node["params"]
        rows = list(p.get(self.key, []))
        if not (0 <= r < len(rows) and 0 <= target < len(rows)):
            return
        rows[r], rows[target] = rows[target], rows[r]
        pre = set(p.get("prescan_indices", []))
        new_pre = set()
        for idx in pre:
            if idx == r:
                new_pre.add(target)
            elif idx == target:
                new_pre.add(r)
            else:
                new_pre.add(idx)
        p[self.key] = rows
        p["prescan_indices"] = sorted(new_pre)
        self.page.mark_dirty()
        self._load_table()
        self.table.setCurrentCell(target, 0)

    def _read_current(self):
        if self.read_only:
            return
        self.page.point_table = self.table
        self.page._points_target = (self.node["step_id"], self.key)
        self.page.teach_tilt()

    def _apply_points(self, points, append=False, auto_corners=False):
        p = self.node["params"]
        combined = (p.get(self.key, []) if append else []) + points
        checked = parse_points(
            "\n".join("\t".join(str(v) for v in row) for row in combined)
        )
        p[self.key] = checked
        if auto_corners:
            corners = auto_select_grid_corners(checked)
            if corners is not None:
                p["prescan_indices"] = corners
                self.notice.setText(
                    f"已生成 {len(checked)} 个点位，并自动选择四个角点作为预扫描点。"
                )
            else:
                p["prescan_indices"] = []
                self.notice.setText(
                    f"已应用 {len(checked)} 个点位；非规则矩形路径，请手动勾选四个分布合适的预扫描点。"
                )
        else:
            corners = auto_select_grid_corners(checked)
            if corners is not None:
                p["prescan_indices"] = corners
                self.notice.setText(
                    f"已应用 {len(checked)} 个点位，并自动识别四个矩形角点作为预扫描点。"
                )
            else:
                p["prescan_indices"] = []
                self.notice.setText(
                    f"已应用 {len(checked)} 个点位；请手动勾选四个预扫描点。"
                )
        self.page.mark_dirty()
        self._load_table()

    def _generate_grid(self):
        if self.read_only:
            return
        from .path_tools import PathDialog

        self.page.path_dialog = PathDialog(self.page)
        if self.page.path_dialog.exec() == QDialog.Accepted:
            try:
                is_grid = self.page.path_dialog.kind.currentData() == "grid"
                append = self.page.path_dialog.apply_mode.currentIndex() == 1
                self._apply_points(
                    self.page.path_dialog.points,
                    append=append,
                    auto_corners=is_grid and not append,
                )
            except ValueError as e:
                self.notice.setText(str(e))

    def _select_corners(self):
        if self.read_only:
            return
        p = self.node["params"]
        corners = auto_select_grid_corners(p.get(self.key, []))
        if corners is None:
            self.notice.setText(
                "当前路径没有四个规则矩形角点，请手动勾选四个分布合适的预扫描点。"
            )
            return
        p["prescan_indices"] = corners
        self.page.mark_dirty()
        self._load_table()
        self.notice.setText("已自动勾选四个矩形角点作为预扫描点。")

    def _paste_excel(self):
        if self.read_only:
            return
        text, ok = QInputDialog.getMultiLineText(
            self,
            "从 Excel 粘贴点位 · µm",
            "粘贴两列 X/Y（µm，无表头）。",
            QApplication.clipboard().text(),
        )
        if ok:
            try:
                self._apply_points(parse_points(text))
            except ValueError as e:
                self.notice.setText("粘贴未应用：" + str(e))

    def _import_csv(self):
        if self.read_only:
            return
        file, _ = QFileDialog.getOpenFileName(
            self, "导入设备绝对坐标 CSV · µm", "", "CSV (*.csv)"
        )
        if file:
            try:
                from pathlib import Path

                self._apply_points(
                    parse_points(Path(file).read_text(encoding="utf-8-sig"))
                )
            except (OSError, UnicodeError, ValueError) as e:
                self.notice.setText("导入失败：" + str(e))

    def _export_csv(self):
        try:
            points = parse_points(
                "\n".join(
                    "\t".join(str(v) for v in row)
                    for row in self.node["params"].get(self.key, [])
                )
            )
            file, _ = QFileDialog.getSaveFileName(
                self, "导出设备绝对坐标 CSV · µm", "scan_path_um.csv", "CSV (*.csv)"
            )
            if file:
                from pathlib import Path

                Path(file).write_text(
                    "X_um,Y_um,Z_um\n"
                    + "\n".join(",".join(str(v) for v in row) for row in points),
                    encoding="utf-8-sig",
                )
        except (ValueError, OSError) as e:
            self.notice.setText("导出失败：" + str(e))


def build_height_editor(page, node):
    """Build the V2.17.0 4-section Multi-Surface Height Scan parameter UI."""
    p = node["params"]
    read_only = page._read_only()
    mode = p.setdefault("scan_mode", "af")
    surface_count = int(p.setdefault("surface_count", 3) or 3)
    xy_mode = p.setdefault("xy_mode", "motorized")
    surfaces = p.setdefault("surfaces", [])
    while len(surfaces) < 3:
        surfaces.append(dict(experiment="", z_um="", override=False))

    # Session-local UI expand state per step (never written to recipe JSON).
    ui_state = getattr(page, "_height_ui_state", None)
    if ui_state is None:
        ui_state = {}
        page._height_ui_state = ui_state
    step_state = ui_state.setdefault(
        node["step_id"],
        {
            "custom_open": False,
            "adv_scan": False,
            "adv_quality": False,
            "adv_limits": False,
        },
    )

    page.height_z_edits = {}
    page.height_sections = {}

    def _refresh_live_summaries():
        if hasattr(page, "height_windows"):
            page.update_height_windows(p)
        if hasattr(page, "height_workload_label"):
            page.height_workload_label.setText(compute_height_workload(p))
        if hasattr(page, "height_preset_summary"):
            _update_preset_summary()

    def _update_preset_summary():
        pre = p.get("prescan_half_um", AF_DEFAULTS["prescan_half_um"])
        fine = p.get("half_um", AF_DEFAULTS["half_um"])
        if p.get("scan_mode", "af") == "zstack":
            step = p.get("interval_um", AF_DEFAULTS["interval_um"])
            roi = format_roi_size(p.get("roi_area_px", AF_DEFAULTS["roi_area_px"]))
            if p.get("xy_mode") == "current":
                txt = f"扫描 ±{fine} µm · Z 步进 {step} µm · 拟合区域 {roi}"
            else:
                txt = f"预扫描 ±{pre} µm · 精扫描 ±{fine} µm · Z 步进 {step} µm · 拟合区域 {roi}"
        else:
            if p.get("xy_mode") == "current":
                txt = f"AF 搜索 ±{fine} µm"
            else:
                txt = f"预扫描 ±{pre} µm · 精扫描 ±{fine} µm"
        page.height_preset_summary.setText(txt)

    def _bind_line_edit(container, key, default=""):
        val = container.get(key, default)
        text = "" if val is None else str(val)
        edit = QLineEdit(text)
        edit.setReadOnly(read_only)
        page.param_edits[key] = edit

        def on_text(t):
            if not page._loading and not page._read_only():
                page._set(container, key, t)
                _sync_preset_combo()
                _refresh_live_summaries()

        edit.textChanged.connect(on_text)
        return edit

    # =========================================================================
    # Section 1: 测量方式
    # =========================================================================
    sec1_title = label("一、测量方式", role="h3")
    page.form.addRow(sec1_title)

    mode_row = QWidget()
    ml = hbox(mode_row, spacing=6, margins=0)
    scan_combo = QComboBox()
    scan_combo.setObjectName("height_scan_mode")
    scan_combo.addItem("AF 测高", "af")
    scan_combo.addItem("Z-stack 测高", "zstack")
    scan_combo.setCurrentIndex(max(0, scan_combo.findData(mode)))
    scan_combo.setEnabled(not read_only)
    scan_combo.currentIndexChanged.connect(
        lambda _: (
            page._set(p, "scan_mode", scan_combo.currentData()),
            page.queue_params_refresh(),
        )
    )
    ml.addWidget(label("测高方式", role="muted"))
    ml.addWidget(scan_combo, 1)

    face_combo = QComboBox()
    face_combo.setObjectName("height_surface_count")
    face_combo.addItem("两面", 2)
    face_combo.addItem("三面", 3)
    face_combo.setCurrentIndex(max(0, face_combo.findData(surface_count)))
    face_combo.setEnabled(not read_only)
    face_combo.currentIndexChanged.connect(
        lambda _: (
            page._set(p, "surface_count", face_combo.currentData()),
            page.queue_params_refresh(),
        )
    )
    ml.addWidget(label("面数", role="muted"))
    ml.addWidget(face_combo, 1)

    xy_combo = QComboBox()
    xy_combo.setObjectName("height_xy_mode")
    xy_combo.addItem("XY 路径", "motorized")
    xy_combo.addItem("固定当前位置", "current")
    xy_combo.setCurrentIndex(max(0, xy_combo.findData(xy_mode)))
    xy_combo.setEnabled(not read_only)
    xy_combo.currentIndexChanged.connect(
        lambda _: (
            page._set(p, "xy_mode", xy_combo.currentData()),
            page.queue_params_refresh(),
        )
    )
    ml.addWidget(label("点位", role="muted"))
    ml.addWidget(xy_combo, 1)
    page.form.addRow(mode_row)

    if mode == "af":
        af_photo = QCheckBox("AF 聚焦后拍摄共聚焦图像")
        af_photo.setObjectName("height_af_photo")
        af_photo.setChecked(bool(p.get("af_photo", False)))
        af_photo.setEnabled(not read_only)
        af_photo.toggled.connect(
            lambda v: (
                page._set(p, "af_photo", v),
                _refresh_live_summaries(),
            )
        )
        page.form.addRow(af_photo)

    # =========================================================================
    # Section 2: 测量面配置
    # =========================================================================
    sec2_head = QWidget()
    s2h = hbox(sec2_head, spacing=6, margins=0)
    s2h.addWidget(label("二、测量面配置", role="h3"))
    s2h.addStretch(1)
    refresh_exp_btn = QPushButton("刷新 ZEN 实验", clicked=page.refresh_experiments)
    refresh_exp_btn.setToolTip("只读读取当前已连接 ZEN 的实验名称列表")
    s2h.addWidget(refresh_exp_btn)
    page.form.addRow(sec2_head)

    face_grid_widget = QFrame()
    face_grid_widget.setStyleSheet(
        f"QFrame {{ background: {theme.INSET}; border: 1px solid {theme.LINE}; border-radius: 5px; }}"
    )
    fg = QGridLayout(face_grid_widget)
    fg.setContentsMargins(6, 6, 6, 6)
    fg.setHorizontalSpacing(6)
    fg.setVerticalSpacing(5)
    fg.addWidget(label("测量面", role="muted"), 0, 0)
    exp_hdr = label("ZEN 实验", role="muted")
    exp_hdr.setToolTip("填写 ZEN 软件中的实验名称，不是工作站内部配方名称")
    fg.addWidget(exp_hdr, 0, 1)
    fg.addWidget(label("初始 Z (µm)", role="muted"), 0, 2)
    fg.addWidget(label("操作", role="muted"), 0, 3)
    fg.setColumnStretch(1, 3)
    fg.setColumnStretch(2, 2)

    for idx in range(surface_count):
        face = surfaces[idx]
        lbl = label(f"Z{idx + 1}")
        lbl.setStyleSheet("font-weight: 700; border: none;")
        fg.addWidget(lbl, idx + 1, 0)

        exp_val = str(face.get("experiment", ""))
        exp_combo = QComboBox()
        exp_combo.setEditable(True)
        exp_combo.setToolTip("ZEN 实验名称（非工作站配方名）；可手动输入或从已读取列表选择")
        exp_combo.addItems(list(dict.fromkeys([exp_val] + page.experiment_names)))
        exp_combo.setCurrentText(exp_val)
        exp_combo.setEnabled(not read_only)
        exp_combo.lineEdit().setPlaceholderText("输入 ZEN 实验名")
        exp_combo.lineEdit().textChanged.connect(
            lambda t, f=face: (
                page._set(f, "experiment", t)
                if not page._loading and not page._read_only()
                else None
            )
        )
        fg.addWidget(exp_combo, idx + 1, 1)

        z_val = face.get("z_um", "")
        z_edit = QLineEdit("" if z_val is None else str(z_val))
        z_edit.setReadOnly(read_only)
        z_edit.setPlaceholderText("µm")
        z_edit.textChanged.connect(
            lambda t, f=face: (
                (
                    page._set(f, "z_um", t),
                    _refresh_live_summaries(),
                )
                if not page._loading and not page._read_only()
                else None
            )
        )
        page.height_z_edits[idx] = z_edit
        fg.addWidget(z_edit, idx + 1, 2)

        teach_btn = QPushButton("示教", clicked=lambda checked=False, i=idx: page.teach_height_z(i))
        teach_btn.setToolTip("只读读取当前设备 Z 并填入初始 Z（不移动设备，不读取 XY）")
        teach_btn.setEnabled(not read_only)
        teach_btn.setFixedWidth(52)
        fg.addWidget(teach_btn, idx + 1, 3)

    page.form.addRow(face_grid_widget)

    preview_row = QWidget()
    pr_lay = hbox(preview_row, spacing=8, margins=0)
    preview_btn = QPushButton("单点试扫", clicked=page.prepare_height_preview)
    preview_btn.setToolTip("在当前 XY 位置按各面初始 Z 执行一次试扫，不移动 XY")
    preview_btn.setEnabled(not read_only)
    pr_lay.addWidget(preview_btn)
    page.height_windows = label("", wrap=True, role="muted")
    page.height_windows.setStyleSheet("font-size: 11.5px;")
    page.update_height_windows(p)
    pr_lay.addWidget(page.height_windows, 1)
    page.form.addRow(preview_row)

    # =========================================================================
    # Section 3: 扫描策略（预设 + 自定义）
    # =========================================================================
    page.form.addRow(label("三、扫描策略", role="h3"))

    preset_row = QWidget()
    ps_lay = hbox(preset_row, spacing=6, margins=0)
    preset_combo = QComboBox()
    preset_combo.setObjectName("height_preset_combo")
    if mode == "zstack":
        preset_combo.addItem("快速", "fast")
        preset_combo.addItem("标准", "standard")
        preset_combo.addItem("精细", "fine")
        preset_combo.addItem("自定义", "custom")
    else:
        preset_combo.addItem("标准", "standard")
        preset_combo.addItem("自定义", "custom")
    current_preset = detect_height_preset(p)
    preset_combo.setCurrentIndex(max(0, preset_combo.findData(current_preset)))
    preset_combo.setEnabled(not read_only)
    ps_lay.addWidget(label("扫描方案", role="muted"))
    ps_lay.addWidget(preset_combo, 1)

    adjust_btn = QPushButton("调整参数")
    adjust_btn.setCheckable(True)
    adjust_btn.setChecked(step_state["custom_open"] or current_preset == "custom")
    ps_lay.addWidget(adjust_btn)
    page.form.addRow(preset_row)

    page.height_preset_summary = label("", role="muted", wrap=True)
    page.height_preset_summary.setStyleSheet("font-size: 11.5px;")
    _update_preset_summary()
    page.form.addRow(page.height_preset_summary)

    custom_box = QFrame()
    custom_box.setStyleSheet(
        f"QFrame {{ background: {theme.INSET}; border: 1px solid {theme.LINE}; border-radius: 5px; }}"
    )
    cb_form = QFormLayout(custom_box)
    cb_form.setContentsMargins(8, 6, 8, 6)
    cb_form.setHorizontalSpacing(8)
    cb_form.setVerticalSpacing(4)
    if xy_mode == "motorized":
        cb_form.addRow(
            "预扫描半范围 · µm",
            _bind_line_edit(p, "prescan_half_um", AF_DEFAULTS["prescan_half_um"]),
        )
    cb_form.addRow(
        "精扫描半范围 · µm" if xy_mode == "motorized" else "扫描半范围 · µm",
        _bind_line_edit(p, "half_um", AF_DEFAULTS["half_um"]),
    )
    if mode == "zstack":
        cb_form.addRow(
            "Z 步进 · µm",
            _bind_line_edit(p, "interval_um", AF_DEFAULTS["interval_um"]),
        )
        roi_row = QWidget()
        rr = hbox(roi_row, spacing=6, margins=0)
        roi_combo = QComboBox()
        roi_combo.setObjectName("height_roi_combo")
        for text, area in ROI_SIZE_OPTIONS:
            roi_combo.addItem(text, area)
        roi_combo.addItem("自定义面积", None)
        cur_roi = _to_float(p.get("roi_area_px", AF_DEFAULTS["roi_area_px"]), 100)
        matched_idx = next(
            (i for i, (_, area) in enumerate(ROI_SIZE_OPTIONS) if isclose(cur_roi, area, abs_tol=1e-6)),
            len(ROI_SIZE_OPTIONS),
        )
        roi_combo.setCurrentIndex(matched_idx)
        roi_combo.setEnabled(not read_only)
        roi_edit = _bind_line_edit(p, "roi_area_px", AF_DEFAULTS["roi_area_px"])
        roi_edit.setFixedWidth(72)
        roi_edit.setToolTip("拟合区域像素面积（1×1=1，5×5=25，10×10=100，20×20=400）")

        def on_roi_combo(_):
            area = roi_combo.currentData()
            if area is not None and not page._loading and not page._read_only():
                roi_edit.setText(str(area))

        roi_combo.currentIndexChanged.connect(on_roi_combo)
        rr.addWidget(roi_combo, 1)
        rr.addWidget(roi_edit)
        cb_form.addRow("拟合区域", roi_row)

    custom_box.setVisible(adjust_btn.isChecked())
    page.form.addRow(custom_box)

    def _toggle_custom(checked):
        step_state["custom_open"] = bool(checked)
        custom_box.setVisible(bool(checked))

    adjust_btn.toggled.connect(_toggle_custom)

    def _sync_preset_combo():
        detected = detect_height_preset(p)
        idx = preset_combo.findData(detected)
        if idx >= 0 and preset_combo.currentIndex() != idx:
            preset_combo.blockSignals(True)
            preset_combo.setCurrentIndex(idx)
            preset_combo.blockSignals(False)

    def _on_preset_changed(_):
        if page._loading or page._read_only():
            return
        key = preset_combo.currentData()
        if key == "custom":
            adjust_btn.setChecked(True)
            return
        preserved = apply_height_preset(p, key)
        page.mark_dirty()
        if preserved:
            page.validation_hint.setText(
                f"已应用“{HEIGHT_PRESETS[key]['label']}”方案；"
                + "、".join(preserved)
                + " 启用了各面独立参数，已保留其独立设置。"
            )
        page.queue_params_refresh()

    preset_combo.currentIndexChanged.connect(_on_preset_changed)

    # =========================================================================
    # Section 4: 测量路径（仅 XY 路径模式）
    # =========================================================================
    if xy_mode == "motorized":
        page.form.addRow(label("四、测量路径", role="h3"))
        path_card = QFrame()
        path_card.setStyleSheet(
            f"QFrame {{ background: {theme.INSET}; border: 1px solid {theme.LINE}; border-radius: 5px; }}"
        )
        pc_lay = vbox(path_card, spacing=5, margins=(8, 6, 8, 6))
        page.height_path_summary = label(
            summarize_path(p.get("points_um", []), p.get("prescan_indices", [])),
            wrap=True,
        )
        page.height_path_summary.setStyleSheet("border: none; font-size: 12px;")
        pc_lay.addWidget(page.height_path_summary)

        path_btns = QWidget()
        pb = hbox(path_btns, spacing=6, margins=0)

        def open_path_dialog():
            dlg = HeightPathDialog(page, node, "points_um")
            page.height_path_dialog = dlg
            dlg.exec()
            page.refresh_params()

        def quick_import_path():
            if page._read_only():
                return
            file, _ = QFileDialog.getOpenFileName(
                page, "导入设备绝对坐标 CSV · µm", "", "CSV (*.csv)"
            )
            if file:
                try:
                    from pathlib import Path

                    pts = parse_points(Path(file).read_text(encoding="utf-8-sig"))
                    p["points_um"] = pts
                    corners = auto_select_grid_corners(pts)
                    p["prescan_indices"] = corners if corners is not None else []
                    page.mark_dirty()
                    page.refresh_params()
                except (OSError, UnicodeError, ValueError) as e:
                    page.validation_hint.setText("导入失败：" + str(e))

        edit_path_btn = QPushButton("编辑路径", clicked=open_path_dialog)
        import_path_btn = QPushButton("导入路径", clicked=quick_import_path)
        import_path_btn.setEnabled(not read_only)
        pb.addWidget(edit_path_btn)
        pb.addWidget(import_path_btn)
        pb.addStretch(1)
        pc_lay.addWidget(path_btns)
        page.form.addRow(path_card)

    # =========================================================================
    # Collapsible Advanced Sections (collapsed by default)
    # =========================================================================
    adv_scan = CollapsibleSection("高级扫描参数", expanded=step_state["adv_scan"])
    adv_scan.toggle_button.toggled.connect(lambda v: step_state.__setitem__("adv_scan", bool(v)))
    if xy_mode == "motorized":
        adv_scan.body_layout.addRow(
            "预扫描超时 · s",
            _bind_line_edit(p, "prescan_timeout_s", AF_DEFAULTS["prescan_timeout_s"]),
        )
        adv_scan.body_layout.addRow(
            "预测平面最大残差 · µm",
            _bind_line_edit(p, "max_prediction_residual_um", 5),
        )
    adv_scan.body_layout.addRow(
        "精扫描超时 · s" if xy_mode == "motorized" else "扫描超时 · s",
        _bind_line_edit(p, "timeout_s", AF_DEFAULTS["timeout_s"]),
    )

    # Per-face independent overrides (keep height_override_{idx} objectName!)
    for idx in range(surface_count):
        face = surfaces[idx]
        ov = QCheckBox(f"Z{idx + 1} 使用独立扫描参数")
        ov.setObjectName(f"height_override_{idx}")
        ov.setChecked(bool(face.get("override")))
        ov.setEnabled(not read_only)
        ov.toggled.connect(
            lambda checked, f=face: (
                step_state.__setitem__("adv_scan", True),
                page.set_height_override(p, f, checked),
            )
        )
        adv_scan.body_layout.addRow(ov)
        if face.get("override"):
            per_fields = [
                ("half_um", f"Z{idx + 1} 精扫描半范围 · µm"),
                ("timeout_s", f"Z{idx + 1} 精扫描超时 · s"),
            ]
            if xy_mode == "motorized":
                per_fields = [
                    ("prescan_half_um", f"Z{idx + 1} 预扫描半范围 · µm"),
                    ("prescan_timeout_s", f"Z{idx + 1} 预扫描超时 · s"),
                ] + per_fields
            if mode == "zstack":
                per_fields += [
                    ("interval_um", f"Z{idx + 1} Z 步进 · µm"),
                    ("roi_area_px", f"Z{idx + 1} 拟合区域面积 · px"),
                ]
            for fk, ftitle in per_fields:
                e = QLineEdit(str(face.get(fk, p.get(fk, AF_DEFAULTS[fk]))))
                e.setReadOnly(read_only)
                e.textChanged.connect(
                    lambda t, f=face, k=fk: (
                        (page._set(f, k, t), _refresh_live_summaries())
                        if not page._loading and not page._read_only()
                        else None
                    )
                )
                adv_scan.body_layout.addRow(ftitle, e)

    page.height_sections["adv_scan"] = adv_scan
    page.form.addRow(adv_scan)

    if mode == "zstack":
        adv_quality = CollapsibleSection(
            "高斯拟合与质量控制", expanded=step_state["adv_quality"]
        )
        adv_quality.toggle_button.toggled.connect(
            lambda v: step_state.__setitem__("adv_quality", bool(v))
        )
        quality_labels = [
            ("min_prominence", "最小峰突出度"),
            ("min_prominence_fraction", "最小相对峰突出度"),
            ("min_snr", "最小峰信噪比"),
            ("min_valid_roi_fraction", "最小有效 ROI 比例"),
        ]
        for qk, qtitle in quality_labels:
            adv_quality.body_layout.addRow(qtitle, _bind_line_edit(p, qk, p.get(qk, "")))
        flat = QCheckBox("拒绝平顶峰")
        flat.setChecked(bool(p.get("reject_flat_top", True)))
        flat.setEnabled(not read_only)
        flat.toggled.connect(lambda v: page._set(p, "reject_flat_top", v))
        adv_quality.body_layout.addRow(flat)
        page.height_sections["adv_quality"] = adv_quality
        page.form.addRow(adv_quality)

    adv_limits = CollapsibleSection("结果判定（高度差规格限）", expanded=step_state["adv_limits"])
    adv_limits.toggle_button.toggled.connect(
        lambda v: step_state.__setitem__("adv_limits", bool(v))
    )
    limit_fields = [
        ("dz21_min_um", "Z2−Z1 下限 · µm"),
        ("dz21_max_um", "Z2−Z1 上限 · µm"),
    ]
    if surface_count == 3:
        limit_fields += [
            ("dz32_min_um", "Z3−Z2 下限 · µm"),
            ("dz32_max_um", "Z3−Z2 上限 · µm"),
        ]
    for lk, ltitle in limit_fields:
        adv_limits.body_layout.addRow(ltitle, _bind_line_edit(p, lk, ""))
    page.height_sections["adv_limits"] = adv_limits
    page.form.addRow(adv_limits)

    # =========================================================================
    # Workload Summary (bottom of params)
    # =========================================================================
    workload_box = QFrame()
    workload_box.setStyleSheet(
        f"QFrame {{ background: {theme.ACCENT_SOFT}; border: 1px solid #c5d9f5; border-radius: 5px; }}"
    )
    wl = vbox(workload_box, spacing=2, margins=(8, 6, 8, 6))
    wl_title = label("测量工作量摘要", role="muted")
    wl_title.setStyleSheet(f"border: none; font-size: 11px; color: {theme.ACCENT_INK}; font-weight: 600;")
    wl.addWidget(wl_title)
    page.height_workload_label = label(compute_height_workload(p), wrap=True)
    page.height_workload_label.setStyleSheet(f"border: none; font-size: 12px; color: {theme.INK}; font-weight: 600;")
    wl.addWidget(page.height_workload_label)
    page.form.addRow(workload_box)
