"""Shared runtime/archive view for real height scans, never derives missing values."""

from pathlib import Path
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QWidget,
    QComboBox,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QLabel,
    QPushButton,
    QFileDialog,
)
from ..widgets import vbox, hbox
from zen_heights import csv_fields
import shutil


class FailedStackButton(QPushButton):
    def __init__(self):
        super().__init__("打开拟合失败的原始堆栈", clicked=self.open_folder)
        self.update_report({})

    def update_report(self, report):
        failures = report.get("stack_fit_failures", [])
        failure = failures[-1] if failures else {}
        self.folders = [Path(folder) for folder in failure.get("directories", [])]
        self.setText("打开拟合失败的原始堆栈")
        self.setToolTip(failure.get("error", ""))
        self.setVisible(bool(self.folders))

    def open_folder(self):
        folder = next((path for path in self.folders if (path / "stack.xml").is_file()), None)
        if folder is None or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve()))):
            self.setText("原始堆栈目录无法打开")


class HeightView(QWidget):
    def __init__(self):
        super().__init__()
        layout = vbox(self, margins=0)
        self.selector = QComboBox()
        self.selector.currentIndexChanged.connect(self.render)
        layout.addWidget(self.selector)
        self.summary = QLabel("尚无本轮多面高度数据")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.table = QTableWidget()
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        layout.addWidget(self.table, 1)
        self.note = QLabel(
            "单位 µm；差值为层间高度差，未扣物料厚度。空白表示未测，不是零。"
        )
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.export_button = QPushButton("另存本步骤 CSV…", clicked=self.export)
        layout.addWidget(self.export_button)
        self.clear()

    def clear(self):
        self.scans = {}
        self.selector.clear()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)
        self.summary.setText("尚无本轮多面高度数据")
        self.export_button.setEnabled(False)

    def update_report(self, report):
        old = self.selector.currentData()
        self.scans = report.get("height_scans", {})
        if not self.scans:
            self.clear()
            return
        self.selector.blockSignals(True)
        self.selector.clear()
        for path, scan in self.scans.items():
            self.selector.addItem(path, path)
        self.selector.setCurrentIndex(max(0, self.selector.findData(old)))
        self.selector.blockSignals(False)
        self.render()

    def render(self, *_):
        scan = self.scans.get(self.selector.currentData())
        if not scan:
            return
        fields = csv_fields(scan["surface_count"])
        labels = {
            "point_no": "点号",
            "X_um": "X · µm",
            "Y_um": "Y · µm",
            "dZ21_um": "Z2−Z1 · µm",
            "dZ32_um": "Z3−Z2 · µm",
            "status": "状态",
            "spec_verdict": "高差判定",
        }
        roi_fields = {}
        if scan.get("scan_mode") == "zstack":
            for surface in range(1, scan["surface_count"] + 1):
                key = f"Z{surface}_roi"
                roi_fields[key] = surface
                fields.append(key)
                labels[key] = f"Z{surface} · 有效 ROI"
        names = {
            "running": "采集中",
            "partial": "部分完成",
            "stopped": "已停止",
            "complete": "已完成",
            "invalid_order": "面顺序异常",
            "out_of_spec": "高差超规格",
        }
        verdict_names = {
            "pass": "符合规格",
            "out_of_spec": "超规格",
            "not_configured": "未设置规格",
        }
        rows = sorted(scan["rows"], key=lambda r: r["point_no"])
        self.table.setColumnCount(len(fields))
        self.table.setHorizontalHeaderLabels(
            [labels.get(k, k.replace("_um", " · µm")) for k in fields]
        )
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            faces = {face["surface"]: face for face in row.get("faces", [])}
            for j, key in enumerate(fields):
                value = row.get(key)
                text = (
                    ""
                    if value is None
                    else (
                        names.get(value, value)
                        if key == "status"
                        else verdict_names.get(value, value)
                        if key == "spec_verdict"
                        else f"{value:.3f}" if key != "point_no" else str(value)
                    )
                )
                if key in roi_fields:
                    face = faces.get(roi_fields[key], {})
                    valid, total = face.get("valid_roi_count"), face.get("roi_count")
                    if valid is not None and total is not None:
                        text = f"{valid}/{total}"
                        reasons = face.get("roi_rejection_counts", {})
                        if reasons:
                            text += "（" + "，".join(f"{code} {reasons[code]}" for code in sorted(reasons)) + "）"
                cell = QTableWidgetItem(str(text))
                cell.setToolTip(
                    f"执行序号 {row['execution_index']} · 阶段 {row['phase']}"
                )
                self.table.setItem(i, j, cell)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        state = {
            "running": "采集中",
            "returning": "数据已采齐，正在返回安全 Z",
            "complete": "采集及安全 Z 返回完成",
            "failed": "任务失败",
            "stopped": "任务已停止",
        }.get(scan["state"], scan["state"])
        if (
            scan.get("data_complete")
            and not scan.get("return_complete")
            and scan["state"] == "failed"
        ):
            state = "数据已采齐，结束定位未完成"
        done = sum(r["status"] in ("complete", "out_of_spec") for r in rows)
        verdict = {
            "pass": "高差符合规格",
            "out_of_spec": f"高差超规格（{len(scan.get('spec_violations', []))} 项）",
            "pending": "高差未完成判定",
        }.get(scan.get("spec_verdict"), "未设置高差规格")
        self.summary.setText(
            ("离线演示 · 非现场数据\n" if scan["simulated"] else "")
            + f"{state} · 完成 {done} 点 · {scan['surface_count']} 面"
            + f" · {verdict}"
            + (" · XY 未自动核验" if not scan["xy_verified"] else "")
            + ("\n" + scan["error"] if scan.get("error") else "")
        )
        self.export_button.setEnabled(
            scan["state"] in ("complete", "failed", "stopped")
            and Path(scan["record_directory"], "heights.csv").is_file()
        )
        self.export_button.setToolTip(
            "扫描结束后另存 CSV；采集中不与归档写入并发读取"
            if scan["state"] in ("running", "returning")
            else "另存本步骤数据，保留归档原件"
        )

    def export(self):
        scan = self.scans.get(self.selector.currentData())
        if not scan:
            return
        file, _ = QFileDialog.getSaveFileName(
            self, "另存多面高度 CSV · µm", "heights.csv", "CSV (*.csv)"
        )
        if file:
            try:
                source = Path(scan["record_directory"]) / "heights.csv"
                if source.resolve() != Path(file).resolve():
                    shutil.copyfile(source, file)
            except OSError as e:
                self.note.setText("CSV 保存失败：" + str(e))
