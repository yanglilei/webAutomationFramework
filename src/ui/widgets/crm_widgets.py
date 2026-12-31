"""Presentation controls for the device-bound CRM desk."""
from html import escape

from PyQt5.QtCore import QEvent, Qt
from PyQt5.QtGui import QIcon, QPainter, QPixmap
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                             QTableWidget, QVBoxLayout)

from src.ui.ui_dashboard import CapacityBar
from src.ui.widgets.desktop_style import desktop_theme

STYLE = """
QTabWidget#crmTabs::pane { border:0; border-top:1px solid #dbe4f0; top:-1px; }
QTabBar#crmBar::tab { background:transparent; color:#596e8b; font-size:14px;
    border-bottom:2px solid transparent; margin-right:18px; padding:6px 1px 10px; }
QTabBar#crmBar::tab:selected { color:#235fe2; border-color:#235fe2; font-weight:600; }
QTabBar#crmBar::tab:hover {color:#235fe2;}
QFrame#crmCard { background:white; border:1px solid #dce5f2; border-radius:12px; }
QFrame#crmTaskDetail { background:#f5f9ff; border:1px solid #dce5f2; border-radius:10px; }
QFrame#crmTaskDetail QPlainTextEdit { background:transparent; border:0; padding:0; }
QFrame#crmFilters { border-bottom:1px solid #e0e8f3; }
QFrame#crmPager { border-top:1px solid #e0e8f3; }
QLabel[muted="true"] { color:#617591; font-size:12px; }
QPushButton#intake {border:1px solid #dce5f2; border-radius:7px; padding:6px 12px; font-size:14px;}
QPushButton#crmFilter { padding:5px 9px; border-radius:7px; background:transparent;
    font-size:12px; color:#596e8b; border:1px solid transparent; }
QPushButton#crmFilter:checked, QPushButton#crmFilter:hover { background:#edf2ff;
    color:#235fe2; border-color:#dbe6ff; font-weight:600; }
QPushButton#crmFilter[alert="true"] {color:#d83c46;}
QPushButton#crmFilter[alert="true"]:checked {background:#fff2f1;border-color:#fad7d6;}
QPushButton#crmLink, QPushButton#localCount { color:#235fe2; border:0; background:transparent;
    padding:2px; font-size:12px; }
QPushButton#localCount { color:#596e8b; }
QPushButton#crmLink[stop="true"] { color:#db3a46; }
QPushButton#crmLink:hover, QPushButton#localCount:hover, QPushButton#crmLink:focus { background:#edf2ff; }
QPushButton#crmLink:disabled { color:#8393aa; }
QPushButton#pageArrow { border:1px solid #dce5f2; border-radius:7px; padding:0; }
QTableWidget#crmTable { border:0; background:white; outline:0; font-size:13px; }
QTableWidget#crmTable QHeaderView::section { background:#f7faff; color:#596e8b; font-size:12px;
    border:0; border-bottom:1px solid #edf1f6; padding:0 15px; font-weight:400; }
QFrame#crmCell { background:white; border-bottom:1px solid #e9eff8; }
QLabel#account { font-size:13px; font-weight:600; }
QLabel#crmText { font-size:13px; }
QLabel#cause { font-size:12px; color:#b85c08; }
QLabel#badge { border-radius:6px; padding:3px 8px; color:#235fe2; background:#edf2ff; font-size:12px; }
QLabel#badge[kind="warn"] { color:#a96008; background:#fff3df; }
QLabel#badge[kind="error"] { color:#d83c46; background:#ffeff1; }
QLabel#badge[kind="ok"] { color:#007d68; background:#e3f8f1; }
QLabel#badge[kind="neutral"] { color:#596e8b; background:#edf1f6; }
QLabel#free { font-size:32px; font-weight:600; color:#142649; }
QLabel#limit { font-size:14px; font-weight:600; color:#617591; padding-bottom:5px; }
"""

PATHS = {
    "pause": "M7 5v14M17 5v14", "play": "M6 4l13 8-13 8z",
    "down": "M5 9l7 7 7-7", "up": "M5 15l7-7 7 7",
    "left": "M15 5l-7 7 7 7", "right": "M9 5l7 7-7 7",
    "pc": "M3 3h18v13H3zM12 16v5M8 21h8",
    "cloud": "M6 19a5 5 0 0 1-1-10 7 7 0 0 1 13 1 4.5 4.5 0 0 1 0 9Z",
    "panel": "M3 4h18v16H3zM9 4v16",
    "minus": "M4 12h16", "close": "M5 5l14 14M5 19L19 5",
    "list": "M2 5l2 2 3-4M10 5h12M2 12l2 2 3-4M10 12h12M2 19l2 2 3-4M10 19h12",
    "box": "M2 6l10-5 10 5v12l-10 5-10-5zM2 6l10 6 10-6M12 12v11M7 4l10 5",
}


def icon(key, color="#142649"):
    path = PATHS[key]
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="{path}" fill="none" stroke="{color}" stroke-width="1.9" stroke-linejoin="round" stroke-linecap="round"/></svg>'
    return QIcon(render(svg, 18))


def render(svg, size):
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    pix.setDevicePixelRatio(2)
    return pix


def label(text="", name="", muted=False):
    result = QLabel(text)
    result.setTextFormat(Qt.PlainText)
    result.setObjectName(name)
    result.setProperty("muted", muted)
    return result


def badge(text, kind):
    widget = label(text, "badge")
    widget.setProperty("kind", kind)
    return widget


def card():
    panel = QFrame()
    panel.setObjectName("crmCard")
    return panel


class DeviceHeader(QFrame):
    """The shared title bar delegates closing to MainWindow's existing tray/exit policy."""
    def __init__(self, window, sidebar, page):
        super().__init__(window)
        self.page = page
        self.sidebar = sidebar
        self.setObjectName("deviceHeader")
        self.setFixedHeight(48)
        box = QHBoxLayout(self)
        box.setContentsMargins(14, 0, 10, 0)
        box.setSpacing(9)
        logo = QLabel()
        logo.setPixmap(render('<svg viewBox="0 0 36 36" xmlns="http://www.w3.org/2000/svg"><path fill="#235fe2" d="M4 14Q3 9 2 4Q8 4 12 8Q18 6 24 8Q28 4 34 4L32 15Q36 29 27 31Q19 33 9 31Q0 29 4 14"/><path fill="white" d="M7 18Q7 13 12 13H24Q29 13 29 18V20Q29 25 24 25H12Q7 25 7 20Z"/><path d="M13 17v3M23 17v3" stroke="#193c88" stroke-linecap="round" stroke-width="3"/><path d="M16 21q2 2 4 0" stroke="#193c88" stroke-width="1.5" fill="none"/></svg>', 30))
        box.addWidget(logo)
        box.addWidget(label("小怪兽", "brandName"))
        box.addWidget(label("│", "divider"))
        box.addWidget(sidebar.toggle)
        self.device = Elided("", "headerDevice")
        box.addWidget(self.device, 1)
        self.status = label("", "linkState")
        self.intake = label()
        box.addWidget(self.status, 0, Qt.AlignVCenter)
        box.addWidget(self.intake)
        box.addWidget(label("│", "divider"))
        for key, name, slot in (("minus", "最小化", window.showMinimized), ("close", "关闭", window.close)):
            button = QPushButton()
            button.setIcon(icon(key, "#596e8b"))
            button.setAccessibleName(name)
            button.setToolTip(name)
            button.clicked.connect(self.minimize if key == "minus" else slot)
            box.addWidget(button)
        from src.ui.widgets.desktop_style import use_theme
        use_theme(self, """
            QFrame#deviceHeader {background:white; border:1px solid #dce5f2; border-radius:10px;}
            QLabel {color:#596e8b; font-size:12px;}
            QLabel#brandName {color:#142649; font-weight:700; font-size:18px;}
            QLabel#divider {color:#dce5f2;}
            QLabel#linkState {padding:4px 8px; color:#a96008; background:#fff3df; border-radius:6px;}
            QLabel#linkState[online="true"] {color:#007d68; background:#e3f8f1;}
            QPushButton {border:0; border-radius:6px; background:white; padding:6px 7px;}
            QPushButton:hover, QPushButton:focus {background:#edf2ff;}
        """)
        page.state_changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        page = self.page
        self.device.set_value(page.device_name)
        self.sidebar.device.set_value(page.device_name)
        self.status.setText("●  " + page.link_state)
        self.intake.setText(page.intake_state)
        if self.status.property("online") != page.online():
            self.status.setProperty("online", page.online())
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)

    def minimize(self):
        window = self.window()
        if window.tray:
            window.hide()
        else:
            window.showMinimized()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.window().windowHandle().startSystemMove()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            window = self.window()
            window.showNormal() if window.isMaximized() else window.showMaximized()


class CapacityCard(QFrame):
    def __init__(self, open_local):
        super().__init__()
        self.setObjectName("crmCard")
        outer = QHBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 18)
        outer.setSpacing(24)
        left = QVBoxLayout()
        left.setSpacing(0)
        left.addWidget(label("可用名额", muted=True))
        count = QHBoxLayout()
        self.free = label("", "free")
        self.total = label("", "limit")
        count.addWidget(self.free)
        count.addWidget(self.total, 0, Qt.AlignBottom)
        left.addLayout(count)
        outer.addLayout(left)
        right = QVBoxLayout()
        right.setSpacing(10)
        title = QHBoxLayout()
        screen = QLabel()
        screen.setPixmap(icon("pc").pixmap(16, 16))
        title.addWidget(screen)
        heading = label("设备容量")
        heading.setProperty("heading", True)
        title.addWidget(heading)
        title.addStretch()
        self.summary = label(muted=True)
        title.addWidget(self.summary)
        right.addLayout(title)
        self.meter = CapacityBar()
        self.meter.setFixedHeight(8)
        right.addWidget(self.meter)
        legends = QHBoxLayout()
        self.values = []
        for i, (name, color) in enumerate(zip(("本地运行", "CRM 托管", "临时预留", "空闲"),
                                               ("#235fe2", "#0db29e", "#f4a535", "#c9d5e9"))):
            if i:
                legends.addStretch()
            dot = QLabel()
            dot.setFixedSize(9, 9)
            dot.setStyleSheet(f"background:{color}; border-radius:3px;")
            legends.addWidget(dot)
            value = label(muted=True) if i else QPushButton()
            if not i:
                value.setObjectName("localCount")
                value.setToolTip("查看本地任务")
                value.clicked.connect(open_local)
            legends.addWidget(value)
            self.values.append((name, value, color))
        right.addLayout(legends)
        outer.addLayout(right, 1)

    def update_counts(self, total, local, remote, reserved):
        free = max(0, total-local-remote-reserved)
        self.free.setText(str(free))
        self.total.setText(f"/ {total}")
        self.summary.setText(f"已占用 {local+remote}   ·   已预留 {reserved}")
        parts = []
        for (name, label_, color), amount in zip(self.values, (local, remote, reserved, free)):
            label_.setText(f"{name}  {amount}")
            parts.append((amount, desktop_theme().color(color)))
        self.meter.set_parts(tuple(parts))


class TaskTable(QTableWidget):
    def __init__(self):
        super().__init__(0, 5)
        self.setObjectName("crmTable")
        self.setHorizontalHeaderLabels(["账号 / 任务", "执行状态", "平台反馈", "归档时间", "操作"])
        for col in range(5):
            self.horizontalHeaderItem(col).setTextAlignment(int(Qt.AlignVCenter | (Qt.AlignRight if col == 4 else Qt.AlignLeft)))
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(62)
        self.horizontalHeader().setFixedHeight(38)
        self.horizontalHeader().setSectionsClickable(False)
        self.horizontalHeader().setSectionResizeMode(self.horizontalHeader().Fixed)
        self.setShowGrid(False)
        self.setSelectionMode(self.NoSelection)
        self.setEditTriggers(self.NoEditTriggers)
        self.setColumnHidden(3, True)
        self.setHorizontalScrollMode(self.ScrollPerPixel)
        self.setMinimumHeight(116)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()

    def fit(self):
        past = not self.isColumnHidden(3)
        width = max(700, self.viewport().width())
        name = int(width * (.26 if past else .285))
        status = max(122, int(width * (.20 if past else .158)))
        archive = 140 if past else 0
        actions = 102 if past else 165
        for i, w in enumerate((name, status, width-name-status-archive-actions, archive, actions)):
            if w and w != self.columnWidth(i):
                self.setColumnWidth(i, w)


class Elided(QLabel):
    def __init__(self, value, name, muted=False):
        super().__init__()
        self.value = ""
        self.setObjectName(name)
        self.setProperty("muted", muted)
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.set_value(value)

    def set_value(self, value):
        if self.value != value:
            self.value = value
            self.setAccessibleName(value)
            self._fit()

    def _fit(self):
        width = max(0, self.contentsRect().width() - 2 * self.margin())
        short = self.fontMetrics().elidedText(self.value, Qt.ElideRight, width)
        self.setText(short)
        tooltip = self.value if short != self.value else ""
        # Qt may interpret device names containing angle brackets as rich text.
        self.setToolTip(f"<span>{escape(tooltip)}</span>" if "<" in tooltip else tooltip)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange, QEvent.ContentsRectChange):
            self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


def cell(horizontal=False):
    widget = QFrame()
    widget.setObjectName("crmCell")
    layout = (QHBoxLayout if horizontal else QVBoxLayout)(widget)
    layout.setContentsMargins(14, 3, 10, 3)
    layout.setSpacing(6 if horizontal else 2)
    layout.setAlignment(Qt.AlignVCenter)
    return widget, layout
