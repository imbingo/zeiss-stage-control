"""Device-independent offline Z-stack metadata verification and algorithm handoff."""

from pathlib import Path
from uuid import uuid4
from threading import Thread

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QLabel,
    QFileDialog,
    QFormLayout,
    QSpinBox,
    QLineEdit,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QComboBox,
    QWidget,
)
from .. import worker
from zen_stack_data import (
    load_stack,
    export_stack,
    save_mip_tiff,
    render_height_view_png,
    save_height_mip_overlay,
)


def grayscale_pixmap(array, max_w=640, max_h=400):
    """Stretch a 2D grayscale array (1%–99.5% percentiles) to a scaled QPixmap."""
    import numpy as np

    data = np.asarray(array)
    if data.ndim != 2 or min(data.shape) < 1:
        raise ValueError("预览仅支持非空二维灰度图像")
    low, high = np.percentile(data, [1, 99.5])
    span = float(high - low)
    if span <= 0:
        span = float(np.max(data) - np.min(data))
        low = float(np.min(data))
    if span <= 0:
        scaled = np.zeros(data.shape, dtype=np.uint8)
    else:
        scaled = np.clip((data.astype(np.float64) - low) / span * 255.0, 0, 255).astype(
            np.uint8
        )
    buf = np.ascontiguousarray(scaled)
    image = QImage(
        buf.data,
        buf.shape[1],
        buf.shape[0],
        buf.strides[0],
        QImage.Format_Grayscale8,
    ).copy()
    return QPixmap.fromImage(image).scaled(
        max(64, int(max_w)),
        max(64, int(max_h)),
        Qt.KeepAspectRatio,
        Qt.SmoothTransformation,
    )


class StackDataDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Z-stack 数据 · 图像、MIP 融合图与逐层 Z")
        self.resize(960, 680)
        self.stack = None
        self.mip_array = None
        self.fit_result = None
        self.source_path = None
        self.busy = False
        self.tag = "stack-data-" + uuid4().hex
        layout = QVBoxLayout(self)
        text = QLabel(
            "离线读取，不连接或控制设备。支持 OME-XML + TIFF、内嵌 OME-TIFF，以及工作站 stack.xml。\n"
            "读取采集元数据的逐层 Z；可按配置的最小区域（pixel）对 ROI 进行亮度高斯峰值拟合定 Z 并换算物理 XY。"
        )
        text.setWordWrap(True)
        layout.addWidget(text)
        form = QFormLayout()
        self.indices = []
        for label in (
            "Image 索引（从 0 起）",
            "通道索引（从 0 起）",
            "时间点索引（从 0 起）",
        ):
            spin = QSpinBox()
            spin.setRange(0, 100000)
            spin.valueChanged.connect(self.invalidate)
            form.addRow(label, spin)
            self.indices.append(spin)
        self.roi_area_spin = QSpinBox()
        self.roi_area_spin.setRange(1, 1000000)
        self.roi_area_spin.setValue(100)
        self.roi_area_spin.setToolTip(
            "填 1 为逐像素高斯拟合；填 100 为每 100 个像素组成的区域（10×10）进行亮度高斯拟合"
        )
        form.addRow("高斯拟合最小区域 · pixel", self.roi_area_spin)
        xy_row = QWidget()
        xy_lay = QHBoxLayout(xy_row)
        xy_lay.setContentsMargins(0, 0, 0, 0)
        self.stage_x_edit = QLineEdit("0")
        self.stage_y_edit = QLineEdit("0")
        self.stage_x_edit.setPlaceholderText("图像中心 X (µm)")
        self.stage_y_edit.setPlaceholderText("图像中心 Y (µm)")
        xy_lay.addWidget(QLabel("X:"))
        xy_lay.addWidget(self.stage_x_edit)
        xy_lay.addWidget(QLabel("Y:"))
        xy_lay.addWidget(self.stage_y_edit)
        form.addRow("拍摄轴组 XY 坐标（图像中心 · µm）", xy_row)
        layout.addLayout(form)
        row = QHBoxLayout()
        self.open_button = QPushButton("选择 XML / OME-TIFF…", clicked=self.choose)
        self.fit_button = QPushButton("高斯峰值拟合定 Z", clicked=self.run_gaussian_fit)
        self.fit_button.setEnabled(False)
        self.export_button = QPushButton("导出算法输入与拟合结果…", clicked=self.choose_export)
        self.export_button.setEnabled(False)
        self.close_button = QPushButton("关闭", clicked=self.reject)
        for button in (
            self.open_button,
            self.fit_button,
            self.export_button,
            self.close_button,
        ):
            row.addWidget(button)
        layout.addLayout(row)
        self.status = QLabel("请选择配套 XML 或 OME-TIFF。未执行高度图计算。")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.tabs = QTabWidget()
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["Z 层号", "Z (µm)", "TIFF 页号（从 0 起）", "图像文件"]
        )
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.tabs.addTab(self.table, "逐层 Z 清单")
        self.roi_table = QTableWidget(0, 7)
        self.roi_table.setHorizontalHeaderLabels(
            [
                "ROI #",
                "中心偏移 dx/dy (px)",
                "ROI X (µm)",
                "ROI Y (µm)",
                "高斯峰值 Z (µm)",
                "峰值亮度",
                "状态",
            ]
        )
        self.roi_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.roi_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents
        )
        self.roi_table.horizontalHeader().setStretchLastSection(True)
        self.tabs.addTab(self.roi_table, "ROI 高斯峰值拟合 (X, Y, Z)")
        mip_tab = QWidget()
        mip_lay = QVBoxLayout(mip_tab)
        mip_head = QHBoxLayout()
        self.view_mode_combo = QComboBox()
        self.view_mode_combo.addItem("MIP 灰度图", "mip")
        self.view_mode_combo.addItem("高度+灰度融合图", "overlay")
        self.view_mode_combo.addItem("高度伪彩图", "height")
        self.view_mode_combo.currentIndexChanged.connect(self._refresh_visual_view)
        self.mip_info = QLabel("读取 Z-stack 后自动生成最大光强投影灰度图（MIP）；拟合后可切换高度图与融合图。")
        self.mip_info.setWordWrap(True)
        self.save_mip_button = QPushButton("另存 MIP 融合图…", clicked=self.choose_save_mip)
        self.save_mip_button.setEnabled(False)
        mip_head.addWidget(QLabel("显示模式："))
        mip_head.addWidget(self.view_mode_combo)
        mip_head.addWidget(self.mip_info, 1)
        mip_head.addWidget(self.save_mip_button)
        mip_lay.addLayout(mip_head)
        self.mip_image = QLabel("尚未加载 Z-stack 图像")
        self.mip_image.setAlignment(Qt.AlignCenter)
        self.mip_image.setMinimumHeight(260)
        mip_lay.addWidget(self.mip_image, 1)
        self.tabs.addTab(mip_tab, "MIP / 高度融合图")
        layout.addWidget(self.tabs, 1)
        foot = QLabel(
            "导出保留原始 uint8/uint16 图像，生成 MIP 灰度图（mip.tif）、高度+灰度融合图（height_mip_overlay.png）、图像数组 ZYX、逐层 Z 数组（µm）、TIFF+XML、ROI 高斯峰值 CSV/NPY 和来源指纹。"
        )
        foot.setWordWrap(True)
        layout.addWidget(foot)
        self.bridge = worker.CallBridge(self)
        bridge = self.bridge
        bridge.done.connect(self.done_result)
        bridge.fail.connect(self.failed)
        self.finished.connect(self.disconnect_bridge)

    def disconnect_bridge(self, *_):
        b = self.bridge
        b.done.disconnect(self.done_result)
        b.fail.disconnect(self.failed)

    def launch(self, tag, fn):
        bridge = self.bridge

        def run():
            try:
                value = fn()
            except Exception as error:
                bridge.fail.emit(tag, error)
            else:
                bridge.done.emit(tag, value)

        Thread(target=run, daemon=True).start()

    def invalidate(self, *_):
        self.stack = None
        self.mip_array = None
        self.fit_result = None
        self.table.setRowCount(0)
        self.roi_table.setRowCount(0)
        self.mip_image.clear()
        self.mip_image.setText("尚未加载 Z-stack 图像")
        self.mip_info.setText("读取 Z-stack 后自动生成最大光强投影灰度图（MIP）；拟合后可切换高度图与融合图。")
        self.save_mip_button.setEnabled(False)
        self.fit_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self.status.setText("选择已改变，请重新选择源文件并读取。")

    def set_busy(self, busy):
        self.busy = busy
        self.open_button.setEnabled(not busy)
        self.fit_button.setEnabled(not busy and self.stack is not None)
        self.export_button.setEnabled(not busy and self.stack is not None)
        self.save_mip_button.setEnabled(not busy and self.mip_array is not None)
        self.view_mode_combo.setEnabled(not busy)
        self.close_button.setEnabled(not busy)
        self.roi_area_spin.setEnabled(not busy)
        self.stage_x_edit.setEnabled(not busy)
        self.stage_y_edit.setEnabled(not busy)
        for spin in self.indices:
            spin.setEnabled(not busy)

    def reject(self):
        if not self.busy:
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
        else:
            super().closeEvent(event)

    def _stage_xy_um(self):
        tx = self.stage_x_edit.text().strip()
        ty = self.stage_y_edit.text().strip()
        if not tx and not ty:
            return (None, None)
        return (float(tx or "0"), float(ty or "0"))

    def choose(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择图像元数据", "", "Z-stack (*.xml *.tif *.tiff)"
        )
        if path:
            self.read_path(path)

    def read_path(self, path):
        if self.busy:
            return
        self.invalidate()
        self.source_path = str(path)
        image, channel, time = [spin.value() for spin in self.indices]
        self.set_busy(True)
        self.status.setText("正在校验图像、逐层 Z 和来源指纹…")
        self.launch(
            self.tag + ":read",
            lambda: load_stack(
                path, image_index=image, channel=channel, timepoint=time
            ),
        )

    def run_gaussian_fit(self):
        if self.busy or self.stack is None:
            return
        try:
            stage_xy = self._stage_xy_um()
        except ValueError:
            self.status.setText("失败：轴组 XY 坐标必须为数字")
            return
        stack = self.stack
        roi_area = self.roi_area_spin.value()
        self.set_busy(True)
        self.status.setText("正在按所选最小区域执行逐 ROI 亮度高斯峰值拟合…")
        self.launch(
            self.tag + ":fit",
            lambda: stack.fit_gaussian(roi_area, stage_xy_um=stage_xy),
        )

    def choose_export(self):
        path = QFileDialog.getExistingDirectory(
            self, "选择父目录；将在其下新建唯一结果目录"
        )
        if path:
            self.export_to(Path(path) / ("stack_" + uuid4().hex[:12]))

    def export_to(self, path, *, fit_gaussian=False):
        if self.busy or self.stack is None:
            return
        stack = self.stack
        roi_area = self.roi_area_spin.value() if (fit_gaussian or self.fit_result is not None) else None
        try:
            stage_xy = self._stage_xy_um() if roi_area is not None else (None, None)
        except ValueError:
            self.status.setText("失败：轴组 XY 坐标必须为数字")
            return
        self.set_busy(True)
        self.status.setText("正在保存算法输入；全部保存成功后才生成结果目录…")
        self.launch(
            self.tag + ":export",
            lambda: export_stack(
                stack, path, roi_area_px=roi_area, stage_xy_um=stage_xy
            ),
        )

    def choose_save_mip(self):
        if self.busy or self.mip_array is None:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "另存 MIP 最大光强投影融合图", "mip.tif", "TIFF (*.tif *.tiff)"
        )
        if path:
            self.save_mip_to(path)

    def save_mip_to(self, path):
        if self.busy or self.mip_array is None or self.stack is None:
            return
        mip = self.mip_array
        sx, sy = self.stack.scale_x_um, self.stack.scale_y_um
        self.set_busy(True)
        self.status.setText("正在保存原始位深 MIP 融合图…")
        self.launch(
            self.tag + ":mip",
            lambda: (
                str(path),
                save_mip_tiff(path, mip, scale_x_um=sx, scale_y_um=sy),
            ),
        )

    def _render_mip(self, stack):
        self.mip_array = stack.mip()
        self._refresh_visual_view()

    def _refresh_visual_view(self, *_):
        if self.mip_array is None or self.stack is None:
            return
        import numpy as np

        mode = self.view_mode_combo.currentData() or "mip"
        mip = self.mip_array
        stack = self.stack
        if mode == "mip":
            pix = grayscale_pixmap(
                mip,
                max(480, self.mip_image.width()),
                max(300, self.mip_image.height()),
            )
            self.mip_image.setPixmap(pix)
            self.mip_info.setText(
                f"MIP 灰度图 · {mip.shape[1]} × {mip.shape[0]} px · "
                f"{mip.dtype} · 灰度范围 {float(np.min(mip)):.0f}–{float(np.max(mip)):.0f} · "
                f"像素尺寸 {stack.scale_x_um:.4g} × {stack.scale_y_um:.4g} µm/px"
            )
            return
        if self.fit_result is None:
            self.mip_image.clear()
            self.mip_image.setText("请先点击「高斯峰值拟合定 Z」，再查看高度图或高度+灰度融合图。")
            self.mip_info.setText("尚未执行高斯峰值拟合，暂无高度图数据。")
            return
        png_bytes = render_height_view_png(
            mip,
            self.fit_result["height_map_um"],
            mode=mode,
            roi_side_px=self.fit_result.get("roi_side_px", 1),
            scale_x_um=stack.scale_x_um,
            scale_y_um=stack.scale_y_um,
        )
        pix = QPixmap()
        pix.loadFromData(png_bytes, "PNG")
        self.mip_image.setPixmap(
            pix.scaled(
                max(480, self.mip_image.width()),
                max(300, self.mip_image.height()),
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
        )
        title = "高度+灰度融合图" if mode == "overlay" else "高度伪彩图"
        self.mip_info.setText(
            f"{title} · 区域 {self.fit_result['roi_side_px']}×{self.fit_result['roi_side_px']} px · "
            f"有效 ROI {self.fit_result['valid_roi_count']}/{self.fit_result['roi_count']} · "
            f"Z 范围 {self.fit_result['min_z_um']:.3f}–{self.fit_result['max_z_um']:.3f} µm"
        )

    def done_result(self, tag, value):
        if not tag.startswith(self.tag + ":"):
            return
        if tag.endswith(":read"):
            self.stack = value
            self.fit_result = None
            self.roi_table.setRowCount(0)
            self.table.setRowCount(len(value.planes))
            for row, p in enumerate(value.planes):
                for col, text in enumerate(
                    (p["index"], f"{p['z_um']:.9g}", p["page"], Path(p["file"]).name)
                ):
                    item = QTableWidgetItem(str(text))
                    item.setToolTip(str(p["file"]))
                    self.table.setItem(row, col, item)
            self._render_mip(value)
            self.status.setText(
                f"数据校验通过 · {value.pixels.shape[0]} 层 · "
                f"{value.pixels.shape[2]} × {value.pixels.shape[1]} · {value.pixels.dtype}\n"
                f"Z 来源：{value.z_source}；已生成 MIP 最大光强投影灰度图，本轮未计算高度图。"
            )
        elif tag.endswith(":fit"):
            self.fit_result = value
            rois = value["rois"]
            shown = rois[:2000]
            self.roi_table.setRowCount(len(shown))
            for row, r in enumerate(shown):
                cells = (
                    str(r["roi_index"] + 1),
                    f"{r['dx_px']:+.1f}, {r['dy_px']:+.1f}",
                    "" if r["x_um"] is None else f"{r['x_um']:.3f}",
                    "" if r["y_um"] is None else f"{r['y_um']:.3f}",
                    "" if r["z_um"] is None else f"{r['z_um']:.4f}",
                    f"{r['peak_intensity']:.1f}",
                    "有效" if r["valid"] else "无效",
                )
                for col, text in enumerate(cells):
                    self.roi_table.setItem(row, col, QTableWidgetItem(text))
            self._refresh_visual_view()
            self.tabs.setCurrentIndex(1)
            self.status.setText(
                f"高斯峰值拟合完成 · 区域 {value['roi_side_px']}×{value['roi_side_px']} px "
                f"（有效 ROI {value['valid_roi_count']}/{value['roi_count']}）· "
                f"中心代表 Z = {value['z_um']:.4f} µm（中位 Z = {value['median_z_um']:.4f} µm）"
            )
        elif tag.endswith(":mip"):
            saved_path, _ = value
            self.status.setText(f"MIP 最大光强投影融合图已保存：{saved_path}")
        else:
            self.status.setText(f"算法输入已保存：{value}\n" + ("包含 MIP 灰度图、高度+灰度融合图与高斯峰值拟合结果。" if self.fit_result is not None else "包含 MIP 灰度图；未执行高度图计算。"))
        self.set_busy(False)

    def failed(self, tag, error):
        if not tag.startswith(self.tag + ":"):
            return
        if tag.endswith(":read"):
            self.invalidate()
        self.status.setText(f"失败：{error}")
        self.set_busy(False)

