"""Frameless title strip using the operating system's move/resize handling."""

from PySide6.QtCore import Qt, QEvent, QObject
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QFrame, QWidget
from .widgets import hbox
from . import theme


class StatusText(QLabel):
    def set_kind(self, kind):
        color = {
            "ok": theme.OK,
            "bad": theme.BAD,
            "warn": theme.WARN,
            "demo": theme.WARN,
        }.get(kind, theme.MUTED)
        if kind in ("demo", "bad", "offline"):
            # States an operator must not miss get a filled pill, not grey text.
            bg, ink, line = theme.PILL_STYLES[
                {"demo": "warn", "bad": "bad", "offline": "mute"}[kind]
            ]
            self.setStyleSheet(
                f"color:{ink}; background:{bg}; border:1px solid {line}; border-radius:9px;"
                " font-size:12px; font-weight:700; padding:2px 8px;"
            )
            return
        self.setStyleSheet(
            f"color:{color}; font-size:11px; padding:0; background:transparent; border:none;"
        )


class WindowChrome(QObject):
    def __init__(self, window, bar):
        super().__init__(window)
        self.window, self.bar = window, bar
        self.margin = 6
        QApplication.instance().installEventFilter(self)

    def edges(self, point):
        w = self.window
        if w.isMaximized() or w.isFullScreen():
            return Qt.Edges()
        edges = Qt.Edges()
        if point.x() < self.margin:
            edges |= Qt.LeftEdge
        if point.x() >= w.width() - self.margin:
            edges |= Qt.RightEdge
        if point.y() < self.margin:
            edges |= Qt.TopEdge
        if point.y() >= w.height() - self.margin:
            edges |= Qt.BottomEdge
        return edges

    def eventFilter(self, target, event):
        if event.type() not in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            return False
        if not isinstance(target, QWidget) or target.window() is not self.window:
            return False
        if event.button() != Qt.LeftButton:
            return False
        position = self.window.mapFromGlobal(event.globalPosition().toPoint())
        edges = self.edges(position)
        handle = self.window.windowHandle()
        if edges and handle and event.type() == QEvent.MouseButtonPress:
            return handle.startSystemResize(edges)
        if (
            target is self.bar
            or isinstance(target, QLabel)
            and self.bar.isAncestorOf(target)
        ):
            if event.type() == QEvent.MouseButtonDblClick:
                (
                    self.window.showNormal()
                    if self.window.isMaximized()
                    else self.window.showMaximized()
                )
                return True
            if handle:
                return handle.startSystemMove()
        return False


def build_titlebar(window):
    window.setWindowFlag(Qt.FramelessWindowHint, True)
    bar = QFrame()
    bar.setObjectName("topbar")
    bar.setFixedHeight(40)
    layout = hbox(bar, spacing=8, margins=(12, 0, 4, 0))
    title = QLabel("LSM测量工作站")
    title.setObjectName("brand")
    layout.addWidget(title)
    version = QLabel("2.19.0")
    version.setObjectName("muted")
    layout.addWidget(version)
    window.conn_chip = StatusText("未连接")
    window.mode_chip = StatusText("")
    window.xy_chip = StatusText(
        "无 XY · 单点"
        if window.xy_mode == "no_xy"
        else ("有电动 XY · 3/0 兼容" if getattr(window, "xy_compat_30", False) else "有电动 XY")
    )
    window.recovery_chip = StatusText("无待恢复项")
    for item in (
        window.conn_chip,
        window.mode_chip,
        window.xy_chip,
        window.recovery_chip,
    ):
        item.set_kind(None)
        layout.addWidget(item)
    window.exit_demo_button = QPushButton("退出离线演示")
    window.exit_demo_button.clicked.connect(window.exit_demo)
    window.exit_demo_button.setToolTip(
        "结束模拟连接，返回设备页；不会自动连接或操作现场设备"
    )
    window.exit_demo_button.hide()
    layout.addWidget(window.exit_demo_button)
    layout.addStretch(1)
    window.read_labels = {}
    for key in ("X", "Y", "Z", "物镜"):
        layout.addWidget(QLabel(key))
        value = QLabel("—")
        value.setMinimumWidth(28)
        value.setStyleSheet("font-family:Consolas; font-weight:600;")
        value.setToolTip("设备读回位置 · XYZ 单位 µm；物镜为转盘位置，仅只读")
        window.read_labels[key] = value
        layout.addWidget(value)
    units = QLabel("µm")
    units.setObjectName("muted")
    layout.addWidget(units)
    window.stop_button = QPushButton("■ 停止后续步骤")
    window.stop_button.setObjectName("danger")
    window.stop_button.setToolTip(
        "软件停止（Esc）：不再下发后续步骤，当前设备动作会执行完。不是硬件急停。"
    )
    window.stop_button.clicked.connect(window.stop)
    layout.addWidget(window.stop_button)
    for text, tip, fn in [
        ("−", "最小化", window.showMinimized),
        (
            "□",
            "最大化 / 还原",
            lambda: (
                window.showNormal() if window.isMaximized() else window.showMaximized()
            ),
        ),
        ("×", "关闭", window.close),
    ]:
        button = QPushButton(text)
        button.setToolTip(tip)
        button.setFixedSize(28, 28)
        button.setStyleSheet(
            "border:none; border-radius:4px; font-size:16px; padding:0;"
        )
        button.clicked.connect(fn)
        layout.addWidget(button)
    window.chrome = WindowChrome(window, bar)
    return bar
