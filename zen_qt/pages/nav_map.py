"""Keyence-style interactive Navigation Map workspace.

Features:
- Load any saved `TileScan_*` folder (`tiles.csv` + `M*.tif`) or run a new ZEN native Tile Scan.
- Stitch tiles into a sample-natural physical coordinate canvas using verified XY stage axis rules.
- Live red FOV rectangle & crosshair tracking `SimpleStageService.GetPosition()`.
- Click / double-click on map to move stage via `Workflow.motion_device(...).move_xy()` with explicit
  safety confirmation (works in both standard 3/3 and V2.18.0 3/0 position-stability compat modes).
- Point teaching and drag-box N×M measurement grid generation (serpentine + 4-corner pre-scan flags)
  with CSV export and clipboard copy.
"""

from __future__ import annotations

from math import hypot, isfinite
from pathlib import Path
from threading import Thread
from uuid import uuid4

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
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
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from zen_hardware.tiles_capture import run_tile_scan_trial
from zen_hardware.tiles_gateway import DEFAULT_EXAMPLE_SPEC, prepare_tile_experiment
from zen_navmap import (
    NavGridPoint,
    NavTile,
    StageAxisConvention,
    StitchedNavMap,
    build_demo_tiles,
    export_points_csv,
    generate_nav_grid,
    load_tile_scan_folder,
    stitch_tiles,
    verify_tile_overlap_orientation,
)
from zen_recipe_compile import number
from zen_records import RunRecords, write_json
from .. import theme
from ..widgets import Card, Pill, hbox, label, vbox


class NavMapCanvas(QWidget):
    """High-contrast interactive zoom/pan stitched navigation map canvas."""

    cursorMoved = Signal(float, float)
    targetPicked = Signal(float, float, bool)  # x_um, y_um, request_move_now
    pointTaught = Signal(float, float)
    pointRemoved = Signal(int)
    boxSelected = Signal(float, float, float, float)  # x1, y1, x2, y2

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(420, 320)
        self.setFocusPolicy(Qt.StrongFocus)

        self._nav_map: StitchedNavMap | None = None
        self._pixmap: QPixmap | None = None
        self._zoom: float = 1.0
        self._offset = QPointF(0.0, 0.0)  # canvas (0, 0) position in widget coords
        self._mode: str = "click_move"  # click_move | teach_points | box_grid
        self._show_tile_grid: bool = True

        self._live_xy: tuple[float, float] | None = None
        self._target_xy: tuple[float, float] | None = None
        self._cursor_xy: tuple[float, float] | None = None
        self._points: list[NavGridPoint] = []

        self._panning = False
        self._pan_start = QPointF()
        self._pan_origin = QPointF()
        self._box_dragging = False
        self._box_start_canvas = QPointF()
        self._box_end_canvas = QPointF()

    # ---------- state setters ----------

    def set_nav_map(self, nav_map: StitchedNavMap | None, *, fit: bool = True):
        self._nav_map = nav_map
        if nav_map is None:
            self._pixmap = None
        else:
            arr = nav_map.canvas_u8
            if arr.ndim == 2:
                qimg = QImage(
                    arr.data, arr.shape[1], arr.shape[0], arr.strides[0], QImage.Format_Grayscale8
                ).copy()
            else:
                qimg = QImage(
                    arr.data, arr.shape[1], arr.shape[0], arr.strides[0], QImage.Format_RGB888
                ).copy()
            self._pixmap = QPixmap.fromImage(qimg)
            if fit:
                self.fit_to_window()
        self.update()

    def set_mode(self, mode: str):
        self._mode = mode
        self._box_dragging = False
        if mode == "click_move":
            self.setCursor(Qt.CrossCursor)
        elif mode == "teach_points":
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.setCursor(Qt.CrossCursor)
        self.update()

    def set_show_tile_grid(self, show: bool):
        self._show_tile_grid = bool(show)
        self.update()

    def set_live_xy(self, xy_um: tuple[float, float] | None):
        self._live_xy = xy_um
        self.update()

    def set_target_xy(self, xy_um: tuple[float, float] | None):
        self._target_xy = xy_um
        self.update()

    def set_points(self, points: list[NavGridPoint]):
        self._points = list(points)
        self.update()

    def fit_to_window(self):
        if self._pixmap is None or self._pixmap.isNull():
            return
        vw = max(1.0, float(self.width()) - 24.0)
        vh = max(1.0, float(self.height()) - 24.0)
        pw = float(self._pixmap.width())
        ph = float(self._pixmap.height())
        self._zoom = max(0.05, min(vw / pw, vh / ph))
        self._offset = QPointF(
            (self.width() - pw * self._zoom) * 0.5,
            (self.height() - ph * self._zoom) * 0.5,
        )
        self.update()

    # ---------- coordinate transforms ----------

    def _widget_to_canvas(self, pt: QPointF) -> QPointF:
        return QPointF((pt.x() - self._offset.x()) / self._zoom, (pt.y() - self._offset.y()) / self._zoom)

    def _canvas_to_widget(self, u: float, v: float) -> QPointF:
        return QPointF(self._offset.x() + u * self._zoom, self._offset.y() + v * self._zoom)

    # ---------- mouse interactions ----------

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._pixmap is not None and self._offset == QPointF(0.0, 0.0):
            self.fit_to_window()

    def wheelEvent(self, event):
        if self._pixmap is None:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.18 if delta > 0 else (1.0 / 1.18)
        new_zoom = max(0.05, min(25.0, self._zoom * factor))
        pos = event.position()
        before = self._widget_to_canvas(pos)
        self._zoom = new_zoom
        self._offset = QPointF(pos.x() - before.x() * self._zoom, pos.y() - before.y() * self._zoom)
        self.update()

    def mousePressEvent(self, event):
        if self._nav_map is None:
            return
        pos = event.position()
        if event.button() == Qt.MiddleButton or (
            event.button() == Qt.LeftButton and (event.modifiers() & Qt.ShiftModifier)
        ):
            self._panning = True
            self._pan_start = pos
            self._pan_origin = QPointF(self._offset)
            self.setCursor(Qt.ClosedHandCursor)
            return

        if event.button() == Qt.RightButton:
            if self._mode == "teach_points" and self._points:
                c = self._widget_to_canvas(pos)
                x_um, y_um = self._nav_map.canvas_to_stage(c.x(), c.y())
                best_i = min(
                    range(len(self._points)),
                    key=lambda i: hypot(self._points[i].x_um - x_um, self._points[i].y_um - y_um),
                )
                self.pointRemoved.emit(best_i)
            else:
                # Right-drag pans cleanly as well
                self._panning = True
                self._pan_start = pos
                self._pan_origin = QPointF(self._offset)
                self.setCursor(Qt.ClosedHandCursor)
            return

        if event.button() == Qt.LeftButton:
            c = self._widget_to_canvas(pos)
            if self._mode == "box_grid":
                self._box_dragging = True
                self._box_start_canvas = c
                self._box_end_canvas = c
                self.update()
            elif self._mode == "teach_points":
                x_um, y_um = self._nav_map.canvas_to_stage(c.x(), c.y())
                self.pointTaught.emit(x_um, y_um)
            else:
                x_um, y_um = self._nav_map.canvas_to_stage(c.x(), c.y())
                self._target_xy = (x_um, y_um)
                self.targetPicked.emit(x_um, y_um, False)
                self.update()

    def mouseDoubleClickEvent(self, event):
        if self._nav_map is None:
            return
        if event.button() == Qt.LeftButton and self._mode == "click_move":
            c = self._widget_to_canvas(event.position())
            x_um, y_um = self._nav_map.canvas_to_stage(c.x(), c.y())
            self._target_xy = (x_um, y_um)
            self.targetPicked.emit(x_um, y_um, True)
            self.update()

    def mouseMoveEvent(self, event):
        pos = event.position()
        if self._panning:
            delta = pos - self._pan_start
            self._offset = self._pan_origin + delta
            self.update()
            return
        if self._nav_map is not None:
            c = self._widget_to_canvas(pos)
            x_um, y_um = self._nav_map.canvas_to_stage(c.x(), c.y())
            self._cursor_xy = (x_um, y_um)
            self.cursorMoved.emit(x_um, y_um)
            if self._box_dragging:
                self._box_end_canvas = c
            self.update()

    def mouseReleaseEvent(self, event):
        if self._panning:
            self._panning = False
            self.set_mode(self._mode)
            return
        if self._box_dragging and self._nav_map is not None:
            self._box_dragging = False
            p1 = self._box_start_canvas
            p2 = self._box_end_canvas
            if hypot(p2.x() - p1.x(), p2.y() - p1.y()) >= 4.0:
                x1, y1 = self._nav_map.canvas_to_stage(p1.x(), p1.y())
                x2, y2 = self._nav_map.canvas_to_stage(p2.x(), p2.y())
                self.boxSelected.emit(x1, y1, x2, y2)
            self.update()

    # ---------- painting ----------

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), QColor("#11161d"))

        if self._nav_map is None or self._pixmap is None:
            p.setPen(QColor("#8b98a8"))
            font = QFont()
            font.setPointSize(11)
            p.setFont(font)
            p.drawText(
                self.rect(),
                Qt.AlignCenter,
                "尚未加载导航地图\n\n请点击上方「打开 TileScan 目录」、「扫描新导航图」或「演示地图」\n"
                "支持滚轮缩放、右键/中键拖动平移、点击/双击定位移动",
            )
            return

        # 1. Stitched overview mosaic
        dest = QRectF(
            self._offset.x(),
            self._offset.y(),
            self._pixmap.width() * self._zoom,
            self._pixmap.height() * self._zoom,
        )
        p.drawPixmap(dest, self._pixmap, QRectF(self._pixmap.rect()))

        # 2. Optional tile grid & IDs
        if self._show_tile_grid:
            p.setPen(QPen(QColor(80, 175, 255, 110), 1.0, Qt.DashLine))
            p.setFont(QFont("Consolas", 8))
            for pl in self._nav_map.placements:
                tl = self._canvas_to_widget(pl.u0, pl.v0)
                br = self._canvas_to_widget(pl.u1, pl.v1)
                rect = QRectF(tl, br)
                p.drawRect(rect)
                if rect.width() > 38 and rect.height() > 24:
                    p.drawText(rect.adjusted(4, 2, -2, -2), Qt.AlignTop | Qt.AlignLeft, pl.tile_id)

        # 3. Taught / generated grid points & scan path
        if self._points:
            if len(self._points) >= 2:
                p.setPen(QPen(QColor(250, 204, 21, 160), 1.5))
                for a, b in zip(self._points, self._points[1:]):
                    pa = self._canvas_to_widget(*self._nav_map.stage_to_canvas(a.x_um, a.y_um))
                    pb = self._canvas_to_widget(*self._nav_map.stage_to_canvas(b.x_um, b.y_um))
                    p.drawLine(pa, pb)
            p.setFont(QFont("Consolas", 8, QFont.Bold))
            for pt in self._points:
                wpt = self._canvas_to_widget(*self._nav_map.stage_to_canvas(pt.x_um, pt.y_um))
                color = QColor("#f59e0b") if pt.is_corner else QColor("#22c55e")
                p.setPen(QPen(QColor("#0b1220"), 1.5))
                p.setBrush(color)
                p.drawEllipse(wpt, 5.0 if pt.is_corner else 4.0, 5.0 if pt.is_corner else 4.0)
                p.setPen(color)
                p.drawText(wpt + QPointF(7, -4), pt.point_id)
            p.setBrush(Qt.NoBrush)

        # 4. Active drag-select box
        if self._box_dragging:
            p1 = self._canvas_to_widget(self._box_start_canvas.x(), self._box_start_canvas.y())
            p2 = self._canvas_to_widget(self._box_end_canvas.x(), self._box_end_canvas.y())
            box = QRectF(p1, p2).normalized()
            p.setPen(QPen(QColor("#38bdf8"), 2.0, Qt.DashLine))
            p.fillRect(box, QColor(56, 189, 248, 35))
            p.drawRect(box)

        # 5. Live stage FOV rectangle & red crosshair
        live_center = None
        if self._live_xy is not None:
            lx, ly = self._live_xy
            u0, v0, fw, fh = self._nav_map.fov_rect_canvas(lx, ly)
            tl = self._canvas_to_widget(u0, v0)
            br = self._canvas_to_widget(u0 + fw, v0 + fh)
            fov_rect = QRectF(tl, br)
            live_center = fov_rect.center()
            p.setPen(QPen(QColor("#ef4444"), 2.0))
            p.drawRect(fov_rect)
            p.drawLine(live_center + QPointF(-10, 0), live_center + QPointF(10, 0))
            p.drawLine(live_center + QPointF(0, -10), live_center + QPointF(0, 10))
            p.setFont(QFont("Sans Serif", 8, QFont.Bold))
            p.drawText(fov_rect.topLeft() + QPointF(3, -5), "当前视野 (Live FOV)")

        # 6. Clicked target cyan crosshair & vector arrow from live FOV
        if self._target_xy is not None:
            tx, ty = self._target_xy
            tu, tv = self._nav_map.stage_to_canvas(tx, ty)
            tpt = self._canvas_to_widget(tu, tv)
            if live_center is not None:
                p.setPen(QPen(QColor(56, 189, 248, 175), 1.5, Qt.DotLine))
                p.drawLine(live_center, tpt)
            p.setPen(QPen(QColor("#06b6d4"), 2.0))
            p.drawEllipse(tpt, 7.0, 7.0)
            p.drawLine(tpt + QPointF(-13, 0), tpt + QPointF(13, 0))
            p.drawLine(tpt + QPointF(0, -13), tpt + QPointF(0, 13))
            p.setFont(QFont("Consolas", 8, QFont.Bold))
            p.drawText(tpt + QPointF(10, -8), f"目标 ({tx:.1f}, {ty:.1f})")

        # 7. Scale bar (bottom-left)
        self._draw_scale_bar(p)
        # 8. Orientation compass (top-right)
        self._draw_compass(p)
        # 9. Cursor HUD (bottom-right)
        self._draw_hud(p)

    def _draw_scale_bar(self, p: QPainter):
        if self._nav_map is None:
            return
        um_per_widget_px = self._nav_map.scale_x_um / max(self._zoom, 1e-6)
        target_um = um_per_widget_px * 110.0
        nice_steps = (50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000)
        bar_um = min(nice_steps, key=lambda s: abs(s - target_um))
        bar_px = bar_um / um_per_widget_px
        bar_px = max(35.0, min(220.0, bar_px))
        label_txt = f"{bar_um / 1000.0:g} mm" if bar_um >= 1000 else f"{bar_um:g} µm"

        x0 = 16.0
        y0 = float(self.height()) - 22.0
        p.fillRect(QRectF(x0 - 6, y0 - 22, bar_px + 14, 30), QColor(15, 23, 42, 185))
        p.setPen(QPen(QColor("#f8fafc"), 2.5))
        p.drawLine(QPointF(x0, y0), QPointF(x0 + bar_px, y0))
        p.drawLine(QPointF(x0, y0 - 4), QPointF(x0, y0 + 2))
        p.drawLine(QPointF(x0 + bar_px, y0 - 4), QPointF(x0 + bar_px, y0 + 2))
        p.setFont(QFont("Consolas", 9, QFont.Bold))
        p.drawText(QRectF(x0, y0 - 20, bar_px, 16), Qt.AlignCenter, label_txt)

    def _draw_compass(self, p: QPainter):
        if self._nav_map is None:
            return
        conv = self._nav_map.convention
        top_sign = "+Y" if conv.y_sign < 0 else "-Y"
        bot_sign = "-Y" if conv.y_sign < 0 else "+Y"
        left_sign = "+X" if conv.x_sign < 0 else "-X"
        right_sign = "-X" if conv.x_sign < 0 else "+X"
        rect = QRectF(float(self.width()) - 146.0, 10.0, 136.0, 58.0)
        p.fillRect(rect, QColor(15, 23, 42, 185))
        p.setPen(QColor("#cbd5e1"))
        p.setFont(QFont("Sans Serif", 8))
        p.drawText(rect.adjusted(4, 2, -4, -2), Qt.AlignTop | Qt.AlignHCenter, f"↑ 物料上 ({top_sign})")
        p.drawText(rect.adjusted(4, 2, -4, -2), Qt.AlignBottom | Qt.AlignHCenter, f"↓ 物料下 ({bot_sign})")
        p.drawText(rect.adjusted(4, 2, -4, -2), Qt.AlignVCenter | Qt.AlignLeft, f"←左({left_sign})")
        p.drawText(rect.adjusted(4, 2, -4, -2), Qt.AlignVCenter | Qt.AlignRight, f"右({right_sign})→")

    def _draw_hud(self, p: QPainter):
        if self._cursor_xy is None:
            return
        cx, cy = self._cursor_xy
        txt = f"光标 X={cx:.1f} µm  Y={cy:.1f} µm"
        if self._nav_map and self._nav_map.simulated:
            txt = "[模拟] " + txt
        rect = QRectF(float(self.width()) - 280.0, float(self.height()) - 32.0, 268.0, 24.0)
        p.fillRect(rect, QColor(15, 23, 42, 190))
        p.setPen(QColor("#e2e8f0"))
        p.setFont(QFont("Consolas", 9))
        p.drawText(rect.adjusted(6, 0, -6, 0), Qt.AlignVCenter | Qt.AlignRight, txt)


class QuickNavScanDialog(QDialog):
    """Focused dialog to trigger a ZEN native Tile Scan and auto-open in Navigation Map."""

    def __init__(self, parent, app, default_exp: str = "Navigator_Confocal"):
        super().__init__(parent)
        self.app = app
        self.setWindowTitle("扫描新导航图（ZEN 原生 Tile Scan）")
        self.resize(520, 420)
        self.result_report: dict | None = None
        self._busy = False
        self._pending: list = []

        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._drain)
        self._timer.start()

        root = vbox(self, spacing=8, margins=(12, 10, 12, 10))
        root.addWidget(
            label(
                "复用已实机验证的 ZEN 原生 Tile Scan（Load → IsTiles → Clone → Clear(克隆) → AddRectangleTileRegion → RunExperiment）。\n"
                "扫描完成后自动拼接并载入导航地图；原始实验模板不会被修改。",
                role="muted",
                wrap=True,
            )
        )

        form = QFormLayout()
        form.setSpacing(6)
        self.exp_edit = QLineEdit(default_exp or "Navigator_Confocal")
        form.addRow("ZEN 实验模板名称", self.exp_edit)

        live_xy = getattr(app, "_live_xy", None)
        live_z = getattr(app, "_live_z", None)
        cx_init = f"{live_xy[0] * 1e6:.1f}" if live_xy else "29675.0"
        cy_init = f"{live_xy[1] * 1e6:.1f}" if live_xy else "71000.0"
        cz_init = f"{live_z * 1e6:.1f}" if live_z is not None else "1863.0"

        xy_row = QWidget()
        xyl = hbox(xy_row, spacing=6, margins=0)
        self.cx_edit = QLineEdit(cx_init)
        self.cy_edit = QLineEdit(cy_init)
        xyl.addWidget(label("X:", role="muted"))
        xyl.addWidget(self.cx_edit, 1)
        xyl.addWidget(label("Y:", role="muted"))
        xyl.addWidget(self.cy_edit, 1)
        xyl.addWidget(QPushButton("读取当前", clicked=self._read_current))
        form.addRow("扫描中心 (µm)", xy_row)

        self.cz_edit = QLineEdit(cz_init)
        form.addRow("导航焦面 Z (µm)", self.cz_edit)

        size_row = QWidget()
        sl = hbox(size_row, spacing=6, margins=0)
        self.w_edit = QLineEdit(str(DEFAULT_EXAMPLE_SPEC["small_trial_2x2_width_um"]))
        self.h_edit = QLineEdit(str(DEFAULT_EXAMPLE_SPEC["small_trial_2x2_height_um"]))
        sl.addWidget(label("宽:", role="muted"))
        sl.addWidget(self.w_edit, 1)
        sl.addWidget(label("高:", role="muted"))
        sl.addWidget(self.h_edit, 1)
        form.addRow("扫描区域 (µm)", size_row)

        preset_row = QWidget()
        pl = hbox(preset_row, spacing=4, margins=0)
        for text, wv, hv in (
            ("2×2 小区域", "4855.6", "3776.6"),
            ("4×4 中区域", "9711", "7553"),
            ("10×10 mm", "10000", "10000"),
            ("30×30 mm", "30000", "30000"),
        ):
            pl.addWidget(
                QPushButton(
                    text,
                    clicked=lambda _=False, w=wv, h=hv: (self.w_edit.setText(w), self.h_edit.setText(h)),
                )
            )
        pl.addStretch(1)
        form.addRow("区域预设", preset_row)

        out_default = str((Path(app.data_root) / "tile_scans").resolve())
        out_row = QWidget()
        ol = hbox(out_row, spacing=6, margins=0)
        self.out_edit = QLineEdit(out_default)
        ol.addWidget(self.out_edit, 1)
        ol.addWidget(QPushButton("浏览…", clicked=self._browse_out))
        form.addRow("输出目录", out_row)

        self.timeout_spin = QDoubleSpinBox()
        self.timeout_spin.setRange(15.0, 1200.0)
        self.timeout_spin.setValue(180.0)
        self.timeout_spin.setSuffix(" s")
        form.addRow("扫描超时", self.timeout_spin)
        root.addLayout(form)

        self.load_confirm = QCheckBox("已确认：加载 ZEN 实验模板不会碰撞样品（Load 可能应用实验光学状态）")
        self.env_confirm = QCheckBox("已确认：当前物镜/夹具间隙及目标扫描包络安全（ZEN 原生 Tile Scan 内部调度 XY）")
        root.addWidget(self.load_confirm)
        root.addWidget(self.env_confirm)

        self.status_label = label("就绪。", role="muted", wrap=True)
        root.addWidget(self.status_label)

        btn_row = QWidget()
        bl = hbox(btn_row, spacing=8, margins=0)
        bl.addStretch(1)
        self.start_btn = QPushButton("开始扫描并拼接", clicked=self._start)
        self.start_btn.setObjectName("primary")
        self.cancel_btn = QPushButton("取消", clicked=self.reject)
        bl.addWidget(self.cancel_btn)
        bl.addWidget(self.start_btn)
        root.addWidget(btn_row)

    def _browse_out(self):
        d = QFileDialog.getExistingDirectory(self, "选择导航图输出目录", self.out_edit.text())
        if d:
            self.out_edit.setText(d)

    def _read_current(self):
        w = self.app.workflow
        if w is None:
            self.status_label.setText("尚未连接设备。")
            return
        try:
            if w.xy_enabled:
                xy = w.device.read_xy()
                self.cx_edit.setText(f"{xy[0] * 1e6:.2f}")
                self.cy_edit.setText(f"{xy[1] * 1e6:.2f}")
            z = w.device.read_z()
            self.cz_edit.setText(f"{z * 1e6:.2f}")
            self.status_label.setText("已读取当前载台坐标（只读，未发送运动）。")
        except Exception as exc:
            self.status_label.setText(f"读取坐标失败：{exc}")

    def _start(self):
        if self._busy:
            return
        w = self.app.workflow
        if w is None:
            self.status_label.setText("尚未连接设备（可在「设备概览」连接现场或模拟设备）。")
            return
        if not w.xy_enabled:
            self.status_label.setText("当前为无电动 XY 模式，禁止启动 Tile Scan。")
            return
        if self.app.locked():
            self.status_label.setText("设备处于 Recovery Lock 状态，禁止扫描。")
            return
        if not self.load_confirm.isChecked() or not self.env_confirm.isChecked():
            self.status_label.setText("请先勾选上方两项安全确认。")
            return
        try:
            cx = float(self.cx_edit.text().strip())
            cy = float(self.cy_edit.text().strip())
            cz = float(self.cz_edit.text().strip())
            width_um = float(self.w_edit.text().strip())
            height_um = float(self.h_edit.text().strip())
        except ValueError:
            self.status_label.setText("请填写有效的 µm 数值参数。")
            return
        exp_name = self.exp_edit.text().strip()
        out_dir = self.out_edit.text().strip()
        timeout_s = float(self.timeout_spin.value())

        self._busy = True
        self.start_btn.setEnabled(False)
        self.status_label.setText("正在准备克隆实验并执行 ZEN 原生 Tile Scan，请稍候…")

        def run():
            try:
                prep = prepare_tile_experiment(
                    w.device,
                    experiment_name=exp_name,
                    center_x_um=cx,
                    center_y_um=cy,
                    z_um=cz,
                    width_um=width_um,
                    height_um=height_um,
                    load_confirmed=True,
                    recovery_locked=self.app.locked(),
                )
                rep = run_tile_scan_trial(
                    w.device,
                    prep,
                    output_dir=out_dir,
                    timeout_s=timeout_s,
                    stop_event=w._stop,
                    recovery_locked=self.app.locked(),
                    safety_confirmed=True,
                    max_region_um=35000.0,
                )
                self._pending.append(("ok", rep))
            except Exception as exc:
                self._pending.append(("err", str(exc)))

        Thread(target=run, daemon=True).start()

    def _drain(self):
        while self._pending:
            kind, payload = self._pending.pop(0)
            self._busy = False
            self.start_btn.setEnabled(True)
            if kind == "ok":
                if not payload.get("tiles"):
                    issues = "；".join(str(x) for x in (payload.get("issues") or []))
                    self.status_label.setText(
                        f"扫描未获取到有效图块（verdict={payload.get('verdict')}）：{issues or '详见 report.json'}"
                    )
                    if payload.get("requires_recovery_verification") and self.app.workflow is not None:
                        self.app.workflow.state = "设备状态待确认"
                        self.app.refresh_ui()
                else:
                    self.result_report = payload
                    self.accept()
            else:
                self.status_label.setText(f"扫描失败：{payload}")

    def closeEvent(self, event):
        self._timer.stop()
        super().closeEvent(event)


class NavMapPage(QWidget):
    """Keyence-style Navigation Map page under 设备 → 导航地图."""

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._tiles: list[NavTile] = []
        self._tile_meta: dict = {}
        self._nav_map: StitchedNavMap | None = None
        self._points: list[NavGridPoint] = []
        self._target_xy: tuple[float, float] | None = None

        saved_nav = dict(app.preferences.data.get("nav_map") or {})
        self._convention = StageAxisConvention.from_dict(saved_nav)

        root = vbox(self, spacing=6, margins=(8, 6, 8, 6))

        # ---------- Top compact toolbar ----------
        tb = QFrame()
        tb.setStyleSheet(
            f"QFrame {{ background:{theme.INSET}; border:1px solid {theme.LINE}; border-radius:6px; }}"
        )
        tbl = hbox(tb, spacing=6, margins=(8, 5, 8, 5))

        self.open_dir_btn = QPushButton("打开 TileScan 目录…", clicked=self.open_folder_dialog)
        self.scan_btn = QPushButton("扫描新导航图…", clicked=self.open_quick_scan)
        self.scan_btn.setObjectName("primary")
        self.demo_btn = QPushButton("加载模拟演示图", clicked=self.load_demo_map)
        tbl.addWidget(self.open_dir_btn)
        tbl.addWidget(self.scan_btn)
        tbl.addWidget(self.demo_btn)

        sep1 = QFrame()
        sep1.setFrameShape(QFrame.VLine)
        tbl.addWidget(sep1)

        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self.mode_buttons: dict[str, QToolButton] = {}
        for key, text, tip in (
            ("click_move", "点击定位", "单击选取目标点，双击或点击左侧按钮确认移动"),
            ("teach_points", "点位示教", "左键添加示教点，右键删除最近示教点"),
            ("box_grid", "框选网格", "左键拖拽矩形框，自动生成 N×M 测量网格"),
        ):
            btn = QToolButton()
            btn.setText(text)
            btn.setToolTip(tip)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _=False, k=key: self._set_mode(k))
            self.mode_group.addButton(btn)
            self.mode_buttons[key] = btn
            tbl.addWidget(btn)
        self.mode_buttons["click_move"].setChecked(True)

        tbl.addStretch(1)
        self.fit_btn = QPushButton("适配窗口", clicked=lambda: self.canvas.fit_to_window())
        self.grid_toggle = QCheckBox("显示图块框")
        self.grid_toggle.setChecked(bool(saved_nav.get("show_tile_grid", True)))
        self.grid_toggle.toggled.connect(self._on_grid_toggle)
        tbl.addWidget(self.grid_toggle)
        tbl.addWidget(self.fit_btn)
        root.addWidget(tb)

        # ---------- Main splitter ----------
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        left_scroll.setMinimumWidth(260)
        left_scroll.setMaximumWidth(360)

        left_box = QWidget()
        ll = vbox(left_box, spacing=8, margins=(0, 0, 6, 0))

        # 1. Map info card
        info_card = Card("导航地图信息")
        self.source_pill = Pill("未加载")
        info_card.add(self.source_pill)
        self.map_summary = label("点击上方按钮加载历史 TileScan 文件夹或执行新扫描。", role="muted", wrap=True)
        info_card.add(self.map_summary)
        ll.addWidget(info_card)

        # 2. Click-to-move card
        move_card = Card("点击定位与安全移动")
        self.live_pos_label = label("当前位置：X — · Y — · Z —", wrap=True)
        self.target_pos_label = label("点击目标：尚未选点", wrap=True)
        self.delta_label = label("预计位移：—", role="muted", wrap=True)
        move_card.add(self.live_pos_label)
        move_card.add(self.target_pos_label)
        move_card.add(self.delta_label)

        z_form = QFormLayout()
        z_form.setSpacing(4)
        saved_limits = dict(app.preferences.data.get("manual_limits") or {})
        self.safe_z_edit = QLineEdit(str(saved_limits.get("safe", "")))
        self.safe_z_edit.setPlaceholderText("默认保持当前 Z")
        self.low_z_edit = QLineEdit(str(saved_limits.get("low", "0")))
        self.high_z_edit = QLineEdit(str(saved_limits.get("high", "10000")))
        z_form.addRow("转场 Z (µm)", self.safe_z_edit)
        z_form.addRow("Z 下限 (µm)", self.low_z_edit)
        z_form.addRow("Z 上限 (µm)", self.high_z_edit)
        move_card.add_layout(z_form)

        self.move_btn = QPushButton("移动到点击目标 XY", clicked=self.confirm_and_move_to_target)
        self.move_btn.setObjectName("primary")
        self.move_btn.setEnabled(False)
        move_card.add(self.move_btn)
        self.move_feedback = label(
            "安全提示：每次移动前弹窗核对目标与位移；软件停止不等同于硬件急停。",
            role="muted",
            wrap=True,
        )
        move_card.add(self.move_feedback)
        ll.addWidget(move_card)

        # 3. Coordinate axis calibration card
        axis_card = Card("坐标系与朝向校准")
        axis_card.add(
            label(
                "实机规范（ZEN 3.14）：轴组右移 X 增大(测物料左)，下移 Y 增大(测物料上)。",
                role="muted",
                wrap=True,
            )
        )
        self.invert_x_cb = QCheckBox("X 轴反向（右移+X测左，实机默认）")
        self.invert_x_cb.setChecked(self._convention.x_sign < 0)
        self.invert_y_cb = QCheckBox("Y 轴反向（下移+Y测上，实机默认）")
        self.invert_y_cb.setChecked(self._convention.y_sign < 0)
        self.flip_tile_x_cb = QCheckBox("单帧图像水平翻转")
        self.flip_tile_x_cb.setChecked(self._convention.flip_tile_x)
        self.flip_tile_y_cb = QCheckBox("单帧图像垂直翻转")
        self.flip_tile_y_cb.setChecked(self._convention.flip_tile_y)
        for cb in (self.invert_x_cb, self.invert_y_cb, self.flip_tile_x_cb, self.flip_tile_y_cb):
            cb.toggled.connect(self._on_convention_changed)
            axis_card.add(cb)
        self.verify_orient_btn = QPushButton("自动检测重叠图块朝向", clicked=self.run_orientation_check)
        axis_card.add(self.verify_orient_btn)
        self.orient_result_label = label("", role="muted", wrap=True)
        axis_card.add(self.orient_result_label)
        ll.addWidget(axis_card)

        # 4. Point teaching & grid export card
        grid_card = Card("示教点 / 框选网格点表")
        g_row = QWidget()
        gl = hbox(g_row, spacing=6, margins=0)
        self.rows_spin = QSpinBox()
        self.rows_spin.setRange(1, 50)
        self.rows_spin.setValue(int(saved_nav.get("grid_rows", 3)))
        self.cols_spin = QSpinBox()
        self.cols_spin.setRange(1, 50)
        self.cols_spin.setValue(int(saved_nav.get("grid_cols", 3)))
        self.serp_cb = QCheckBox("蛇形")
        self.serp_cb.setChecked(bool(saved_nav.get("grid_serpentine", True)))
        gl.addWidget(label("行:", role="muted"))
        gl.addWidget(self.rows_spin)
        gl.addWidget(label("列:", role="muted"))
        gl.addWidget(self.cols_spin)
        gl.addWidget(self.serp_cb)
        grid_card.add(g_row)

        self.points_table = QTableWidget(0, 4)
        self.points_table.setHorizontalHeaderLabels(["编号", "X (µm)", "Y (µm)", "预扫"])
        self.points_table.verticalHeader().setVisible(False)
        self.points_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.points_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.points_table.setMinimumHeight(130)
        self.points_table.setMaximumHeight(200)
        grid_card.add(self.points_table)

        p_btns = QWidget()
        pbl = hbox(p_btns, spacing=4, margins=0)
        self.export_pts_btn = QPushButton("导出 CSV", clicked=self.export_points)
        self.copy_pts_btn = QPushButton("复制点位", clicked=self.copy_points)
        self.clear_pts_btn = QPushButton("清空", clicked=self.clear_points)
        pbl.addWidget(self.export_pts_btn)
        pbl.addWidget(self.copy_pts_btn)
        pbl.addWidget(self.clear_pts_btn)
        grid_card.add(p_btns)
        ll.addWidget(grid_card)
        ll.addStretch(1)

        left_scroll.setWidget(left_box)
        splitter.addWidget(left_scroll)

        self.canvas = NavMapCanvas(self)
        self.canvas.set_show_tile_grid(self.grid_toggle.isChecked())
        self.canvas.targetPicked.connect(self._on_target_picked)
        self.canvas.pointTaught.connect(self._on_point_taught)
        self.canvas.pointRemoved.connect(self._on_point_removed)
        self.canvas.boxSelected.connect(self._on_box_selected)
        splitter.addWidget(self.canvas)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([290, 900])
        root.addWidget(splitter, 1)

        self._sync_live_position()

    # ---------- mode & preferences ----------

    def _set_mode(self, mode: str):
        self.canvas.set_mode(mode)

    def _save_nav_prefs(self):
        saved = dict(self.app.preferences.data.get("nav_map") or {})
        saved.update(self._convention.to_dict())
        saved["show_tile_grid"] = bool(self.grid_toggle.isChecked())
        saved["grid_rows"] = int(self.rows_spin.value())
        saved["grid_cols"] = int(self.cols_spin.value())
        saved["grid_serpentine"] = bool(self.serp_cb.isChecked())
        self.app.preferences.update(nav_map=saved)

    def _on_grid_toggle(self, checked: bool):
        self.canvas.set_show_tile_grid(checked)
        self._save_nav_prefs()

    def _on_convention_changed(self, *_):
        self._convention = StageAxisConvention(
            x_sign=-1 if self.invert_x_cb.isChecked() else 1,
            y_sign=-1 if self.invert_y_cb.isChecked() else 1,
            flip_tile_x=self.flip_tile_x_cb.isChecked(),
            flip_tile_y=self.flip_tile_y_cb.isChecked(),
        )
        self._save_nav_prefs()
        if self._tiles:
            self._restitch(fit=False)

    # ---------- loading & stitching ----------

    def open_folder_dialog(self):
        start_dir = str((Path(self.app.data_root) / "tile_scans").resolve())
        if not Path(start_dir).exists():
            start_dir = str(self.app.data_root)
        folder = QFileDialog.getExistingDirectory(self, "选择 TileScan 输出目录（含 tiles.csv）", start_dir)
        if folder:
            self.load_tile_folder(folder)

    def load_tile_folder(self, folder: str | Path):
        try:
            tiles, meta = load_tile_scan_folder(folder)
        except Exception as exc:
            QMessageBox.warning(self, "加载导航图失败", str(exc))
            return
        self._tiles = tiles
        self._tile_meta = meta
        self._restitch(fit=True)
        self.move_feedback.setText(f"已加载 {len(tiles)} 个图块：{Path(folder).name}")

    def load_demo_map(self):
        live_xy = getattr(self.app, "_live_xy", None)
        live_z = getattr(self.app, "_live_z", None)
        cx = live_xy[0] * 1e6 if live_xy else 29675.0
        cy = live_xy[1] * 1e6 if live_xy else 71000.0
        cz = live_z * 1e6 if live_z is not None else 1863.0
        self._tiles = build_demo_tiles(cx, cy, cz, rows=3, cols=3, convention=self._convention)
        self._tile_meta = {
            "source_label": "离线模拟 3×3 导航演示图（非实机数据）",
            "source_dir": "",
            "simulated": True,
            "warnings": [],
        }
        self._restitch(fit=True)
        self.move_feedback.setText("已加载离线模拟 3×3 导航图，可体验滚轮缩放、点击定位与框选网格。")

    def open_quick_scan(self):
        saved_nav = dict(self.app.preferences.data.get("nav_map") or {})
        dlg = QuickNavScanDialog(self, self.app, default_exp=saved_nav.get("experiment_name", "Navigator_Confocal"))
        if dlg.exec() == QDialog.Accepted and dlg.result_report:
            exp_name = dlg.exp_edit.text().strip()
            if exp_name:
                saved_nav["experiment_name"] = exp_name
                self.app.preferences.update(nav_map=saved_nav)
            out_dir = dlg.result_report.get("output_dir")
            if out_dir and Path(out_dir).exists():
                self.load_tile_folder(out_dir)

    def _restitch(self, *, fit: bool = True):
        if not self._tiles:
            return
        nav_map = stitch_tiles(
            self._tiles,
            self._convention,
            source_label=self._tile_meta.get("source_label", ""),
            source_dir=self._tile_meta.get("source_dir", ""),
            simulated=bool(self._tile_meta.get("simulated", False)),
            warnings=self._tile_meta.get("warnings", ()),
        )
        self._nav_map = nav_map
        self.canvas.set_nav_map(nav_map, fit=fit)
        self._sync_live_position()
        self._refresh_map_summary()

    def _refresh_map_summary(self):
        m = self._nav_map
        if m is None:
            self.source_pill.set_kind("mute", "未加载")
            self.map_summary.setText("尚未加载导航地图。")
            return
        if m.simulated:
            self.source_pill.set_kind("warn", "模拟数据（非实机）")
        else:
            self.source_pill.set_kind("ok", "实机/目录数据")
        z_txt = "—" if m.mean_z_um is None else f"{m.mean_z_um:.2f} µm"
        self.map_summary.setText(
            f"来源：{m.source_label or '已加载'}\n"
            f"图块数：{len(m.placements)} · 画布：{m.width_px}×{m.height_px} px\n"
            f"覆盖范围：{m.physical_width_um / 1000.0:.2f} × {m.physical_height_um / 1000.0:.2f} mm\n"
            f"单视野：{m.tile_fov_w_um:.1f} × {m.tile_fov_h_um:.1f} µm · 焦面 Z：{z_txt}"
        )

    def run_orientation_check(self):
        if not self._tiles:
            self.orient_result_label.setText("请先加载至少 2 个相邻重叠图块。")
            return
        res = verify_tile_overlap_orientation(self._tiles, self._convention)
        self.orient_result_label.setText(res["message"])

    # ---------- live stage sync & click-to-move ----------

    def _sync_live_position(self):
        xy = getattr(self.app, "_live_xy", None)
        z = getattr(self.app, "_live_z", None)
        if xy is not None:
            x_um, y_um = xy[0] * 1e6, xy[1] * 1e6
            self.canvas.set_live_xy((x_um, y_um))
            z_txt = "—" if z is None else f"{z * 1e6:.2f} µm"
            self.live_pos_label.setText(f"当前位置：X {x_um:.2f} · Y {y_um:.2f} · Z {z_txt}")
        else:
            self.canvas.set_live_xy(None)
            z_txt = "—" if z is None else f"{z * 1e6:.2f} µm"
            self.live_pos_label.setText(f"当前位置：X 不适用 · Y 不适用 · Z {z_txt}")
        self._refresh_target_delta()

    def on_rpc_result(self, tag, value):
        if tag in ("manual_position", "position") and isinstance(value, dict):
            self._sync_live_position()

    def on_device_changed(self, w):
        self._sync_live_position()

    def refresh_enabled(self):
        self._sync_live_position()
        self.move_btn.setEnabled(self._target_xy is not None and not self.app.action_busy())

    def _on_target_picked(self, x_um: float, y_um: float, move_now: bool):
        self._target_xy = (x_um, y_um)
        self.canvas.set_target_xy(self._target_xy)
        self.target_pos_label.setText(f"点击目标：X {x_um:.2f} µm · Y {y_um:.2f} µm")
        self.move_btn.setEnabled(not self.app.action_busy())
        self._refresh_target_delta()
        if move_now:
            self.confirm_and_move_to_target()

    def _refresh_target_delta(self):
        if self._target_xy is None:
            self.delta_label.setText("预计位移：—")
            return
        xy = getattr(self.app, "_live_xy", None)
        if xy is None:
            self.delta_label.setText("预计位移：等待设备读回当前 XY")
            return
        dx = self._target_xy[0] - xy[0] * 1e6
        dy = self._target_xy[1] - xy[1] * 1e6
        dist = hypot(dx, dy)
        self.delta_label.setText(f"预计位移：ΔX {dx:+.2f} µm · ΔY {dy:+.2f} µm（直线 {dist:.1f} µm）")

    def confirm_and_move_to_target(self):
        if self._target_xy is None:
            self.move_feedback.setText("请先在导航地图上点击选择目标位置。")
            return
        w = self.app.workflow
        if w is None:
            self.move_feedback.setText("尚未连接设备，请先在「设备概览」连接现场或模拟设备。")
            return
        if not w.xy_enabled:
            self.move_feedback.setText("当前为无电动 XY 模式，禁止执行 XY 定位移动。")
            return
        if self.app.locked():
            self.move_feedback.setText("设备处于 Recovery Lock 状态，禁止移动；请先完成恢复核验。")
            return
        if not self.app.device_ready():
            self.move_feedback.setText("设备尚未就绪（若现场为 3/0 设备，请先在设备概览确认启用位置稳定兼容模式）。")
            return
        if self.app.action_busy():
            self.move_feedback.setText("当前已有任务正在执行，请等待完成或停止后再移动。")
            return

        try:
            low_um = number(self.low_z_edit.text(), "Z 下限")
            high_um = number(self.high_z_edit.text(), "Z 上限")
            if low_um >= high_um:
                raise ValueError("Z 下限必须小于 Z 上限")
            safe_txt = self.safe_z_edit.text().strip()
            if safe_txt:
                safe_um = number(safe_txt, "转场 Z")
            elif getattr(self.app, "_live_z", None) is not None:
                safe_um = self.app._live_z * 1e6
            elif self._nav_map and self._nav_map.mean_z_um is not None:
                safe_um = self._nav_map.mean_z_um
            else:
                raise ValueError("请先读取当前 Z 或明确填写转场 Z (µm)")
            if not (low_um <= safe_um <= high_um):
                raise ValueError(f"转场 Z ({safe_um:.2f} µm) 超出允许范围 [{low_um:g}, {high_um:g}] µm")
        except ValueError as exc:
            self.move_feedback.setText(str(exc))
            return

        tx_um, ty_um = self._target_xy
        xy = getattr(self.app, "_live_xy", None)
        delta_line = ""
        if xy is not None:
            dx = tx_um - xy[0] * 1e6
            dy = ty_um - xy[1] * 1e6
            delta_line = f"\n预计位移：ΔX = {dx:+.2f} µm，ΔY = {dy:+.2f} µm（直线 {hypot(dx, dy):.1f} µm）"
        compat_line = "\n运行模式：位置稳定兼容模式 (3/0)" if getattr(self.app, "xy_compat_30", False) else ""

        ans = QMessageBox.question(
            self,
            "确认导航地图点击移动",
            f"确认驱动电动 XY 载台移动到以下目标位置？\n\n"
            f"目标坐标：X = {tx_um:.2f} µm，Y = {ty_um:.2f} µm{delta_line}\n"
            f"转场 Z：{safe_um:.2f} µm（允许范围 {low_um:g} ～ {high_um:g} µm）{compat_line}\n\n"
            "请确认物镜、夹具及移动路径无碰撞风险。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            self.move_feedback.setText("已取消移动。")
            return

        target_m = (tx_um * 1e-6, ty_um * 1e-6)
        safe_m = safe_um * 1e-6
        low_m = low_um * 1e-6
        high_m = high_um * 1e-6

        def action():
            records = None
            interlock = None
            issued = False
            try:
                records = RunRecords(
                    w.root,
                    name="导航地图点击移动",
                    experiment="",
                    targets=(target_m,),
                    tolerance_m=1e-6,
                    af_timeout=30,
                    arrival_timeout=15,
                    sign_convention="",
                    simulated=w.simulated,
                    confirmed_start=None,
                )
                write_json(
                    records.path / "nav_move.json",
                    {
                        "target_um": [tx_um, ty_um],
                        "safe_z_um": safe_um,
                        "z_range_um": [low_um, high_um],
                        "convention": self._convention.to_dict(),
                        "operator": self.app.operator_edit.text(),
                    },
                )
                interlock = w.motion_device(
                    safe_z_m=safe_m,
                    z_min_m=low_m,
                    z_max_m=high_m,
                    z_tolerance_m=0.5e-6,
                    xy_tolerance_m=1e-6,
                    arrival_timeout_s=15,
                    settle_s=0.2,
                )
                issued = True
                interlock.move_xy(*target_m)
                records.finish("complete", recovery_required=False)
                w._state("就绪", detail=f"导航定位已到位：X={tx_um:.2f} µm, Y={ty_um:.2f} µm")
            except Exception as exc:
                if records:
                    records.finish("failed", recovery_required=issued, stage=str(exc))
                w._state("设备状态待确认" if issued else "已中止", detail=str(exc))
            finally:
                if records and interlock:
                    write_json(
                        records.path / "command_log.json",
                        {"commands": interlock.command_log_snapshot()},
                    )

        w._launch(action)
        self.move_feedback.setText(f"已下发移动指令至 ({tx_um:.2f}, {ty_um:.2f}) µm，请观察实时视野红框。")

    # ---------- point teaching & box grid ----------

    def _on_point_taught(self, x_um: float, y_um: float):
        idx = len(self._points) + 1
        self._points.append(
            NavGridPoint(
                point_id=f"P{idx:03d}",
                row=0,
                col=idx - 1,
                x_um=round(x_um, 3),
                y_um=round(y_um, 3),
                is_corner=False,
            )
        )
        self._refresh_points()

    def _on_point_removed(self, index: int):
        if 0 <= index < len(self._points):
            self._points.pop(index)
            # Re-number cleanly
            self._points = [
                NavGridPoint(
                    point_id=f"P{i + 1:03d}",
                    row=pt.row,
                    col=pt.col,
                    x_um=pt.x_um,
                    y_um=pt.y_um,
                    is_corner=pt.is_corner,
                )
                for i, pt in enumerate(self._points)
            ]
            self._refresh_points()

    def _on_box_selected(self, x1_um: float, y1_um: float, x2_um: float, y2_um: float):
        rows = int(self.rows_spin.value())
        cols = int(self.cols_spin.value())
        serp = bool(self.serp_cb.isChecked())
        self._save_nav_prefs()
        self._points = generate_nav_grid(
            x1_um, y1_um, x2_um, y2_um, rows, cols, serpentine=serp, convention=self._convention
        )
        self._refresh_points()
        self.move_feedback.setText(f"已框选生成 {rows}×{cols} 共 {len(self._points)} 个测量点（已标记四角预扫点）。")

    def _refresh_points(self):
        self.canvas.set_points(self._points)
        self.points_table.setRowCount(len(self._points))
        for r, pt in enumerate(self._points):
            self.points_table.setItem(r, 0, QTableWidgetItem(pt.point_id))
            self.points_table.setItem(r, 1, QTableWidgetItem(f"{pt.x_um:.2f}"))
            self.points_table.setItem(r, 2, QTableWidgetItem(f"{pt.y_um:.2f}"))
            self.points_table.setItem(r, 3, QTableWidgetItem("角点" if pt.is_corner else ""))

    def clear_points(self):
        self._points.clear()
        self._refresh_points()

    def export_points(self):
        if not self._points:
            self.move_feedback.setText("当前没有可导出的示教点或网格点。")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出导航测量点表 (CSV)", str(Path(self.app.data_root) / "nav_points.csv"), "CSV (*.csv)"
        )
        if path:
            export_points_csv(path, self._points)
            self.move_feedback.setText(f"已导出 {len(self._points)} 个点位到 {Path(path).name}")

    def copy_points(self):
        if not self._points:
            self.move_feedback.setText("当前没有可复制的点位。")
            return
        lines = ["point_id\tx_um\ty_um\tis_corner"] + [
            f"{pt.point_id}\t{pt.x_um:.3f}\t{pt.y_um:.3f}\t{int(pt.is_corner)}" for pt in self._points
        ]
        QApplication.clipboard().setText("\n".join(lines))
        self.move_feedback.setText(f"已复制 {len(self._points)} 个点位到剪贴板。")
