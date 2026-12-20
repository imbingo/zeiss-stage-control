"""Read-only XY sketch of the point table, including prescan ordering."""

import math
from PySide6.QtCore import Qt, QPointF
from PySide6.QtGui import QPainter, QColor, QPen
from PySide6.QtWidgets import QWidget
from zen_scan_path import prediction_order


class PathPreview(QWidget):
    def __init__(self, table):
        super().__init__()
        self.table = table
        self.setMinimumSize(146, 150)
        self.setToolTip("XY 路径示意 · 橙色预扫 · 青色选中 · 仅编辑，不移动设备")
        table.itemChanged.connect(lambda *_: self.update())
        table.currentCellChanged.connect(lambda *_: self.update())
        table.model().rowsRemoved.connect(lambda *_: self.update())
        table.model().rowsInserted.connect(lambda *_: self.update())

    def paintEvent(self, event):
        t = self.table
        pts = {}
        pre = []
        for i in range(t.rowCount()):
            try:
                x, y = (float(t.item(i, j).text()) for j in range(2))
            except (ValueError, AttributeError):
                continue
            if not all(math.isfinite(a) for a in (x, y)):
                continue
            pts[i] = (x, y)
            if (
                t.columnCount() > 3
                and t.item(i, 3)
                and t.item(i, 3).checkState() == Qt.Checked
            ):
                pre.append(i)
        g = QPainter(self)
        g.setRenderHint(QPainter.Antialiasing)
        g.fillRect(self.rect(), QColor("#122a40"))
        g.setPen(Qt.white)
        g.drawText(8, 17, "Y ↑    X →    µm")
        g.drawText(
            8, self.height() - 7, f"{len(pts)}/{t.rowCount()} 点 · 预扫 {len(pre)}"
        )
        if not pts:
            return
        xs, ys = zip(*pts.values())
        scale = min(
            (self.width() - 36) / max(max(xs) - min(xs), 1e-6),
            (self.height() - 70) / max(max(ys) - min(ys), 1e-6),
        )
        center = lambda values: (max(values) + min(values)) / 2
        cx, cy = center(xs), center(ys)
        pos = {
            i: QPointF(
                self.width() / 2 + (x - cx) * scale,
                self.height() / 2 - (y - cy) * scale,
            )
            for i, (x, y) in pts.items()
        }
        prev = None
        g.setPen(QPen(QColor("#729cb9"), 1))
        for i in prediction_order(t.rowCount(), pre)[1]:
            if prev in pts and i in pts:
                g.drawLine(pos[prev], pos[i])
            prev = i
        for i, point in pos.items():
            g.setPen(Qt.NoPen)
            g.setBrush(QColor("#ffbd58" if i in pre else "#89caff"))
            g.drawEllipse(point, 4, 4)
        if t.currentRow() in pos:
            g.setBrush(Qt.NoBrush)
            g.setPen(QPen(QColor("#39f3c9"), 2))
            g.drawEllipse(pos[t.currentRow()], 8, 8)
