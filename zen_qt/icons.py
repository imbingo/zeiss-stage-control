"""Clean linear SVG icons for the slim primary navigation rail."""

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from . import theme

_PATHS = {
    # Crosshair / precision measurement target
    "sequence": (
        '<circle cx="12" cy="12" r="7"/>'
        '<line x1="12" y1="2" x2="12" y2="6"/>'
        '<line x1="12" y1="18" x2="12" y2="22"/>'
        '<line x1="2" y1="12" x2="6" y2="12"/>'
        '<line x1="18" y1="12" x2="22" y2="12"/>'
        '<circle cx="12" cy="12" r="1.5"/>'
    ),
    # Structured recipe steps / layers
    "recipes": (
        '<rect x="4" y="3.5" width="16" height="17" rx="2"/>'
        '<line x1="8" y1="8.5" x2="16" y2="8.5"/>'
        '<line x1="8" y1="12.5" x2="16" y2="12.5"/>'
        '<line x1="8" y1="16.5" x2="13" y2="16.5"/>'
    ),
    # Device / XY-Z stage axes & optics control
    "device": (
        '<rect x="5" y="5" width="14" height="14" rx="2"/>'
        '<circle cx="12" cy="12" r="3"/>'
        '<line x1="12" y1="2" x2="12" y2="5"/>'
        '<line x1="12" y1="19" x2="12" y2="22"/>'
        '<line x1="2" y1="12" x2="5" y2="12"/>'
        '<line x1="19" y1="12" x2="22" y2="12"/>'
    ),
    # Records / measurement archive & traceability
    "records": (
        '<path d="M4 6.5A2 2 0 0 1 6 4.5h4l2 2h6a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2z"/>'
        '<line x1="8" y1="12.5" x2="16" y2="12.5"/>'
        '<line x1="8" y1="16" x2="13.5" y2="16"/>'
    ),
    # Settings gear
    "settings": (
        '<circle cx="12" cy="12" r="3.2"/>'
        '<path d="M12 2.5v2.3M12 19.2v2.3M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6'
        'M2.5 12h2.3M19.2 12h2.3M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6"/>'
        '<circle cx="12" cy="12" r="7.2" stroke-dasharray="2.6 2.1"/>'
    ),
}


def _render(name, color, size=22):
    body = _PATHS.get(name, _PATHS["sequence"])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
    ).encode("utf-8")
    renderer = QSvgRenderer(QByteArray(svg))
    pixmap = QPixmap(QSize(size, size))
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return pixmap


def nav_icon(name, size=22):
    """Return a two-state QIcon (muted inactive, accent blue active)."""
    icon = QIcon()
    icon.addPixmap(_render(name, "#4b5768", size), QIcon.Normal, QIcon.Off)
    icon.addPixmap(_render(name, theme.ACCENT, size), QIcon.Normal, QIcon.On)
    icon.addPixmap(_render(name, theme.ACCENT, size), QIcon.Active, QIcon.On)
    return icon
