"""Read-only projection of one program report. Display preferences live in the draft."""

import math
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QDialog,
    QDialogButtonBox,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QComboBox,
    QSpinBox,
    QLineEdit,
    QCheckBox,
    QLabel,
    QMessageBox,
)
from zen_steps import flatten

FIELDS = {
    "measure_angle": [
        ("rx_urad", "Rx", "µrad"),
        ("ry_urad", "Ry", "µrad"),
        ("rms_m", "RMS", "µm"),
    ],
    "measure_heights": [
        (k + "_um", k, "µm") for k in ("Z1", "Z2", "Z3", "dZ21", "dZ32")
    ],
    "capture_upper": [("z_um", "上 Mark Z", "µm")],
    "capture_lower": [("z_um", "下 Mark Z", "µm")],
    "zstack": [("planes", "堆栈层数", "层")],
}


def fields(body):
    prefs = body.get("result_display", {})
    for i, (_, node) in enumerate(flatten(body.get("program_steps", [])), 1):
        sid = node["step_id"]
        for key, name, unit in FIELDS.get(node["kind"], []):
            if key in ("Z3_um", "dZ32_um") and node["params"]["surface_count"] == 2:
                continue
            uid = sid + ":" + key
            cfg = prefs.get(uid, {}) if isinstance(prefs, dict) else {}
            if not isinstance(cfg, dict):
                cfg = {}
            digits = cfg.get("digits", 0 if key == "planes" else 3)
            yield uid, sid, key, unit, f"{i:02} · {node['label']}", str(
                cfg.get("name") or name
            )[:30], (
                digits if type(digits) == int and 0 <= digits <= 6 else 3
            ), cfg.get(
                "visible", True
            )


def configure(page):
    if not page._body or page._read_only():
        QMessageBox.information(
            page, "结果显示", "请先选择草稿，正式版本请先复制为草稿。"
        )
        return
    d = QDialog(page)
    d.setWindowTitle("运行中心 · 结果显示配置")
    d.resize(730, 480)
    layout = QVBoxLayout(d)
    layout.addWidget(
        QLabel("仅改变显示。隐藏字段仍参与计算、归档和判定。确定后请保存草稿。")
    )
    table = QTableWidget(0, 5)
    layout.addWidget(table)
    table.setHorizontalHeaderLabels(["显示", "步骤来源", "字段", "显示名称", "小数位"])
    table.setEditTriggers(QTableWidget.NoEditTriggers)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
    edits = {}
    for uid, sid, key, unit, title, name, digits, visible in fields(page._body):
        row = table.rowCount()
        table.insertRow(row)
        box = QCheckBox()
        box.setChecked(bool(visible))
        edit = QLineEdit(name)
        edit.setMaxLength(30)
        spin = QSpinBox()
        spin.setRange(0, 6)
        spin.setValue(digits)
        table.setCellWidget(row, 0, box)
        table.setItem(row, 1, QTableWidgetItem(title))
        table.setItem(
            row, 2, QTableWidgetItem(key.replace("rms_m", "RMS") + " · " + unit)
        )
        table.setCellWidget(row, 3, edit)
        table.setCellWidget(row, 4, spin)
        edits[uid] = (box, edit, spin)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.accepted.connect(d.accept)
    buttons.rejected.connect(d.reject)
    layout.addWidget(buttons)
    if d.exec() and edits:
        page._body["result_display"] = {
            uid: dict(visible=b.isChecked(), name=e.text().strip(), digits=s.value())
            for uid, (b, e, s) in edits.items()
        }
        page.mark_dirty()


class ResultsPanel(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 5, 0, 0)
        self.scope = QComboBox()
        layout.addWidget(self.scope)
        self.stat = QComboBox()
        self.stat.addItems(
            [
                "高度 · 当前点",
                "高度 · 完整点平均",
                "高度 · 完整点最小",
                "高度 · 完整点最大",
                "高度 · 完整点极差",
            ]
        )
        self.stat.currentIndexChanged.connect(self.render)
        layout.addWidget(self.stat)
        self.table = QTableWidget(0, 3)
        layout.addWidget(self.table)
        self.table.setHorizontalHeaderLabels(["项目", "结果", "单位"])
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.note = QLabel()
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.scope.currentIndexChanged.connect(self.render)
        self.update_report({}, {})

    def update_report(self, body, report):
        self.spec = list(fields(body or {}))
        self.report = report
        self.stat.setVisible(any(f[2] == "Z1_um" for f in self.spec))
        if not report:
            self.stat.blockSignals(True)
            self.stat.setCurrentIndex(0)
            self.stat.blockSignals(False)
        selected = self.scope.currentData()
        self.scope.blockSignals(True)
        self.scope.clear()
        self.scope.addItem("跟随各步骤最新实例", None)
        self.instances = {}
        for step in report.get("steps", []):
            sid, path = step["step_id"], step["path"]
            if step.get("kind") not in FIELDS:
                continue
            self.instances.setdefault(sid, []).append(step)
            rows = report.get("height_scans", {}).get(path, {}).get("rows", [])
            if rows:
                for row in rows:
                    self.scope.addItem(
                        f"{step['title']} · P{row['point_no']} · {path}",
                        (sid, path, row["point_no"]),
                    )
            elif "/" in path:
                self.scope.addItem(step["title"] + " · " + path, (sid, path, None))
        index = next(
            (
                i
                for i in range(self.scope.count())
                if self.scope.itemData(i) == selected
            ),
            0,
        )
        self.scope.setCurrentIndex(index)
        self.scope.blockSignals(False)
        self.render()

    def render(self, *_):
        r = self.report
        choice = self.scope.currentData()
        self.table.setRowCount(0)

        def add(*values):
            row = self.table.rowCount()
            self.table.insertRow(row)
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                self.table.setItem(row, col, item)
            return row

        last = None
        for _, sid, key, unit, title, name, digits, visible in self.spec:
            if not visible:
                continue
            instances = self.instances.get(sid, [])
            selected = choice if choice and choice[0] == sid else None
            step = next(
                (
                    s
                    for s in reversed(instances)
                    if not selected or s["path"] == selected[1]
                ),
                {},
            )
            path = step.get("path")
            kind = step.get("kind")
            rec = r.get("angle_results", {}).get(path, {})
            suffix = ""
            if kind == "measure_heights":
                rows = r.get("height_scans", {}).get(path, {}).get("rows", [])
                rec = next(
                    (
                        a
                        for a in reversed(rows)
                        if not selected or a["point_no"] == selected[2]
                    ),
                    {},
                )
                if rec:
                    suffix = f" · P{rec['point_no']} · " + {
                        "complete": "已采",
                        "running": "采集中",
                    }.get(rec["status"], "异常")
            elif kind in ("capture_upper", "capture_lower"):
                rec = next(
                    (
                        a
                        for a in r.get("images", [])
                        if a["context"] + a["step_id"] == path
                    ),
                    {},
                )
            elif kind == "zstack":
                items = [a for a in r.get("stacks", []) if a["step_id"] == sid]
                idx = instances.index(step)
                rec = items[idx] if idx < len(items) else {}
            if kind == "measure_heights" and self.stat.currentIndex():
                values = [
                    a[key]
                    for a in rows
                    if a["status"] == "complete" and a.get(key) is not None
                ]
                rec = (
                    {
                        key: [
                            sum(values) / len(values),
                            min(values),
                            max(values),
                            max(values) - min(values),
                        ][self.stat.currentIndex() - 1]
                    }
                    if values
                    else {}
                )
                suffix = f" · 完整点 {len(values)}/{len(rows)}"
            if last != sid:
                status = {
                    "complete": "完成",
                    "running": "进行中",
                    "failed": "失败",
                    "stopped": "停止",
                }.get(step.get("state"), "未执行" if not step else step.get("state", ""))
                row = add(title + suffix + " · " + status, "", "")
                self.table.setSpan(row, 0, 1, 3)
                from PySide6.QtGui import QColor

                self.table.item(row, 0).setBackground(QColor("#eaf1fa"))
                for face in rec.get("faces", []):
                    if "valid_roi_count" in face:
                        add(
                            "Z%d 有效 ROI" % face["surface"],
                            str(face["valid_roi_count"])
                            + "/"
                            + str(face.get("roi_count", "—")),
                            "个",
                        )
                last = sid
            v = rec.get(key)
            value = (
                f"{v*(1e6 if key=='rms_m' else 1):.{digits}f}"
                if isinstance(v, (float, int)) and math.isfinite(v)
                else "—"
            )
            add(name, value, unit)
        pairs = {}
        for im in r.get("images", []):
            pairs.setdefault((im["context"], im["pair_id"]), set()).add(im["layer"])
        if pairs:
            add(
                "完整图像对", sum({"upper", "lower"} <= v for v in pairs.values()), "对"
            )
        self.note.setText(
            ("模拟数据 · " if r.get("simulated") else "")
            + ("所选步骤回看，其余显示最新值。" if choice else "— 表示暂无数据。")
            + " 判定以任务状态为准。"
        )
