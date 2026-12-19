"""Run-local stack browser. Keep file references, only decode the selected frame."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap, QPainter
from PySide6.QtWidgets import (
    QWidget,
    QComboBox,
    QPushButton,
    QGraphicsView,
    QGraphicsScene,
    QCheckBox,
)
from ..widgets import vbox, hbox, label


class ImageView(QGraphicsView):
    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setRenderHint(QPainter.SmoothPixmapTransform)
        self.setMinimumHeight(140)
        self.setBackgroundBrush(Qt.black)
        self.zoom = 1

    def fit(self):
        self.zoom = 1
        if self.scene().items():
            self.fitInView(self.sceneRect(), Qt.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.zoom == 1:
            self.fit()

    def wheelEvent(self, event):
        if not self.scene().items():
            return
        new = min(16, max(1, self.zoom * 1.25 ** (event.angleDelta().y() / 120)))
        self.scale(new / self.zoom, new / self.zoom)
        self.zoom = new
        if new == 1:
            self.fit()
        event.accept()

    def mouseDoubleClickEvent(self, event):
        self.fit()


class RunImages(QWidget):
    def __init__(self):
        super().__init__()
        lay = vbox(self, margins=0)
        bar = hbox(None, margins=0)
        self.selector = QComboBox()
        self.selector.setMinimumContentsLength(9)
        self.selector.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.selector.activated.connect(self.review)
        bar.addWidget(self.selector, 1)
        self.mode_combo = QComboBox()
        for name, key in [
            ("融合图", "overlay"),
            ("MIP 灰度", "mip"),
            ("高度图", "height"),
            ("AF 单帧", "photo"),
        ]:
            self.mode_combo.addItem(name, key)
        self.mode_combo.currentIndexChanged.connect(self.render_image)
        bar.addWidget(self.mode_combo)
        self.view = ImageView()
        bar.addWidget(QPushButton("适应", clicked=self.view.fit))
        self.wide = QPushButton("宽屏")
        self.wide.setCheckable(True)
        self.wide.toggled.connect(
            lambda on: self.wide.setText("还原" if on else "宽屏")
        )
        bar.addWidget(self.wide)
        lay.addLayout(bar)
        self.thumb = None
        lay.addWidget(self.view, 1)
        self.info = label("", wrap=True)
        bottom = hbox(None, margins=0)
        bottom.addWidget(self.info, 1)
        self.follow = QCheckBox("跟随最新")
        self.follow.toggled.connect(self.sync_latest)
        bottom.addWidget(self.follow)
        lay.addLayout(bottom)
        self.clear()

    def clear(self):
        self.frames = []
        self.selector.clear()
        self.mode_combo.setCurrentIndex(0)
        self.mip_path = None
        self.view.scene().clear()
        self.thumb = None
        self.info.clear()
        self.follow.setChecked(True)
        self.follow.setText("跟随最新")
        self.hide()

    def review(self, index):
        self.follow.setChecked(False)
        self.selector.setCurrentIndex(index)
        self.view.zoom = 1
        self.display_frame()

    def sync_latest(self, enabled):
        if enabled and self.frames:
            self.follow.setText("跟随最新")
            self.selector.setCurrentIndex(len(self.frames) - 1)
            self.display_frame()

    def update_mip(self, data):
        self.frames.append(dict(data))
        self.selector.addItem(
            data.get("view_label")
            or data.get("output_name")
            or f"采集 {len(self.frames)}"
        )
        if self.follow.isChecked():
            self.sync_latest(True)
        else:
            self.follow.setText("跟随最新 · 有更新")

    def display_frame(self):
        data = self.frames[self.selector.currentIndex()]
        paths = ("overlay_path", "mip_path", "height_map_path", "photo_path")
        available = [i for i, key in enumerate(paths) if data.get(key)]
        for i in range(len(paths)):
            self.mode_combo.model().item(i).setEnabled(i in available)
        if available and self.mode_combo.currentIndex() not in available:
            self.mode_combo.setCurrentIndex(available[0])
        else:
            self.render_image()

    def render_image(self, *_):
        idx = self.selector.currentIndex()
        if idx < 0:
            return
        data = self.frames[idx]
        self.mip_path = data.get("mip_path")
        self.selector.setToolTip(self.selector.currentText())
        self.view.setToolTip("滚轮缩放 · 拖动平移 · 双击适应")
        old = self.view.sceneRect()
        self.view.scene().clear()
        self.thumb = None
        try:
            mode = self.mode_combo.currentData()
            note = ""
            if mode == "overlay":
                pix = QPixmap(data.get("overlay_path") or "")
            elif mode == "height":
                import numpy as np
                from zen_stack_data import render_height_view_png

                if not data.get("height_map_path"):
                    raise ValueError("没有高度数据")
                scale = data.get("scale_um") or (None, None)
                png = render_height_view_png(
                    None,
                    np.load(data["height_map_path"], allow_pickle=False),
                    mode="height",
                    roi_side_px=data.get("roi_side_px", 1),
                    scale_x_um=scale[0],
                    scale_y_um=scale[1],
                )
                pix = QPixmap()
                pix.loadFromData(png, "PNG")
            else:
                import tifffile
                from .stack_data import grayscale_pixmap

                arr = tifffile.imread(
                    data["photo_path"] if mode == "photo" else self.mip_path
                )
                pix = grayscale_pixmap(arr, arr.shape[1], arr.shape[0])
                if arr.min() == arr.max():
                    note = f" · 灰度恒定 {arr.flat[0]}，无对比度"
            if pix.isNull():
                raise ValueError("本次没有可用的" + self.mode_combo.currentText())
            self.thumb = self.view.scene().addPixmap(pix)
            rect = self.thumb.boundingRect()
            self.view.setSceneRect(rect)
            if old != rect or self.view.zoom == 1:
                self.view.fit()
            z = data.get("z_um")
            self.info.setText(
                (
                    "AF 后共聚焦单帧"
                    if mode == "photo"
                    else f"{data.get('planes','—')} 层"
                )
                + (f" · Z {z:.3f} µm" if z is not None else "")
                + note
            )
        except Exception as exc:
            self.info.setText("预览不可用 · " + str(exc)[:100])


class ExportBar(QWidget):
    def __init__(self):
        super().__init__()
        from PySide6.QtCore import QTimer

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_export)
        lay = hbox(self, spacing=6, margins=0)
        self.buttons = {}
        for name in ("测量目录", "SOMA", "Surface"):
            button = QPushButton(
                "打开测量目录" if name == "测量目录" else "导出 " + name
            )
            button.clicked.connect(lambda _, n=name: self.open_data(n))
            lay.addWidget(button)
            self.buttons[name] = button
        self.reset()

    def reset(self):
        self.report = None
        self.hide()

    def bind(self, report, record):
        if not report.get("output_directory"):
            return
        self.report = report
        self.record = record
        ok = report["state"] == "complete"
        self.buttons["Surface"].setVisible(
            ok and bool(report.get("height_scans") or report.get("angle_results"))
        )
        self.buttons["SOMA"].setVisible(ok and bool(report.get("images")))
        self.show()

    def open_folder(self, path):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtWidgets import QMessageBox

        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve()))):
            QMessageBox.warning(self, "请手动打开目录", str(path))

    def open_data(self, name):
        if name == "测量目录":
            self.open_folder(Path(self.report["output_directory"]))
            return
        from concurrent.futures import ThreadPoolExecutor
        from zen_run_export import export_run

        self.running_report = self.report
        self.setEnabled(False)
        self.buttons[name].setText("导出中…")
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.future = self.executor.submit(export_run, self.report, self.record, name)
        self.timer.start(150)

    def check_export(self):
        if not self.future.done():
            return
        self.timer.stop()
        self.executor.shutdown(wait=False)
        self.setEnabled(True)
        for name in ("SOMA", "Surface"):
            self.buttons[name].setText("导出 " + name)
        if self.running_report is not self.report:
            return
        try:
            path = self.future.result()
        except Exception as error:
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.warning(self, "未生成导出文件", str(error))
            return
        self.open_folder(path)
