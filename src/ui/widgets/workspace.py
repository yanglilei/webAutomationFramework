"""Main window destinations and shared navigation controls."""
from PyQt5.QtCore import QPointF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from src.ui.widgets.crm_widgets import Elided, icon
from src.ui.widgets.desktop_style import (
    ACCENT, CONTROLS, MUTED, SELECTED, TEXT, desktop_theme, navigation_icon, use_theme,
)

GROUPS = (
    ("日常工作", (("home", "工作台"), ("local", "本地任务"), ("crm", "CRM 托管"))),
    ("配置管理", (("templates", "模板与流程"), ("components", "组件与节点"), ("projects", "项目管理"))),
    ("系统", (("logs", "运行日志"), ("settings", "系统设置"))),
)
TITLES = {key: label for _, items in GROUPS for key, label in items}
SUBPAGES = {
    "local": (("batches", "批次管理"), ("feedback", "执行反馈"), ("quick", "快速创建")),
    "components": (("components", "组件管理"), ("nodes", "节点管理")),
    "settings": (("settings", "全局设置"), ("activation", "软件激活")),
}


def _icon(key):
    if key in ("logs", "settings"):
        return navigation_icon(key)
    if key in ("crm", "menu", "local", "components"):
        return icon({"crm":"cloud", "menu":"panel", "local":"list", "components":"box"}[key],
                    desktop_theme().color("#235fe2") if key == "crm" else "#485e80")
    pixmap = QPixmap(40, 40)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.transparent)
    pen = QPen(QColor(desktop_theme().color(ACCENT)), 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(pen)

    def line(x, y, x2, y2):
        painter.drawLine(QPointF(x, y), QPointF(x2, y2))

    if key == "home":
        for x in (3, 11):
            for y in (3, 11):
                painter.drawRoundedRect(x, y, 6, 6, 1, 1)
    elif key == "templates":
        painter.drawRoundedRect(2, 3, 6, 5, 1, 1)
        painter.drawRoundedRect(12, 12, 6, 5, 1, 1)
        line(5, 8, 5, 14)
        line(5, 14, 12, 14)
    elif key == "projects":
        painter.drawRoundedRect(2, 5, 16, 12, 2, 2)
        line(3, 8, 17, 8)
        line(4, 3, 9, 3)
    painter.end()
    return QIcon(pixmap)


class Sidebar(QFrame):
    requested = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("desktopSidebar")
        self.setAccessibleName("主导航")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 12, 10, 10)
        layout.setSpacing(4)
        self.toggle = QPushButton()
        self.toggle.setCheckable(True)
        self.toggle.setFixedSize(36, 34)
        self.toggle.toggled.connect(self.collapse)
        self.buttons = {}
        self.labels = []
        self.group = QButtonGroup(self)
        for group, items in GROUPS:
            label = QLabel(group)
            label.setObjectName("groupTitle")
            layout.addWidget(label)
            self.labels.append(label)
            for key, text in items:
                button = QPushButton()
                button.setAccessibleName(text)
                button.setCheckable(True)
                button.setIconSize(QSize(19, 19))
                button.setMinimumHeight(39)
                button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
                button.clicked.connect(lambda _, route=key: self.requested.emit(route))
                self.group.addButton(button)
                self.buttons[key] = button
                layout.addWidget(button)
        layout.addStretch()
        self.terminal = QWidget()
        footer = QHBoxLayout(self.terminal)
        footer.setContentsMargins(4, 6, 0, 4)
        screen = QLabel()
        screen.setPixmap(icon("pc", "#235fe2").pixmap(16, 16))
        screen.setStyleSheet("background:#edf2ff; padding:7px; border-radius:7px;")
        footer.addWidget(screen)
        info = QVBoxLayout()
        info.setSpacing(3)
        self.device = Elided("", "sidebarDevice")
        self.device.setStyleSheet("font-weight:600; font-size:13px;")
        info.addWidget(self.device)
        platform = QLabel("本机 · Windows")
        platform.setStyleSheet("color:#617591; font-size:12px;")
        info.addWidget(platform)
        footer.addLayout(info, 1)
        layout.addWidget(self.terminal)
        use_theme(self, f"""
            QLabel#groupTitle {{ color: {MUTED}; font-size: 12px; padding: 15px 0 4px 11px; }}
            QPushButton {{ color: {TEXT}; text-align: left; padding: 0 9px;
                background: transparent; border-radius: 7px; border: 1px solid transparent; }}
            QPushButton:hover {{ background: #eef4fc; }}
            QPushButton:checked {{ background: #edf2ff; color: #235fe2; font-weight: 600; }}
            QPushButton:focus {{ border-color: {ACCENT}; }}
            QPushButton[compact="true"] {{ text-align: center; padding: 0; }}
        """)
        self.toggle.setProperty("compact", True)
        self._refresh_icons()
        desktop_theme().changed.connect(self._refresh_icons)
        self.collapse(False)

    def _refresh_icons(self):
        self.toggle.setIcon(_icon("menu"))
        for key, button in self.buttons.items():
            button.setIcon(_icon(key))

    def collapse(self, compact):
        self.terminal.setVisible(not compact)
        hint = "展开导航" if compact else "收起导航"
        self.toggle.setAccessibleName(hint)
        self.toggle.setToolTip(hint)
        for label in self.labels:
            label.setVisible(not compact)
        for key, button in self.buttons.items():
            button.setText("" if compact else "  " + TITLES[key])
            button.setToolTip(TITLES[key] if compact else "")
            button.setProperty("compact", compact)
            button.style().unpolish(button)
            button.style().polish(button)
        self.setFixedWidth(64 if compact else max(166, max(
            self.fontMetrics().horizontalAdvance(title) for title in TITLES.values()) + 76))


class SectionHeader(QWidget):
    requested = pyqtSignal(str, str)

    def __init__(self, activation):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 0)
        self.title = QLabel()
        self.title.setProperty("pageTitle", True)
        layout.addWidget(self.title)
        layout.addStretch()
        self.buttons = {}
        self.group = QButtonGroup(self)
        for section, choices in SUBPAGES.items():
            if section == "settings" and not activation:
                continue
            for key, title in choices:
                button = QPushButton(title)
                if section == "local" and key == "quick":
                    button.setText("＋  快速创建")
                    button.setObjectName("localQuick")
                    button.setProperty("role", "primary")
                    button.setMinimumSize(108, 36)
                elif section == "local" and key == "batches":
                    button.setText("返回本地任务")
                else:
                    button.setProperty("mode", True)
                button.setCheckable(True)
                button.clicked.connect(lambda _, route=section, view=key: self.requested.emit(route, view))
                self.buttons[section, key] = button
                self.group.addButton(button)
                layout.addWidget(button)
        use_theme(self, CONTROLS + """
            QPushButton#localQuick:enabled { background: #235fe2; border-color: #235fe2; border-radius: 7px; }
            QPushButton#localQuick:hover { background: #104c91; }
        """)

    def select(self, section, view):
        self.setVisible(section not in ("home", "crm"))
        self.title.setText(TITLES[section])
        for (owner, key), button in self.buttons.items():
            visible = section == owner
            if owner == "local":
                visible = visible and key == ("batches" if view == "quick" else "quick")
            button.setVisible(visible)
            if owner == section and key == view:
                button.setChecked(True)
