"""Device-independent offline Z-stack metadata verification and algorithm handoff."""

from pathlib import Path
from uuid import uuid4
from threading import Thread

from PySide6.QtCore import Qt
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
    QWidget,
)
from .. import worker
from zen_stack_data import load_stack, export_stack


class StackDataDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Z-stack 数据 · 图像、逐层 Z 与高斯峰值定高")
        self.resize(960, 680)
        self.stack = None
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
        layout.addWidget(self.tabs, 1)
        foot = QLabel(
            "导出保留原始 uint8/uint16 图像，生成图像数组 ZYX、逐层 Z 数组（µm）、TIFF+XML、ROI 高斯峰值 CSV/NPY 和来源指纹。"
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
        self.fit_result = None
        self.table.setRowCount(0)
        self.roi_table.setRowCount(0)
        self.fit_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self.status.setText("选择已改变，请重新选择源文件并读取。")

    def set_busy(self, busy):
        self.busy = busy
        self.open_button.setEnabled(not busy)
        self.fit_button.setEnabled(not busy and self.stack is not None)
        self.export_button.setEnabled(not busy and self.stack is not None)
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
            self.status.setText(
                f"数据校验通过 · {value.pixels.shape[0]} 层 · "
                f"{value.pixels.shape[2]} × {value.pixels.shape[1]} · {value.pixels.dtype}\n"
                f"Z 来源：{value.z_source}；本轮未计算高度图。"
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
            self.tabs.setCurrentIndex(1)
            self.status.setText(
                f"高斯峰值拟合完成 · 区域 {value['roi_side_px']}×{value['roi_side_px']} px "
                f"（有效 ROI {value['valid_roi_count']}/{value['roi_count']}）· "
                f"中心代表 Z = {value['z_um']:.4f} µm（中位 Z = {value['median_z_um']:.4f} µm）"
            )
        else:
            self.status.setText(f"算法输入已保存：{value}\n" + ("包含高斯峰值拟合结果。" if self.fit_result is not None else "未执行高度图计算。"))
        self.set_busy(False)

    def failed(self, tag, error):
        if not tag.startswith(self.tag + ":"):
            return
        if tag.endswith(":read"):
            self.invalidate()
        self.status.setText(f"失败：{error}")
        self.set_busy(False)

